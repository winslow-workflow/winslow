"""The runnability read: what holds back a run of a task. The read calls the
gates of the run outside a batch, in the order of the runner, and writes no
status."""

import pytest

from winslow.client import LocalSessionClient
from winslow.cache.transient import _TRANSIENT_CACHE
from winslow.exceptions import RequestError, TaskBlock, rejection_direction
from winslow.model import GateResult
from winslow.runner.base import _gate_outcome, _gate_result, _until_held
from winslow.task.context import scoped_execution_context
from winslow.task.status import TaskStatus as S
from winslow.telemetry import (
    TelemetryHandler,
    register_error_handler as register,
    unregister_error_handler as unregister,
)

from harness import build_workflow, by_name, ready


@pytest.fixture
def gates(e2e_repo, mode):
    workflow = ready(build_workflow(e2e_repo, "my-run-gates", mode))
    return workflow, by_name(workflow), LocalSessionClient(workflow.session)


def read(gates, name):
    workflow, tasks, client = gates
    return client.runnability(tasks[name].identity_key)


def test_each_gate_that_passes_is_named_in_order(gates):
    answer = read(gates, "Passes")

    assert answer.dependencies == ()
    assert answer.constraints == (
        GateResult("Open", passed=True),
        GateResult("Counted", passed=True),
    )
    assert answer.can_run == GateResult("can_run", passed=True)


def test_the_read_stops_at_the_first_gate_that_does_not_pass(gates):
    workflow, tasks, _ = gates

    answer = read(gates, "StopsAtShut")

    assert answer.constraints == (
        GateResult("Open", passed=True),
        GateResult(
            "Shut", passed=False, message="the gate is shut", context={"gate": "north"}
        ),
        GateResult("Counted"),
    )
    assert answer.can_run == GateResult("can_run")
    assert "counted" not in workflow.target
    assert "can_run called" not in workflow.target


def test_a_block_of_can_run_gives_its_message_and_its_context(gates):
    workflow, tasks, _ = gates

    assert read(gates, "Refuses").can_run == GateResult(
        "can_run", passed=False, message="no fuel", context={"need": "fuel"}
    )

    workflow.target["fuel"] = True
    assert read(gates, "Refuses").can_run == GateResult("can_run", passed=True)


def test_the_read_writes_no_status(gates):
    workflow, tasks, _ = gates
    before = dict(workflow.store.current)

    for name in tasks:
        read(gates, name)

    assert workflow.store.current == before


def test_the_read_agrees_with_a_run(gates):
    """A task with no dependency completes in a run where each gate of the
    read passed, and only there."""
    workflow, tasks, _ = gates
    alone = {name: task for name, task in tasks.items() if not task.dependent_tasks}
    answers = {name: read(gates, name) for name in alone}
    open_to_run = {
        name
        for name, answer in answers.items()
        if all(gate.passed for gate in (*answer.constraints, answer.can_run))
    }

    workflow.runner.submit_run(list(alone.values())).wait()

    completed = {n for n, t in alone.items() if workflow.store[t] is S.COMPLETED}
    assert completed == open_to_run
    assert completed == {"Passes", "ReadsTheBatch", "Feeds", "Truthy", "Interrupted"}


@pytest.mark.parametrize(
    "name, error",
    [
        ("Raises", "KeyError: 'no such key'"),
        ("Exits", "SystemExit: 3"),
        ("Skips", "TaskSkip is not a legal signal during runnability"),
        (
            "RejectsByHand",
            "ConstraintRejection is not a legal signal during runnability - "
            + rejection_direction("a constraint list"),
        ),
    ],
)
def test_a_gate_that_raises_gives_an_error_and_no_verdict(gates, name, error):
    assert read(gates, name).can_run == GateResult("can_run", error=error)


def test_a_constraint_that_raises_gives_an_error_and_ends_the_pass(gates):
    answer = read(gates, "BrokenGate")

    assert answer.constraints == (
        GateResult("Open", passed=True),
        GateResult("Breaks", error="ValueError: the gate broke"),
    )
    assert answer.can_run == GateResult("can_run")


