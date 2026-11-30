"""The review cycle: a producer and a reviewer that read review files in their own
checks, a batch that names a reviewer and takes its producer, a run batch that
always checks a review cycle task, no check TTL, the startup checks, and the
dependency_statuses read over the local client, the websocket and MCP."""

import os
import stat
from argparse import Namespace
from pathlib import Path

import pytest
import yaml

from winslow import ReviewCycle, ReviewRole, Task
from winslow.client.local import LocalSessionClient
from winslow.client.websocket import RemoteAppClient
from winslow.conf import settings
from winslow.constants import Mode
from winslow.exceptions import MisconfigurationError, RequestError, ReviewCycleError
from winslow.model import DependencyStatus
from winslow.session import Session, SessionRegistry
from winslow.task.status import TaskStatus as S

from harness import TOKEN, build_workflow, workflow_repo
from review_project import write_project
from test_client_websocket import ServedProcess
from test_serve_mcp import call_tools, mcp_app

FAILURE = {"claim": "040.7", "says": "The quote gives the date, not who commanded."}


@pytest.fixture
def project(tmp_path):
    with workflow_repo(write_project(tmp_path / "project")) as directory:
        yield Path(directory)


class Cycle:
    """One live session of the review workflow, with a local client."""

    def __init__(self, directory, session_id=None, state_store=None):
        self.root = directory
        self.workflow = build_workflow(directory, "review", Mode.TUI)
        self.session = Session(self.workflow, session_id=session_id)
        self.workflow.check_pipeline_eligibility()
        if state_store is not None:
            self.workflow.init_state(state_store, origin="test")
        self.registry = SessionRegistry()
        self.registry.register(self.session)
        self.client = LocalSessionClient(self.session)
        self.tasks = {str(task): task for task in self.workflow.tasks}

    def __getitem__(self, label):
        return self.tasks[label]

    def submit(self, action, *labels, options=None):
        """Submit one batch over the labelled tasks, wait for it, and return
        {label: TaskOutcome} for every task of the batch."""
        keys = tuple(self[label].identity_key for label in labels)
        ack = getattr(self.client, f"{action}_tasks")(keys=keys, options=options)
        assert ack.accepted, ack.reason
        self.workflow.runner.get_batch(ack.batch_uuid).wait()
        labels_by_key = {task.identity_key: label for label, task in self.tasks.items()}
        outcomes = self.client.batch(ack.batch_uuid).tasks
        return {labels_by_key[key]: outcome for key, outcome in outcomes.items()}

    def statuses(self, action, *labels, **kwargs):
        outcomes = self.submit(action, *labels, **kwargs)
        return {label: outcome.status for label, outcome in outcomes.items()}

    def review(self, folder, number, failures, actioned=False, raw=None):
        """Write a review file by hand, as the reviewer or a person would."""
        path = self.root / "reviews" / folder / f"review-{number}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = (
            raw
            if raw is not None
            else yaml.safe_dump({"failures": failures, "actioned": actioned})
        )
        path.write_text(text)
        return path

    def work(self, name, text="done"):
        path = self.root / "work" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


# --- the status table ---------------------------------------------------------------


def test_no_review_asks_the_reviewer_and_leaves_the_producer_its_own_check(project):
    cycle = Cycle(project)

    assert not (project / "reviews").exists()
    assert cycle.statuses("check", "write-claims", "review-claims") == {
        "write-claims": "FAILED",
        "review-claims": "ACTION_REQUIRED",
    }
    cycle.work("claims.txt")
    outcomes = cycle.submit("check", "write-claims", "review-claims")
    assert outcomes["write-claims"].status == "COMPLETED"
    assert outcomes["review-claims"].signal_message == (
        "the work is not reviewed as it stands"
    )


