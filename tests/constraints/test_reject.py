"""Constraint.reject: the constraint gives the reason, and the list that holds
it gives the task signal. The existing handling of that signal then sets the
status and the signal_message of the task outcome."""

import logging
from argparse import Namespace

import pytest

from winslow import ClassConstraint, Constraint, ConstraintType, Task
from winslow.client.local import LocalSessionClient
from winslow.constants import Mode
from winslow.graph import Graph
from winslow.exceptions import (
    ConstraintRejection,
    EligibilityError,
    MisconfigurationError,
    TaskBlock,
    TaskFailure,
    TaskSkip,
)

from harness import BLOCKED_LADDER, SKIPPED_LADDER, build_workflow, by_name, run_all
from test_client_websocket import registered


def run_tasks(workflow, session, *names):
    """Run the named tasks in one batch and return (status, signal_message)
    for each name."""
    client = LocalSessionClient(session)
    tasks = by_name(workflow)
    ack = client.run_tasks(keys=tuple(tasks[name].identity_key for name in names))
    assert ack.accepted, ack.reason
    workflow.runner.get_batch(ack.batch_uuid).wait()
    outcomes = client.batch(ack.batch_uuid).tasks
    return {
        name: (
            outcomes[tasks[name].identity_key].status,
            outcomes[tasks[name].identity_key].signal_message,
        )
        for name in names
    }


# --- each list gives its task signal ---------------------------------------------


