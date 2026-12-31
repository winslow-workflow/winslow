"""Two live batches over the same tasks must both finish: a task claim held by
one batch, and the claim and dependency waits of the other, must never form a
cycle (see InteractiveRunner._claim_task and BaseRunner._resolve_dependencies).

The workflow mirrors a section of a book: write-texts and find-images are
producers, find-images depends on write-texts, and check-texts and check-images
review them. A batch that names the two reviewers also takes both producers.
Each test holds one step open with an event, so the second batch meets the
first one at a known point, and joins both with a timeout. A batch that is
still open at the timeout fails the test with the stack of every thread, the
claim table and the statuses, then is stopped, so the suite never hangs."""

import sys
import threading
import time
import traceback
from pathlib import Path

import pytest

from winslow.conf import settings
from winslow.constants import Mode
from winslow.runner.execution import ExecutionStatus
from winslow.session import Session
from winslow.task.status import TaskStatus as S

from batch_deadlock_project import HOOKS, write_project
from harness import build_workflow, workflow_repo

JOIN_SECONDS = 10.0
REVIEWERS = ("CheckTexts", "CheckImages")


@pytest.fixture
def section(tmp_path, monkeypatch):
    """Return a function that builds the live section workflow: runs=True
    gives each task a run."""
    repos = []

    def build(runs=False):
        root = write_project(tmp_path / f"project-{len(repos)}", runs=runs)
        repo = workflow_repo(root)
        directory = repo.__enter__()
        repos.append(repo)
        monkeypatch.chdir(directory)
        monkeypatch.setattr(settings, "REVIEWS_DIR", str(Path(directory) / "reviews"))
        workflow = build_workflow(directory, "section", Mode.TUI)
        Session(workflow)
        workflow.check_pipeline_eligibility()
        return workflow, {type(task).__name__: task for task in workflow.tasks}

    yield build
    HOOKS.clear()
    for repo in reversed(repos):
        repo.__exit__(None, None, None)


class Gate:
    """Hold the first call of one step open until the test opens the gate.
    entered is set when that call arrives. Later calls pass through. The wait
    has a timeout, so a broken test cannot hold a thread for ever."""

    def __init__(self, result=True):
        self.entered = threading.Event()
        self.opened = threading.Event()
        self.result = result
        self._first = threading.Lock()

    def __call__(self, task):
        if self._first.acquire(blocking=False):
            self.entered.set()
            self.opened.wait(timeout=30)
        return self.result