def test_failures_ask_the_producer_and_block_the_reviewer(project):
    cycle = Cycle(project)
    cycle.work("claims.txt")
    cycle.review("claims", 1, [FAILURE])

    outcomes = cycle.submit("check", "write-claims", "review-claims")

    producer, reviewer = outcomes["write-claims"], outcomes["review-claims"]
    assert (producer.status, producer.signal_message) == (
        "ACTION_REQUIRED",
        "the review has 1 failures",
    )
    assert (reviewer.status, reviewer.signal_message) == (
        "BLOCKED",
        "1 failures to fix",
    )
    assert producer.signal_context == reviewer.signal_context == {"failures": [FAILURE]}


def test_an_actioned_review_asks_the_reviewer_again(project):
    cycle = Cycle(project)
    cycle.work("claims.txt")
    cycle.review("claims", 1, [FAILURE], actioned=True)

    assert cycle.statuses("check", "write-claims", "review-claims") == {
        "write-claims": "COMPLETED",
        "review-claims": "ACTION_REQUIRED",
    }


def test_a_review_without_failures_completes_the_reviewer(project):
    cycle = Cycle(project)
    cycle.review("claims", 1, [])

    assert cycle.statuses("check", "write-claims", "review-claims") == {
        "write-claims": "FAILED",
        "review-claims": "COMPLETED",
    }


def test_failures_at_the_limit_block_both_tasks(project):
    cycle = Cycle(project)
    cycle.work("claims.txt")
    cycle.review("claims", 3, [FAILURE])

    outcomes = cycle.submit("check", "write-claims", "review-claims")

    # Row 1 comes before row 2: at the limit the producer is not asked again.
    for outcome in outcomes.values():
        assert (outcome.status, outcome.signal_message) == (
            "BLOCKED",
            "3 reviews, the last has failures",
        )
        assert outcome.signal_context == {"failures": [FAILURE]}


def test_an_actioned_review_at_the_limit_is_not_the_limit_row(project):
    cycle = Cycle(project)
    cycle.work("claims.txt")
    # A person actioned it by hand. The actioned row comes first.
    cycle.review("claims", 3, [FAILURE], actioned=True)

    assert cycle.statuses("check", "write-claims", "review-claims") == {
        "write-claims": "COMPLETED",
        "review-claims": "ACTION_REQUIRED",
    }


def test_an_overridden_limit_ends_the_cycle_sooner(project):
    cycle = Cycle(project)
    cycle.review("summary", 1, [FAILURE])

    outcomes = cycle.submit("check", "write-summary", "review-summary")

    assert {label: o.signal_message for label, o in outcomes.items()} == {
        "write-summary": "1 reviews, the last has failures",
        "review-summary": "1 reviews, the last has failures",
    }


# --- the review files -------------------------------------------------------------


def test_the_last_file_is_the_highest_number_and_a_gap_changes_nothing(project):
    cycle = Cycle(project)
    cycle.review("claims", 1, [])
    cycle.review("claims", 4, [FAILURE])
    folder = project / "reviews" / "claims"
    # Only review-<n>.yaml counts, with no leading zero.
    for name in ("review-9.yml", "review-09.yaml", "notes.yaml", "review-x.yaml"):
        (folder / name).write_text("not: a review")
    (folder / "review-12.yaml").mkdir()

    producer = cycle["write-claims"]

    assert producer.get_current_review_count() == 4
    assert producer.get_failures() == [FAILURE]


def test_a_missing_folder_is_no_review(project):
    producer = Cycle(project)["write-claims"]

    assert producer.get_current_review_count() == 0
    assert producer.get_failures() == []
    assert producer.last_review() is None


@pytest.mark.parametrize(
    "raw, problem",
    [
        ("", "is empty"),
        ("- one\n- two\n", "holds a list, not a mapping"),
        ("actioned: false\n", "has no failures list"),
        ("failures: none\n", "has no failures list"),
        ("failures: [one]\n", "has a failure that is not a mapping"),
        ("failures: []\nactioned: maybe\n", "has actioned: 'maybe'"),
        ("failures: [\n", "is unreadable"),
    ],
)
def test_an_unreadable_last_file_errors_both_tasks(project, raw, problem):
    cycle = Cycle(project)
    cycle.review("claims", 1, [], raw="this: [is broken\n")  # not the last file
    path = cycle.review("claims", 2, [], raw=raw)

    statuses = cycle.statuses("check", "write-claims", "review-claims")

    assert statuses == {"write-claims": "ERROR", "review-claims": "ERROR"}
    with pytest.raises(ReviewCycleError, match=problem) as raised:
        cycle["write-claims"].get_failures()
    assert str(path) in str(raised.value)


