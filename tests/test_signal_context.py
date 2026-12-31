"""The context of a task signal: structured data beside the message. The
flow control methods of a task and the reject of a constraint take it, and
the task outcome carries it as signal_context, so a client reads the data
and does not parse the message."""

import json
import math
from argparse import Namespace
from enum import IntEnum, StrEnum

import pytest

from winslow import Constraint, Task
from winslow.client.local import LocalSessionClient
from winslow.conf import settings
from winslow.client.websocket import RemoteAppClient
from winslow.exceptions import (
    ConstraintRejection,
    MisconfigurationError,
    TaskActionRequired,
    TaskBlock,
    TaskFailure,
    TaskSignal,
    TaskSkip,
)

from winslow.model import TaskOutcome
from winslow.protocol.codec import CODEC
from winslow.runner import ExecutionRecordStore
from winslow.task.status import TaskStatus as S

from harness import SKIPPED_LADDER, TOKEN, build_workflow, by_name, run_all
from test_client_websocket import ServedProcess, registered
from test_serve_mcp import call_tools, mcp_app

CONTEXT = {"missing": ["q1", "q2"], "count": 2}
RECURSIVE = {}
RECURSIVE["self"] = RECURSIVE


def nested(depth):
    """A list that holds a list, to the given depth."""
    return [] if depth == 0 else [nested(depth - 1)]


class Plain(Task):
    def check(self):
        return True


def run_one(workflow, session, task):
    """Run the task in one batch and return its outcome."""
    client = LocalSessionClient(session)
    ack = client.run_tasks(keys=(task.identity_key,))
    assert ack.accepted, ack.reason
    workflow.runner.get_batch(ack.batch_uuid).wait()
    return client.batch(ack.batch_uuid).tasks[task.identity_key]


# --- the methods -------------------------------------------------------------------


@pytest.mark.parametrize(
    "method, signal",
    [
        ("skip", TaskSkip),
        ("block", TaskBlock),
        ("fail", TaskFailure),
        ("require_action", TaskActionRequired),
    ],
)
def test_a_flow_control_method_carries_its_context(method, signal):
    task = Plain(Namespace())

    with pytest.raises(signal, match="^why$") as with_context:
        getattr(task, method)("why", context=CONTEXT)
    with pytest.raises(signal, match="^why$") as without:
        getattr(task, method)("why")

    assert with_context.value.context == CONTEXT
    assert without.value.context is None


@pytest.mark.parametrize(
    "method, signal",
    [("skip_if", TaskSkip), ("block_if", TaskBlock), ("fail_if", TaskFailure)],
)
def test_an_if_form_carries_its_context(method, signal):
    task = Plain(Namespace())

    with pytest.raises(signal, match="^why$") as with_context:
        getattr(task, method)(True, "why", context=CONTEXT)
    with pytest.raises(signal, match="^why$") as without:

        def holds():
            return True

        getattr(task, method)(holds, "why")
    getattr(task, method)(False, "why", context=CONTEXT)

    assert with_context.value.context == CONTEXT
    assert without.value.context is None


class Refuses(Constraint):
    def apply(self, task):
        self.reject_if(task.strict, "why", context=CONTEXT)
        self.reject("always")


def test_reject_and_reject_if_carry_their_context():
    constraint = Refuses(Namespace())

    with pytest.raises(ConstraintRejection, match="^why$") as with_context:
        constraint(Namespace(strict=True))
    with pytest.raises(ConstraintRejection, match="^always$") as without:
        constraint(Namespace(strict=False))

    assert with_context.value.context == CONTEXT
    assert without.value.context is None


# --- the outcome -------------------------------------------------------------------