def test_a_gate_that_raises_reaches_the_telemetry_and_the_task_log(gates, caplog):
    workflow, tasks, _ = gates
    seen = []

    class Recorder(TelemetryHandler):
        def on_unscoped_error(self, exc, **labels):
            seen.append((type(exc).__name__, labels))

    register(recorder := Recorder())
    try:
        read(gates, "Raises")
    finally:
        unregister(recorder)

    assert seen == [
        (
            "KeyError",
            dict(
                workflow_name=workflow.instance_name,
                session_id=workflow.session_id,
                workflow_instance=str(workflow),
                workflow_class="MyRunGates",
            ),
        )
    ]
    assert "A runnability gate of raises raised outside a batch" in caplog.text


def test_a_gate_result_is_a_bool(gates):
    assert read(gates, "Truthy").can_run == GateResult("can_run", passed=True)


def test_an_interrupt_leaves_the_read_and_no_transient_value(gates):
    workflow, tasks, _ = gates
    workflow.target["interrupt"] = True

    with pytest.raises(KeyboardInterrupt):
        read(gates, "Interrupted")

    del workflow.target["interrupt"]
    assert _TRANSIENT_CACHE == {}


def test_a_gate_reads_the_flags_and_a_transient_value_of_its_own(gates):
    """The gate gets an execution context. Its transient value is computed one
    time in the read, and a later read or batch does not reuse it."""
    workflow, tasks, _ = gates

    assert read(gates, "ReadsTheBatch").can_run.passed is True
    assert workflow.target["draws"] == 1

    assert read(gates, "ReadsTheBatch").can_run.passed is True
    assert workflow.target["draws"] == 2


def test_no_gate_is_called_while_a_dependency_is_unsatisfied(gates):
    workflow, tasks, _ = gates

    answer = read(gates, "Needs")

    assert [(d.label, d.status, d.active) for d in answer.dependencies] == [
        (str(tasks["Refuses"]), "READY_TO_PROCESS", False)
    ]
    assert answer.can_run == GateResult("can_run")
    assert "needs can_run called" not in workflow.target


def test_no_gate_is_called_for_a_skipped_task(gates):
    workflow, tasks, _ = gates
    workflow.store[tasks["Passes"]] = S.SKIPPED

    answer = read(gates, "Passes")

    assert answer.status == "SKIPPED"
    assert answer.constraints == (GateResult("Open"), GateResult("Counted"))
    assert "counted" not in workflow.target


def test_no_gate_is_called_for_a_task_in_a_batch(gates):
    workflow, tasks, _ = gates
    workflow.store[tasks["Passes"]] = S.RUNNING

    assert read(gates, "Passes").can_run == GateResult("can_run")
    assert "counted" not in workflow.target


def test_the_read_refuses_inside_a_step_of_a_batch(gates):
    workflow, tasks, _ = gates
    context = workflow.runner._new_execution_context("a-batch")

    with scoped_execution_context(context), pytest.raises(RequestError) as refused:
        read(gates, "Passes")

    assert "outside the task code" in str(refused.value)


# --- the pure steps ----------------------------------------------------------


def test_the_outcomes_end_at_the_first_gate_that_does_not_pass():
    called = []

    def gate(name, result):
        def call():
            called.append(name)
            return result

        return call

    gates = [gate("a", True), gate("b", 0), gate("c", True)]

    assert tuple(_until_held(_gate_outcome(g) for g in gates)) == (True, False)
    assert called == ["a", "b"]


def test_an_outcome_is_a_value_and_never_a_raise():
    def exits():
        raise SystemExit(3)

    outcome = _gate_outcome(exits)

    assert isinstance(outcome, SystemExit)
    assert _gate_result("g", outcome) == GateResult("g", error="SystemExit: 3")


@pytest.mark.parametrize(
    "outcome, result",
    [
        (None, GateResult("g")),
        (True, GateResult("g", passed=True)),
        (False, GateResult("g", passed=False)),
        (
            TaskBlock("no", context={"a": 1}),
            GateResult("g", passed=False, message="no", context={"a": 1}),
        ),
    ],
)
def test_each_outcome_has_one_result(outcome, result):
    assert _gate_result("g", outcome) == result