@pytest.mark.parametrize(
    "raw, problem",
    [
        ("failures:\n  - {1: one}\n", "is not JSON data: .*has the key 1"),
        ("failures:\n  - {yes: one}\n", "is not JSON data: .*has the key True"),
        ("failures:\n  - {says: .nan}\n", "is not JSON data"),
        ("failures:\n  - {says: !!binary aGk=}\n", "is not JSON data"),
        ("failures:\n  - &a {says: x}\n  - *a\n", "holds no alias"),
    ],
)
def test_a_review_that_is_not_json_data_errors_both_tasks(project, raw, problem):
    cycle = Cycle(project)
    path = cycle.review("claims", 1, [], raw=raw)

    statuses = cycle.statuses("check", "write-claims", "review-claims")

    assert statuses == {"write-claims": "ERROR", "review-claims": "ERROR"}
    with pytest.raises(ReviewCycleError, match=problem) as raised:
        cycle["write-claims"].get_failures()
    assert str(path) in str(raised.value)


def test_a_review_path_that_is_a_file_errors_with_direction(project):
    cycle = Cycle(project)
    (project / "reviews").mkdir()
    (project / "reviews" / "claims").write_text("")

    with pytest.raises(ReviewCycleError, match="is a file - point review_path"):
        cycle["write-claims"].get_current_review_count()


def test_a_written_review_gets_the_umask_mode_and_a_rewrite_keeps_the_mode(project):
    cycle = Cycle(project)
    path = cycle["review-claims"].write_review([FAILURE])
    umask = os.umask(0)
    os.umask(umask)

    assert stat.S_IMODE(path.stat().st_mode) == 0o666 & ~umask
    path.chmod(0o640)
    cycle["write-claims"].mark_actioned()
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_a_skipped_reviewer_brings_no_producer(project):
    cycle = Cycle(project)
    reviewer = cycle["review-claims"]
    cycle.workflow.runner.set_status(reviewer, S.SKIPPED, None)

    ack = cycle.client.check_tasks(keys=(reviewer.identity_key,))

    assert ack.accepted is False
    assert cycle.client.history() == ()


def test_the_project_root_stays_out_of_the_attributes_view(project):
    cycle = Cycle(project)

    info = cycle.client.task_detail(cycle["publish"].identity_key)

    (instance,) = [
        rows for title, _, rows in info.attributes if title == "Instance Attributes"
    ]
    assert "root_dir" not in {name for name, _ in instance}


def test_failures_over_the_context_cap_error_both_tasks_at_the_gate(
    project, monkeypatch
):
    monkeypatch.setattr(settings, "SIGNAL_CONTEXT_SIZE_BYTES", 200)
    cycle = Cycle(project)
    cycle.work("claims.txt")
    cycle.review("claims", 1, [{"claim": str(n), "says": "x" * 40} for n in range(10)])

    outcomes = cycle.submit("check", "write-claims", "review-claims")

    assert {label: o.status for label, o in outcomes.items()} == {
        "write-claims": "ERROR",
        "review-claims": "ERROR",
    }
    # The reader still reads the file; the cap applies to the signal context.
    assert len(cycle["write-claims"].get_failures()) == 10


def test_a_date_in_a_review_stays_text(project):
    cycle = Cycle(project)
    cycle.review("claims", 1, [], raw="failures:\n  - claim: 1805-10-21\n")

    assert cycle["write-claims"].get_failures() == [{"claim": "1805-10-21"}]
    assert cycle.statuses("check", "review-claims")["write-claims"] == (
        "ACTION_REQUIRED"
    )


