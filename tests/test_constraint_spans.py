import json
import threading

import pytest

from winslow.client.local import LocalSessionClient
from winslow.constants import Mode
from winslow.exceptions import ConstraintRejection, TaskBlock
from winslow.model import PhaseInfo, stored_outcomes
from winslow.protocol.codec import CODEC
from winslow.runner.execution import PhaseSpan
from winslow.constraint_spans import recording_constraint_spans, timed_constraint
from harness import build_workflow, by_name, ready, run_batch


def nothing():
    return None


def give_true():
    return True


def raise_the(error):
    raise error


def results(spans):
    return [(span.name, span.result) for span in spans]


def test_a_span_keeps_the_value_and_the_result_of_its_call():
    with recording_constraint_spans() as spans:
        assert timed_constraint("Open", give_true) is True
        assert timed_constraint("Shut", nothing) is None
    assert results(spans) == [("Open", "passed"), ("Shut", "rejected")]
    assert all(span.duration >= 0 for span in spans)


@pytest.mark.parametrize(
    "error, result",
    [
        (ConstraintRejection("no"), "rejected"),
        (TaskBlock("no"), "rejected"),
        (ValueError("no"), "errored"),
        (SystemExit(3), "errored"),
    ],
    ids=["rejection", "signal", "exception", "exit"],
)
def test_a_span_records_and_raises_the_error_of_its_call(error, result):
    def call():
        raise_the(error)

    with recording_constraint_spans() as spans, pytest.raises(type(error)) as caught:
        timed_constraint("Gate", call)
    assert caught.value is error
    assert results(spans) == [("Gate", result)]


def test_a_recorder_closes_with_its_block():
    with recording_constraint_spans() as outer:
        with recording_constraint_spans() as inner:
            timed_constraint("Inner", give_true)
        timed_constraint("Outer", give_true)
    timed_constraint("After", give_true)
    assert results(inner) == [("Inner", "passed")]
    assert results(outer) == [("Outer", "passed")]


def test_a_call_on_another_thread_stays_out_of_the_recorder():
    def read():
        timed_constraint("Read", give_true)

    with recording_constraint_spans() as spans:
        thread = threading.Thread(target=read)
        thread.start()
        thread.join()
    assert spans == []


def phases_of(workflow, batch, name):
    """{phase: [(constraint, result)]} of one task."""
    record = workflow.runner.record_store(batch.uuid).get_record(
        by_name(workflow)[name].identity_key
    )
    return {span.phase.value: results(span.constraint_spans) for span in record.phases}


@pytest.fixture
def ran(e2e_repo, request):
    workflow = ready(build_workflow(e2e_repo, request.param, Mode.TUI))
    run_batch(workflow)
    (batch,) = workflow.runner.batches
    return workflow, batch


@pytest.mark.parametrize("ran", ["my-constraints"], indirect=True)
def test_each_phase_has_its_constraints_then_the_hook(ran):
    assert phases_of(*ran, "Completes") == {
        "pre_run_checkability": [("can_check", "passed")],
        "pre_run_check": [("check", "rejected")],
        "runnability": [("Allow", "passed"), ("can_run", "passed")],
        "run": [],
        "post_run_checkability": [("can_check", "passed")],
        "post_run_check": [("check", "passed")],
    }
    # A task that defines success by a constraint alone has no check span.
    success = phases_of(*ran, "SuccessByConstraint")
    assert success["post_run_check"] == [("TargetPresent", "passed")]
    assert phases_of(*ran, "ConstraintUncheckable") == {
        "pre_run_checkability": [("DenyCheckability", "rejected")]
    }


@pytest.mark.parametrize("ran", ["my-run-gates"], indirect=True)
def test_the_constraint_that_stops_the_phase_is_the_last_span(ran):
    stopped = phases_of(*ran, "StopsAtShut")["runnability"]
    assert stopped == [("Open", "passed"), ("Shut", "rejected")]
    assert phases_of(*ran, "Raises")["runnability"] == [("can_run", "errored")]


@pytest.mark.parametrize("ran", ["my-run-gates"], indirect=True)
def test_a_gate_read_outside_the_batch_adds_no_span(ran):
    workflow, batch = ran
    before = phases_of(workflow, batch, "Passes")
    client = LocalSessionClient(workflow.session)
    assert client.runnability(by_name(workflow)["Passes"].identity_key)
    assert phases_of(workflow, batch, "Passes") == before


@pytest.mark.parametrize("ran", ["my-run-gates"], indirect=True)
def test_the_stored_and_the_served_phases_keep_the_constraint_spans(ran):
    workflow, batch = ran
    store = workflow.runner.record_store(batch.uuid)
    stored = json.loads(json.dumps(stored_outcomes(store)))
    for record in store.records:
        phases = stored[record.info.key]["phases"]
        assert tuple(PhaseSpan.from_stored(phase) for phase in phases) == record.phases
        for info in record.detail().phases:
            assert CODEC.decode(PhaseInfo, CODEC.encode(info)) == info


@pytest.mark.parametrize("ran", ["my-constraints"], indirect=True)
def test_the_constraint_spans_fit_in_their_phase(ran):
    workflow, batch = ran
    spans = [
        span
        for record in workflow.runner.record_store(batch.uuid).records
        for span in record.phases
        if span.constraint_spans
    ]
    assert spans
    for span in spans:
        times = [
            t for c in span.constraint_spans for t in (c.started_at, c.completed_at)
        ]
        assert times == sorted(times)
        assert span.started_at <= times[0] and times[-1] <= span.completed_at