@pytest.mark.parametrize(
    "hook, method, status",
    [
        ("can_run", "block", "BLOCKED"),
        ("can_check", "block", "BLOCKED"),
        ("check", "fail", "FAILED"),
        ("check", "require_action", "ACTION_REQUIRED"),
    ],
)
def test_the_outcome_carries_the_context_of_its_signal(e2e_repo, hook, method, status):
    workflow, session, registry = registered(e2e_repo, "my-actions")
    task = by_name(workflow)["NeedsApproval"]
    if hook == "can_run":

        def is_not_done():
            return False

        task.check = is_not_done

    def signal():
        return getattr(task, method)("why", context=CONTEXT)

    setattr(task, hook, signal)

    outcome = run_one(workflow, session, task)

    assert (outcome.status, outcome.signal_message) == (status, "why")
    assert outcome.signal_context == CONTEXT


def test_a_signal_without_a_context_gives_none(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-actions")
    task = by_name(workflow)["NeedsApproval"]

    outcome = run_one(workflow, session, task)

    assert outcome.status == "ACTION_REQUIRED"
    assert outcome.signal_message
    assert outcome.signal_context is None


def test_a_status_without_a_signal_gives_none(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-workflow")

    outcome = run_one(workflow, session, by_name(workflow)["Alpha"])

    assert (outcome.status, outcome.signal_message) == ("COMPLETED", "")
    assert outcome.signal_context is None


def test_the_context_of_a_rejection_reaches_the_outcome_of_each_list(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-rejections")
    tasks = by_name(workflow)

    gate = run_one(workflow, session, tasks["SharedGate"])
    success = run_one(workflow, session, tasks["SharedSuccess"])
    plain = run_one(workflow, session, tasks["RejectBlocks"])

    assert (gate.status, gate.signal_context) == ("BLOCKED", {"missing": ["stock"]})
    assert (success.status, success.signal_context) == (
        "FAILED",
        {"missing": ["stock"]},
    )
    assert (plain.status, plain.signal_message) == ("BLOCKED", "the dock is closed")
    assert plain.signal_context is None


def test_a_skip_with_a_context_skips_as_before(e2e_repo, mode):
    workflow = build_workflow(e2e_repo, "my-workflow", mode)
    task = by_name(workflow)["Alpha"]
    task._is_eligible_result = None

    def skip_today():
        return task.skip("not today", context=CONTEXT)

    task.is_eligible = skip_today

    run_all(workflow)

    assert (
        workflow.store.history[task.identity_key][-len(SKIPPED_LADDER) + 1 :]
        == (SKIPPED_LADDER[1:])
    )


# --- the history keeps every context, whole --------------------------------------


def test_the_history_keeps_the_context_of_every_batch_up_to_the_cap(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-actions")
    task = by_name(workflow)["NeedsApproval"]
    # About 30 KiB as JSON, below the default cap of 32 KiB.
    large = {"rows": [{"id": i, "name": f"row-{i}"} for i in range(950)]}
    assert 28_000 < len(json.dumps(large)) < 32 * 1024
    contexts = iter([CONTEXT, large])

    def check():
        return task.require_action("why", context=next(contexts))

    task.check = check
    client = LocalSessionClient(session)

    for _ in range(2):
        ack = client.check_tasks(keys=(task.identity_key,))
        workflow.runner.get_batch(ack.batch_uuid).wait()

    first, second = client.history()
    assert first.tasks[task.identity_key].signal_context == CONTEXT
    assert second.tasks[task.identity_key].signal_context == large


# --- the served reads --------------------------------------------------------------


def rejected_session(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-rejections")
    task = by_name(workflow)["SharedGate"]
    run_one(workflow, session, task)
    return workflow, session, registry, task


def test_the_websocket_serves_the_context(e2e_repo):
    workflow, session, registry, task = rejected_session(e2e_repo)
    local = LocalSessionClient(session)
    process = ServedProcess(registry).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    try:
        lane = client.session(session.session_id)
        history, batch = lane.history(), lane.batch()
    finally:
        client.close()
        process.stop()

    assert history == local.history()
    assert batch == local.batch()
    assert batch.tasks[task.identity_key].signal_context == {"missing": ["stock"]}


def test_the_mcp_tools_serve_the_context(e2e_repo):
    workflow, session, registry, task = rejected_session(e2e_repo)

    history, batch = call_tools(
        mcp_app(registry),
        [
            ("history", {"session_id": session.session_id}),
            ("batch", {"session_id": session.session_id}),
        ],
    )

    row = history[0] if isinstance(history, list) else history
    assert row == batch
    outcome = batch["tasks"][task.identity_key]
    assert outcome["signal_message"] == "the stock is not counted"
    assert outcome["signal_context"] == {"missing": ["stock"]}


# --- what a context holds ---------------------------------------------------------


def test_the_signal_keeps_a_json_copy_of_the_context():
    source = {"ids": (1, 2), "nested": {"ok": True, "ratio": 0.5, "none": None}}

    signal = TaskBlock("why", context=source)
    source["nested"]["ok"] = False

    assert signal.context == {
        "ids": [1, 2],
        "nested": {"ok": True, "ratio": 0.5, "none": None},
    }


@pytest.mark.parametrize(
    "context, named",
    [
        (["a"], "must be a dict, got list"),
        ({"when": object}, r"context\['when'\] is .* a type"),
        ({"rows": [{"ok": 1}, {"bad": {1, 2}}]}, r"context\['rows'\]\[1\]\['bad'\]"),
        ({"ratio": math.nan}, r"context\['ratio'\] is nan"),
        ({"by_id": {7: "x"}}, r"context\['by_id'\] has the key 7, a int"),
        # The values below are JSON in Python, but a served read cannot encode
        # them. One such value breaks the read for the life of the session.
        ({"big": 10**5000}, r"context\['big'\] is an int of \d+ bits"),
        ({"text": "\ud800"}, r"context\['text'\] holds text that UTF-8 cannot"),
        ({"\ud800": 1}, "holds text that UTF-8 cannot"),
        ({"deep": nested(100)}, "nested deeper than 64 levels"),
        ({"loop": RECURSIVE}, "nested deeper than 64 levels, or it contains itself"),
        ({"blob": b"x" * 10_000_000}, r"context\['blob'\] is .{1,120}, a bytes"),
    ],
)
def test_a_value_that_is_not_json_is_refused_at_the_call(context, named):
    task = Plain(Namespace())

    with pytest.raises(MisconfigurationError, match=named) as refused:
        task.fail("why", context=context)
    with pytest.raises(MisconfigurationError, match=named):
        Refuses(Namespace()).reject("why", context=context)
    # The call of an _if form checks the context when its condition is false.
    with pytest.raises(MisconfigurationError, match=named):
        task.fail_if(False, "why", context=context)
    with pytest.raises(MisconfigurationError, match=named):
        Refuses(Namespace()).reject_if(False, "why", context=context)

    assert len(str(refused.value)) < 500


class Shade(StrEnum):
    RED = "red"


class Level(IntEnum):
    HIGH = 3


def test_the_copy_holds_plain_values_that_the_served_reads_encode():
    signal = TaskBlock(
        "why",
        context={"shade": Shade.RED, "level": Level.HIGH, "deep": nested(60)},
    )

    assert type(signal.context["shade"]) is str
    assert type(signal.context["level"]) is int
    assert signal.context["shade"] == "red" and signal.context["level"] == 3
    assert CODEC.dump(TaskOutcome("BLOCKED", None, None, "", "why", signal.context))


class OldSignature(Task):
    """An override from before the context argument."""

    def fail(self, msg):
        raise TaskFailure(f"wrapped: {msg}")

    def check(self):
        return True


def test_an_override_without_a_context_argument_keeps_its_if_form():
    with pytest.raises(TaskFailure, match="^wrapped: why$"):
        OldSignature(Namespace()).fail_if(True, "why")


def test_a_reader_cannot_change_the_recorded_context(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-rejections")
    task = by_name(workflow)["SharedGate"]

    run_one(workflow, session, task).signal_context["missing"].append("changed")

    outcome = LocalSessionClient(session).batch().tasks[task.identity_key]
    assert outcome.signal_context == {"missing": ["stock"]}


def test_the_record_binds_the_context_to_its_status(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-actions")
    task = by_name(workflow)["NeedsApproval"]
    store = ExecutionRecordStore(workflow.bus, "batch", [])
    store.register(task)
    key = task.identity_key
    record = store.get_record(key)

    store.settle(key, S.BLOCKED, "why", CONTEXT)
    store.settle(key, S.BLOCKED)
    assert record.note_for(S.BLOCKED) == (S.BLOCKED, "why", CONTEXT)
    assert record.note_for(S.FAILED) == (S.FAILED, "", None)

    # An empty context is a context: it replaces the note of the same status.
    store.settle(key, S.BLOCKED, context={})
    assert record.note_for(S.BLOCKED) == (S.BLOCKED, "", {})

    store.settle(key, S.BLOCKED, "another reason")
    assert record.note_for(S.BLOCKED) == (S.BLOCKED, "another reason", None)

    store.settle(key, S.BLOCKED, "why", CONTEXT)
    store.settle(key, S.CHECKING_COMPLETION)
    store.settle(key, S.BLOCKED)
    assert record.note_for(S.BLOCKED) == (S.BLOCKED, "", None)


def test_the_outcome_carries_the_context_of_an_if_form(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-actions")
    task = by_name(workflow)["NeedsApproval"]

    def check():
        return task.fail_if(True, "why", context=CONTEXT)

    task.check = check

    outcome = run_one(workflow, session, task)

    assert (outcome.status, outcome.signal_context) == ("FAILED", CONTEXT)


def test_a_refused_context_errors_the_task_at_the_line_of_the_call(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-actions")
    task = by_name(workflow)["NeedsApproval"]

    def check():
        return task.fail("why", context={"when": object()})

    task.check = check

    outcome = run_one(workflow, session, task)

    assert outcome.status == "ERROR"
    assert outcome.signal_context is None
    log = LocalSessionClient(session).log_tail(
        LocalSessionClient(session).batch().uuid, task.identity_key
    )
    assert any("context['when']" in line and "not JSON data" in line for line in log)


def test_a_context_over_the_cap_is_refused_at_the_call(monkeypatch):
    monkeypatch.setattr(settings, "SIGNAL_CONTEXT_SIZE_BYTES", 100)
    task = Plain(Namespace())
    at_cap = {"text": "x" * (100 - len('{"text": ""}'))}

    with pytest.raises(TaskBlock):
        task.block("why", context=at_cap)
    with pytest.raises(
        MisconfigurationError,
        match=r"is 101 bytes as JSON, and SIGNAL_CONTEXT_SIZE_BYTES allows 100",
    ):
        task.block("why", context={"text": at_cap["text"] + "x"})
    with pytest.raises(MisconfigurationError, match="SIGNAL_CONTEXT_SIZE_BYTES"):
        task.block_if(False, "why", context={"text": "y" * 200})
    with pytest.raises(MisconfigurationError, match="SIGNAL_CONTEXT_SIZE_BYTES"):
        Refuses(Namespace()).reject("why", context={"text": "y" * 200})


def test_the_cap_counts_utf8_bytes(monkeypatch):
    # Each é is two bytes in UTF-8: 9 bytes of JSON syntax and 10 of text.
    monkeypatch.setattr(settings, "SIGNAL_CONTEXT_SIZE_BYTES", 18)

    with pytest.raises(MisconfigurationError, match="is 19 bytes as JSON"):
        TaskBlock("why", context={"t": "ééééé"})


def test_every_task_signal_takes_a_context():
    signals = [
        TaskSkip,
        TaskBlock,
        TaskFailure,
        TaskActionRequired,
        ConstraintRejection,
    ]

    assert all(issubclass(signal, TaskSignal) for signal in signals)
    assert [signal("why", context=CONTEXT).context for signal in signals] == (
        [CONTEXT] * len(signals)
    )