def test_a_rejection_in_the_runnability_list_blocks_with_the_reason(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-rejections")

    outcomes = run_tasks(workflow, session, "RejectBlocks")

    assert outcomes == {"RejectBlocks": ("BLOCKED", "the dock is closed")}
    assert by_name(workflow)["RejectBlocks"] not in workflow.target


def test_a_rejection_in_the_checkability_list_blocks_with_the_reason(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-rejections")

    outcomes = run_tasks(workflow, session, "SharedGate")

    assert outcomes == {"SharedGate": ("BLOCKED", "the stock is not counted")}
    assert by_name(workflow)["SharedGate"] not in workflow.target


def test_a_rejection_in_the_success_list_fails_with_the_reason(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-rejections")

    outcomes = run_tasks(workflow, session, "SharedSuccess")

    assert outcomes == {"SharedSuccess": ("FAILED", "the stock is not counted")}
    # The run happened. Only the verdict failed.
    assert workflow.target[by_name(workflow)["SharedSuccess"]] is True


def test_a_rejection_in_the_eligibility_list_skips_and_logs_the_reason(
    e2e_repo, caplog
):
    with caplog.at_level(logging.INFO):
        workflow, session, registry = registered(e2e_repo, "my-rejections")
    task = by_name(workflow)["RejectSkips"]

    workflow.store.assert_history_equals(task, SKIPPED_LADDER)
    # The handling of a skip logs its message. A skipped task joins no batch,
    # so it has no task outcome that can carry a signal_message.
    (record,) = [r for r in caplog.records if "night shift" in r.getMessage()]
    assert record.levelno == logging.INFO
    assert record.getMessage() == "only the night shift packs"
    ack = LocalSessionClient(session).run_tasks(keys=(task.identity_key,))
    assert ack.accepted is False


def test_a_rejected_class_is_dropped_with_its_reason_on_the_skip_line(e2e_repo, caplog):
    with caplog.at_level(logging.INFO):
        workflow = build_workflow(e2e_repo, "my-rejections", Mode.TUI)

    assert "Retired" not in by_name(workflow)
    (line,) = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("Skipping initialization")
    ]
    assert line.endswith(" Reason: Retired is retired.")


def test_one_constraint_in_two_lists_gives_the_signal_of_each_list(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-rejections")

    rejected = run_tasks(workflow, session, "SharedGate", "SharedSuccess")
    workflow.target["stock"] = True
    passed = run_tasks(workflow, session, "SharedGate", "SharedSuccess")

    assert rejected == {
        "SharedGate": ("BLOCKED", "the stock is not counted"),
        "SharedSuccess": ("FAILED", "the stock is not counted"),
    }
    assert passed == {
        "SharedGate": ("COMPLETED", ""),
        "SharedSuccess": ("COMPLETED", ""),
    }


# --- a constraint that returns False -------------------------------------------


def test_a_false_constraint_blocks_without_a_message(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-rejections")

    outcomes = run_tasks(workflow, session, "FalseBlocks")

    assert outcomes == {"FalseBlocks": ("BLOCKED", "")}


def test_the_status_ladders_match_in_both_modes(e2e_repo, mode):
    workflow = build_workflow(e2e_repo, "my-rejections", mode)
    run_all(workflow)
    tasks = by_name(workflow)

    # A rejection walks the ladder of a False from the same list.
    workflow.store.assert_history_equals(tasks["FalseBlocks"], BLOCKED_LADDER)
    workflow.store.assert_history_equals(tasks["RejectBlocks"], BLOCKED_LADDER)
    workflow.store.assert_history_equals(tasks["RejectSkips"], SKIPPED_LADDER)


# --- the verb and the conversion --------------------------------------------------


class Conditional(Constraint):
    def apply(self, task):
        self.reject_if(task.value, "by value")

        def was_called():
            return task.called

        self.reject_if(was_called, "by callable")
        return True


class ConditionalClass(ClassConstraint):
    def apply(self, task_class, parameters=None):
        self.reject_if(parameters is None, "no parameters")
        return True


class Refuses(Constraint):
    def apply(self, task):
        self.reject("the reason")


class RefusesEverywhere(Task):
    eligibility_constraints = [Refuses]
    runnability_constraints = [Refuses]
    checkability_constraints = [Refuses]
    success_constraints = [Refuses]

    def check(self):
        raise AssertionError("a rejected success list stops before check")


class EligibilityOnly(Constraint):
    valid_types = ConstraintType.ELIGIBILITY

    def apply(self, task):
        self.reject("the reason")


class Misplaced(Task):
    runnability_constraints = [EligibilityOnly]

    def check(self):
        return True


class Unparameterized(Task):
    initialization_constraints = [ConditionalClass]

    def check(self):
        return True


def test_reject_raises_the_rejection_with_the_reason():
    with pytest.raises(ConstraintRejection, match="^the reason$"):
        Refuses(Namespace()).apply(None)


def test_reject_if_takes_a_value_or_a_callable():
    constraint = Conditional(Namespace())

    assert constraint(Namespace(value=False, called=False)) is True
    with pytest.raises(ConstraintRejection, match="^by value$"):
        constraint(Namespace(value=True, called=False))
    with pytest.raises(ConstraintRejection, match="^by callable$"):
        constraint(Namespace(value=0, called=True))


@pytest.mark.parametrize(
    "evaluate, signal",
    [
        ("_evaluate_is_eligible", TaskSkip),
        ("_evaluate_can_run", TaskBlock),
        ("_evaluate_can_check", TaskBlock),
        ("_evaluate_check", TaskFailure),
    ],
)
def test_the_list_converts_the_rejection_into_its_task_signal(evaluate, signal):
    task = RefusesEverywhere(Namespace())

    with pytest.raises(signal, match="^the reason$") as raised:
        getattr(task, evaluate)()

    assert type(raised.value) is signal
    assert isinstance(raised.value.__cause__, ConstraintRejection)


class RejectsAtConstruction(Constraint):
    def __init__(self, workflow_config):
        super().__init__(workflow_config)
        self.reject("built wrong")

    def apply(self, task):
        return True


class BuildsLate(Task):
    success_constraints = [RejectsAtConstruction]

    def check(self):
        return True


def test_only_the_call_of_a_constraint_is_converted():
    # The first evaluation resolves the constraints of every list. A rejection
    # from the construction of a success constraint is not a skip.
    with pytest.raises(ConstraintRejection, match="^built wrong$"):
        BuildsLate(Namespace())._evaluate_is_eligible()


def test_a_class_constraint_rejection_becomes_a_skip():
    assert Unparameterized._evaluate_should_be_initialized(Namespace(), {"a": 1})
    with pytest.raises(TaskSkip, match="^no parameters$"):
        Unparameterized._evaluate_should_be_initialized(Namespace())


class RejectsInHooks(Task):
    """Each hook calls the apply of a constraint itself, so no list converts
    the rejection."""

    def is_eligible(self):
        return Refuses(self.workflow_config).apply(self)

    def can_run(self):
        return Refuses(self.workflow_config).apply(self)

    def check(self):
        return False


class RejectsAtInitialization(Task):
    @classmethod
    def should_be_initialized(cls, workflow_config, parameters=None):
        return Refuses(workflow_config).apply(cls)

    def check(self):
        return True


def test_a_rejection_in_should_be_initialized_stops_with_direction():
    graph = Graph(None, Namespace())

    with pytest.raises(MisconfigurationError) as raised:
        graph._should_initialize_task(RejectsAtInitialization)

    message = str(raised.value)
    assert "RejectsAtInitialization.should_be_initialized" in message
    assert "(the reason)" in message
    assert "declared in initialization_constraints" in message


def test_a_rejection_in_is_eligible_stops_with_direction():
    with pytest.raises(EligibilityError, match="declared in eligibility_constraints"):
        RejectsInHooks(Namespace())._check_eligibility()


def test_a_rejection_in_a_runtime_hook_errors_the_task_with_direction(e2e_repo, caplog):
    workflow, session, registry = registered(e2e_repo, "my-actions")
    task = by_name(workflow)["NeedsApproval"]

    def is_not_done():
        return False

    task.check = is_not_done

    def refuses():
        return Refuses(workflow.workflow_config).apply(task)

    task.can_run = refuses

    with caplog.at_level(logging.ERROR):
        outcomes = run_tasks(workflow, session, "NeedsApproval")

    assert outcomes["NeedsApproval"][0] == "ERROR"
    assert any(
        "ConstraintRejection is not a legal signal" in r.getMessage()
        and "declared in a constraint list" in r.getMessage()
        for r in caplog.records
    )


def test_a_rejection_outside_the_valid_types_keeps_the_existing_error():
    with pytest.raises(MisconfigurationError, match="not valid as a RUNNABILITY"):
        Misplaced(Namespace())._evaluate_can_run()
