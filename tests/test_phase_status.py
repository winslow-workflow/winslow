import json

import pytest

from winslow.constants import Mode
from winslow.model import stored_outcomes
from winslow.runner.execution import ExecutionPhase, PhaseSpan
from winslow.task.status import TaskStatus
from harness import build_workflow, by_name, ready, run_batch


@pytest.fixture
def ran(e2e_repo, request):
    workflow = ready(build_workflow(e2e_repo, request.param, Mode.TUI))
    run_batch(workflow)
    (batch,) = workflow.runner.batches
    return workflow, workflow.runner.record_store(batch.uuid)


def statuses_of(ran, name):
    """{phase: the name of its status} of one task."""
    workflow, store = ran
    record = store.get_record(by_name(workflow)[name].identity_key)
    return {span.phase.value: span.status.name for span in record.phases}


@pytest.mark.parametrize("ran", ["my-constraints"], indirect=True)
def test_each_phase_keeps_the_status_at_its_end(ran):
    assert statuses_of(ran, "Completes") == {
        "pre_run_checkability": "CHECKING_COMPLETION",
        "pre_run_check": "FAILED",
        "runnability": "READY_TO_RUN",
        "run": "RUN_FINISHED",
        "post_run_checkability": "CHECKING_COMPLETION",
        "post_run_check": "COMPLETED",
    }


@pytest.mark.parametrize("ran", ["my-run-gates"], indirect=True)
def test_a_stopped_phase_has_the_status_of_the_stop(ran):
    assert statuses_of(ran, "StopsAtShut")["runnability"] == "BLOCKED"
    assert statuses_of(ran, "Raises")["runnability"] == "ERROR"


@pytest.mark.parametrize("ran", ["my-constraints"], indirect=True)
def test_a_waiting_thread_does_not_change_the_status_of_the_phase(ran):
    workflow, store = ran
    task, runner = by_name(workflow)["Completes"], workflow.runner
    with runner._track(store.batch_uuid, task, ExecutionPhase.RUN):
        runner.set_status(task, TaskStatus.ERROR, store.batch_uuid)
        runner._mirror_batch_status(
            task, TaskStatus.WAITING_FOR_RELEASE, store.batch_uuid
        )
    record = store.get_record(task.identity_key)
    assert record.phases[-1].status is TaskStatus.ERROR


@pytest.mark.parametrize("ran", ["my-constraints"], indirect=True)
def test_the_stored_outcome_names_its_task_and_restores_its_phases(ran):
    workflow, store = ran
    task = by_name(workflow)["Completes"]
    record = store.get_record(task.identity_key)
    stored = json.loads(json.dumps(stored_outcomes(store)))[task.identity_key]
    assert (stored["name"], stored["index"], stored["is_noop"]) == (
        record.info.name,
        record.info.index,
        record.info.is_noop,
    )
    phases = tuple(PhaseSpan.from_stored(phase) for phase in stored["phases"])
    assert phases == record.phases


def test_a_stored_phase_without_a_status_has_none():
    stored = {"phase": "run", "started_at": 1.0, "completed_at": 2.0, "duration": 1.0}
    assert PhaseSpan.from_stored(stored).status is None