# --- write_review and mark_actioned --------------------------------------------------


def test_write_review_writes_the_next_file_and_mark_actioned_sets_the_flag(project):
    cycle = Cycle(project)
    producer, reviewer = cycle["write-claims"], cycle["review-claims"]

    first = reviewer.write_review([FAILURE])
    assert first.name == "review-1.yaml"
    assert yaml.safe_load(first.read_text()) == {
        "failures": [FAILURE],
        "actioned": False,
    }
    assert producer.mark_actioned() == first
    assert yaml.safe_load(first.read_text())["actioned"] is True
    assert reviewer.review_is_wanted()

    second = reviewer.write_review([])
    assert second.name == "review-2.yaml"
    assert not reviewer.review_is_wanted()
    # No temporary file stays behind.
    assert sorted(p.name for p in first.parent.iterdir()) == [
        "review-1.yaml",
        "review-2.yaml",
    ]


def test_mark_actioned_keeps_the_other_keys_of_the_file(project):
    cycle = Cycle(project)
    path = cycle.review(
        "claims", 1, [], raw=yaml.safe_dump({"failures": [FAILURE], "by": "eve"})
    )

    cycle["write-claims"].mark_actioned()

    assert yaml.safe_load(path.read_text()) == {
        "failures": [FAILURE],
        "by": "eve",
        "actioned": True,
    }


def test_mark_actioned_refuses_without_a_review(project):
    with pytest.raises(ReviewCycleError, match="found no review"):
        Cycle(project)["write-claims"].mark_actioned()


def test_mark_actioned_refuses_a_review_without_failures(project):
    cycle = Cycle(project)
    cycle.review("claims", 1, [])

    with pytest.raises(ReviewCycleError, match="has no failures"):
        cycle["write-claims"].mark_actioned()


def test_mark_actioned_refuses_at_the_limit(project):
    cycle = Cycle(project)
    path = cycle.review("claims", 3, [FAILURE])

    with pytest.raises(ReviewCycleError, match="reached the limit of 3 reviews"):
        cycle["write-claims"].mark_actioned()
    assert yaml.safe_load(path.read_text())["actioned"] is False


def test_each_writing_method_belongs_to_one_role(project):
    cycle = Cycle(project)
    cycle.review("claims", 1, [FAILURE])

    with pytest.raises(ReviewCycleError, match="write_review is for the reviewer"):
        cycle["write-claims"].write_review([])
    with pytest.raises(ReviewCycleError, match="mark_actioned is for the producer"):
        cycle["review-claims"].mark_actioned()
    with pytest.raises(ReviewCycleError, match="takes a list of mappings"):
        cycle["review-claims"].write_review(["not a mapping"])


def test_a_relative_review_path_starts_at_the_project_root(tmp_path, monkeypatch):
    class Rooted(ReviewCycle, Task):
        review_role = ReviewRole.PRODUCER
        review_path = "reviews/rooted"

        def check(self):
            return True

    monkeypatch.chdir(tmp_path)
    assert Rooted(Namespace(), root_dir=tmp_path / "root").review_folder() == (
        tmp_path / "root" / "reviews" / "rooted"
    )
    assert Rooted(Namespace()).review_folder() == Path("reviews/rooted")


# --- the startup checks -----------------------------------------------------------------


@pytest.mark.parametrize(
    "workflow, named",
    [
        ("no-role", "Unassigned is a ReviewCycle task with review_role None"),
        ("ttl-set", "Trusted is a ReviewCycle task and sets check_ttl = 60"),
        (
            "split",
            "Checker: the reviewer checker reads the reviews in .*reviews/checker",
        ),
        ("no-path", "Nowhere is a ReviewCycle task with no review folder"),
    ],
)
def test_a_wrong_declaration_stops_the_workflow_at_startup(project, workflow, named):
    with pytest.raises(MisconfigurationError, match=named):
        build_workflow(project, workflow, Mode.TUI)