def wait_until(predicate, what, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError(f"timed out waiting until {what}")


def record_status(workflow, batch, task):
    store = workflow.runner.record_store(batch.uuid)
    return None if store is None else store.get(task.identity_key)


def evidence(workflow, batches):
    """The state of a hang: the stack of each thread, the claim table of the
    runner and the status of each task, in the main store and in each batch."""
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    stacks = [
        f"--- thread {names.get(ident, ident)}\n"
        + "".join(traceback.format_stack(frame))
        for ident, frame in sys._current_frames().items()
    ]
    runner = workflow.runner
    with runner._claims:
        claims = {
            str(task): (batch_uuid[:8], names.get(ident, ident))
            for task, (batch_uuid, ident) in runner._active_tasks.items()
        }
    statuses = {str(task): workflow.store[task] for task in workflow.tasks}
    records = {
        batch.uuid[:8]: {
            str(task): record_status(workflow, batch, task)
            for task in workflow.tasks
            if record_status(workflow, batch, task) is not None
        }
        for batch in batches
    }
    return "\n".join(
        [
            f"claims (task -> batch, thread): {claims}",
            f"main store: {statuses}",
            f"batch records: {records}",
            *stacks,
        ]
    )


def join_all(workflow, batches, gates=()):
    """Join each batch within JOIN_SECONDS. On a timeout, fail with the
    evidence, after a stop of each batch and an open of each gate, so the
    threads drain."""
    deadline = time.monotonic() + JOIN_SECONDS
    for batch in batches:
        batch.wait(max(0.0, deadline - time.monotonic()))
    open_batches = [batch for batch in batches if batch.completed_at is None]
    if not open_batches:
        return
    report = evidence(workflow, batches)
    workflow.runner.CLAIM_STOP_POLL_SECONDS = 0.01
    workflow.runner.TASK_DEPENDENCY_STOP_POLL_SECONDS = 0.01
    for batch in open_batches:
        batch.request_stop()
    for gate in gates:
        gate.opened.set()
    for batch in open_batches:
        batch.wait(5)
    pytest.fail(
        f"{len(open_batches)} of {len(batches)} batches did not finish in "
        f"{JOIN_SECONDS}s:\n{report}"
    )


def submit(workflow, action, tasks, names):
    roster = [tasks[name] for name in names]
    method = {"check": workflow.runner.submit_check, "run": workflow.runner.submit_run}
    batch = method[action](roster)
    assert batch is not None
    return batch


@pytest.mark.parametrize("action", ["check", "run"])
def test_second_reviewer_batch_waits_for_the_claim_of_a_producer(section, action):
    """The production case: a batch over the two reviewers, with its producers,
    checks write-texts, and a second batch over the same reviewers arrives. The
    second one waits for the claim of write-texts and its check-texts is not
    started. Once the first batch releases write-texts, both finish."""
    workflow, tasks = section()
    gate = HOOKS[("WriteTexts", "check")] = Gate()

    first = submit(workflow, action, tasks, REVIEWERS)
    assert gate.entered.wait(5), "the first batch never checked write-texts"
    second = submit(workflow, action, tasks, REVIEWERS)

    def second_batch_waits():
        return (
            record_status(workflow, second, tasks["WriteTexts"])
            is S.WAITING_FOR_RELEASE
        )

    wait_until(
        second_batch_waits,
        "the second batch waits for the claim of write-texts",
    )
    assert record_status(workflow, second, tasks["CheckTexts"]) is S.READY_TO_PROCESS

    gate.opened.set()
    join_all(workflow, [first, second], [gate])

    assert first.status is ExecutionStatus.FINISHED
    assert second.status is ExecutionStatus.FINISHED


def test_dependency_wait_while_the_other_batch_holds_the_dependency(section):
    """The suspected cycle: batch A runs write-texts and holds its claim;
    batch B processes find-images, which depends on write-texts, and holds
    the claim of find-images while it waits for write-texts. Batch A then
    reaches find-images. A releases write-texts before it moves on, so B goes
    on and A waits for find-images in turn: no cycle."""
    workflow, tasks = section(runs=True)
    ran = set()

    def check(task):
        return type(task).__name__ in ran

    for name in tasks:
        HOOKS[(name, "check")] = check

        def record_run(task):
            ran.add(type(task).__name__)

        HOOKS[(name, "run")] = record_run
    gate = Gate()

    def run_write_texts(task):
        gate(task)
        ran.add("WriteTexts")

    HOOKS[("WriteTexts", "run")] = run_write_texts

    first = submit(workflow, "run", tasks, ("WriteTexts", "FindImages", *REVIEWERS))
    assert gate.entered.wait(5), "the first batch never ran write-texts"
    assert workflow.store[tasks["WriteTexts"]] is S.RUNNING
    # Without the group pre-pass, find-images would hold its claim and wait in
    # its own dependency check; with it, the batch waits before the claim.
    # Either way it waits for write-texts.
    second = submit(workflow, "run", tasks, ("FindImages",))
    time.sleep(0.2)
    assert second.completed_at is None
    assert workflow.store[tasks["FindImages"]] is not S.RUNNING

    gate.opened.set()
    join_all(workflow, [first, second], [gate])

    assert first.status is ExecutionStatus.FINISHED
    assert second.status is ExecutionStatus.FINISHED
    assert ran >= {"WriteTexts", "FindImages"}


@pytest.mark.parametrize(
    "first_action, second_action",
    [("check", "check"), ("run", "run"), ("check", "run"), ("run", "check")],
)
def test_reviewer_holds_its_claim_while_a_producer_is_active_elsewhere(
    section, first_action, second_action
):
    """A reviewer holds its own claim while it settles its producer. Batch A
    checks find-images and holds it open; batch B, over the two reviewers,
    reaches check-images, which waits for find-images, while A goes on to the
    reviewers and needs the claim of check-images. A finishes find-images
    without any claim of B, so B goes on, then A."""
    workflow, tasks = section()
    gate = HOOKS[("FindImages", "check")] = Gate()

    first = submit(workflow, first_action, tasks, ("FindImages", *REVIEWERS))
    assert gate.entered.wait(5), "the first batch never checked find-images"
    second = submit(workflow, second_action, tasks, REVIEWERS)
    time.sleep(0.2)

    gate.opened.set()
    join_all(workflow, [first, second], [gate])

    assert first.status is ExecutionStatus.FINISHED
    assert second.status is ExecutionStatus.FINISHED