# --- parameters and a skipped producer ---------------------------------------------------


def test_a_producer_with_parameters_pairs_through_depends_on(project):
    cycle = Cycle(project)
    cycle.review("chapter-2", 1, [FAILURE])

    first = cycle.statuses("check", "review-chapter (1)")
    second = cycle.statuses("check", "review-chapter (2)")

    assert first == {
        "review-chapter (1)": "ACTION_REQUIRED",
        "write-chapter (1)": "COMPLETED",
    }
    assert second == {
        "review-chapter (2)": "BLOCKED",
        "write-chapter (2)": "ACTION_REQUIRED",
    }


def test_a_skipped_producer_does_not_join_the_batch(project):
    cycle = Cycle(project)

    assert cycle.workflow.store[cycle["retired-draft"]] is S.SKIPPED
    assert cycle.statuses("check", "review-retired") == {"review-retired": "FAILED"}


# --- a batch that names a reviewer --------------------------------------------------


@pytest.mark.parametrize("action", ["check", "run"])
def test_a_request_for_one_reviewer_runs_a_batch_of_two(project, action):
    cycle = Cycle(project)
    cycle.work("claims.txt")
    cycle.review("claims", 1, [FAILURE])

    outcomes = cycle.submit(action, "review-claims")

    assert set(outcomes) == {"review-claims", "write-claims"}
    assert cycle.client.history()[-1].task_count == 2
    producer = outcomes["write-claims"]
    assert (producer.status, producer.signal_message) == (
        "ACTION_REQUIRED",
        "the review has 1 failures",
    )
    assert producer.signal_context == {"failures": [FAILURE]}
    assert outcomes["review-claims"].status == "BLOCKED"


def test_a_batch_that_names_both_takes_each_task_once(project):
    cycle = Cycle(project)
    cycle.work("claims.txt")

    outcomes = cycle.submit("run", "write-claims", "review-claims")

    assert sorted(outcomes) == ["review-claims", "write-claims"]
    (batch,) = cycle.client.history()
    assert batch.task_count == 2


def test_a_batch_that_names_a_producer_takes_nothing_more(project):
    cycle = Cycle(project)

    assert set(cycle.submit("run", "write-claims")) == {"write-claims"}


def test_force_run_reaches_the_producer_of_a_named_reviewer(project):
    cycle = Cycle(project)
    cycle.work("report.txt")
    cycle.review("report", 1, [])  # both checks pass

    outcomes = cycle.submit("run", "review-report", options={"force_run": True})

    assert set(outcomes) == {"review-report", "draft-report"}
    runner = cycle.workflow.runner
    assert runner.has_run(cycle["draft-report"]) and runner.has_run(
        cycle["review-report"]
    )
    assert (project / "work" / "report.txt").read_text() == "draft after review 1"


def test_force_success_reaches_the_producer_of_a_named_reviewer(project):
    cycle = Cycle(project)
    cycle.review("claims", 1, [FAILURE])

    assert cycle.statuses("run", "review-claims", options={"force_success": True}) == {
        "review-claims": "FORCE_SUCCESS",
        "write-claims": "FORCE_SUCCESS",
    }


# --- a pair with a run --------------------------------------------------------------


def test_a_producer_and_a_reviewer_with_a_run_go_round_the_cycle(project):
    cycle = Cycle(project)
    cycle.work("report-failures.json", '[{"claim": "1", "says": "too short"}]')

    first = cycle.statuses("run", "review-report")
    # The producer ran before the review existed. It sees the review next batch.
    assert first == {"draft-report": "COMPLETED", "review-report": "BLOCKED"}

    cycle.work("report-failures.json", "[]")
    second = cycle.statuses("run", "review-report")

    assert second == {"draft-report": "COMPLETED", "review-report": "COMPLETED"}
    reviews = project / "reviews" / "report"
    assert yaml.safe_load((reviews / "review-1.yaml").read_text())["actioned"] is True
    assert yaml.safe_load((reviews / "review-2.yaml").read_text()) == {
        "failures": [],
        "actioned": False,
    }
    assert (project / "work" / "report.txt").read_text() == "draft after review 1"


def test_a_producer_that_passed_is_checked_again_in_a_run_batch(project):
    cycle = Cycle(project)
    producer = cycle["draft-report"]
    assert cycle.statuses("run", "draft-report") == {"draft-report": "COMPLETED"}
    cycle.review("report", 1, [FAILURE])

    outcomes = cycle.submit("run", "draft-report")

    # A plain task with a passing status is skipped. The producer checks its
    # reviews again, finds the failures, runs and actions them.
    assert outcomes["draft-report"].status == "COMPLETED"
    assert producer.last_review().actioned is True
    assert (project / "work" / "report.txt").read_text() == "draft after review 1"


# --- the check TTL and a restore ----------------------------------------------------


def test_a_review_cycle_task_ignores_the_check_ttl_of_the_workflow(project):
    cycle = Cycle(project)
    workflow = cycle.workflow

    assert workflow.effective_check_ttl(cycle["publish"]) == 3600
    assert workflow.effective_check_ttl(cycle["write-claims"]) is None
    assert workflow.effective_check_ttl(cycle["review-claims"]) is None


def test_a_restored_producer_checks_its_reviews_again(project, state_store):
    first = Cycle(project, state_store=state_store)
    first.work("claims.txt")
    assert first.statuses("check", "write-claims", "publish") == {
        "write-claims": "COMPLETED",
        "publish": "COMPLETED",
    }
    first.workflow.persistence_listener.flush()
    first.review("claims", 1, [FAILURE])

    # The second process restores the session of the first.
    second = Cycle(project, first.session.session_id, state_store)
    second.workflow.seed_from_state()

    # The plain task is trusted for the TTL of the workflow. The producer
    # seeds as STALE and its next check reads the review.
    assert second.workflow.store[second["publish"]] is S.COMPLETED
    assert second.workflow.store[second["write-claims"]] is S.STALE
    assert second.statuses("run", "write-claims") == {"write-claims": "ACTION_REQUIRED"}


# --- the dependency_statuses read ---------------------------------------------------


def test_the_read_serves_the_live_status_of_each_dependency(project):
    cycle = Cycle(project)
    cycle.review("claims", 1, [FAILURE])
    cycle.submit("check", "review-claims")

    statuses = cycle.client.dependency_statuses(cycle["review-claims"].identity_key)

    assert statuses == (
        DependencyStatus(
            key=cycle["write-claims"].identity_key,
            label="write-claims",
            status="ACTION_REQUIRED",
        ),
    )
    assert cycle.client.dependency_statuses(cycle["write-claims"].identity_key) == ()
    # The skipped producer is left out.
    assert cycle.client.dependency_statuses(cycle["review-retired"].identity_key) == ()
    with pytest.raises(RequestError, match="no-such-task"):
        cycle.client.dependency_statuses("no-such-task")


def test_the_websocket_and_mcp_serve_the_read(project):
    cycle = Cycle(project)
    cycle.review("claims", 1, [FAILURE])
    cycle.submit("check", "review-claims")
    key = cycle["review-claims"].identity_key
    local = cycle.client.dependency_statuses(key)

    process = ServedProcess(cycle.registry).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    try:
        remote = client.session(cycle.session.session_id).dependency_statuses(key)
    finally:
        client.close()
        process.stop()
    (served,) = call_tools(
        mcp_app(cycle.registry),
        [
            (
                "dependency_statuses",
                {"session_id": cycle.session.session_id, "task_key": key},
            )
        ],
    )

    assert remote == local
    served = served if isinstance(served, list) else [served]
    assert served == [
        {
            "key": cycle["write-claims"].identity_key,
            "label": "write-claims",
            "status": "ACTION_REQUIRED",
        }
    ]
