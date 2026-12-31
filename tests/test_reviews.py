"""Reviews: reviewer tasks review the work of producer tasks. The relation comes
from the dependencies, the paths from identity keys, a change of the work asks
every reviewer of the producer again, and each status is the answer of the task's own gate
and check. The reads serve the files over the local client, the websocket and
MCP."""

import dataclasses
import os
import shutil
import stat
from pathlib import Path

import pytest

from winslow import Producer, Reviewer, Task
import yaml

from winslow.client.local import LocalSessionClient
from winslow.client.websocket import RemoteAppClient
from winslow.conf import settings
from winslow.constants import Mode
from winslow.exceptions import MisconfigurationError, ReviewCycleError
from winslow.model import ReviewEdge
from winslow.review import files as review_files
from winslow.review import (
    Edge,
    ReviewFolder,
    carried_from,
    fingerprint,
    producer_edges,
    review_passed,
)
from winslow.session import Session, SessionRegistry
from winslow.task.status import PASSING_STATUSES as PASSING
from winslow.task.status import TaskStatus as S

from harness import TOKEN, build_workflow, workflow_repo
from review_project import write_project
from test_client_websocket import ServedProcess
from test_serve_mcp import call_tools, mcp_app

CHAPTERS = ("write-chapter (1)", "write-chapter (2)")
FAILURE = {"says": "chapter 1 kills Mara, chapter 2 has her at the wedding"}


@pytest.fixture
def project(tmp_path, monkeypatch):
    with workflow_repo(write_project(tmp_path / "project")) as directory:
        # The work files are relative to the working directory, and the
        # review files live under REVIEWS_DIR, both inside the project.
        monkeypatch.chdir(directory)
        monkeypatch.setattr(settings, "REVIEWS_DIR", str(Path(directory) / "reviews"))
        yield Path(directory)


class Story:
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

    def key(self, label):
        return self[label].identity_key

    def submit(self, action, *labels, options=None):
        """Run one batch over the labelled tasks; return {label: TaskOutcome}."""
        keys = tuple(self.key(label) for label in labels)
        ack = getattr(self.client, f"{action}_tasks")(keys=keys, options=options)
        assert ack.accepted, ack.reason
        self.workflow.runner.get_batch(ack.batch_uuid).wait()
        labels_by_key = {task.identity_key: label for label, task in self.tasks.items()}
        outcomes = self.client.batch(ack.batch_uuid).tasks
        return {labels_by_key[key]: outcome for key, outcome in outcomes.items()}

    def statuses(self, action, *labels, **kwargs):
        outcomes = self.submit(action, *labels, **kwargs)
        return {label: outcome.status for label, outcome in outcomes.items()}

    def round(self, reviewer, number, files, fingerprint=None):
        """Write a round of the reviewer by hand. files maps a producer label to
        its failures, or to (failures, actioned). The file holds the fingerprint
        of its producer as it stands, unless one is given. Return {label: path}."""
        folder = self[reviewer].review_folder.round_path(number)
        folder.mkdir(parents=True, exist_ok=True)
        paths = {}
        for label, value in files.items():
            failures, actioned = value if isinstance(value, tuple) else (value, False)
            paths[label] = folder / f"{self.key(label)}.yaml"
            read = fingerprint or self[label].review_fingerprint()
            data = {"failures": failures, "actioned": actioned, "fingerprint": read}
            paths[label].write_text(yaml.safe_dump(data))
        return paths

    def state(self, reviewer, producer):
        """Return the state of the producer with the reviewer, from the
        review_files read."""
        files = self.client.review_files(self.key(producer))
        return files.producer[self.key(reviewer)].state

    def write(self, *chapters, text="done"):
        for label in chapters:
            path = self.root / "work" / f"chapter-{label[-2]}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)


def reviewed(story, reviewer):
    """Return the keys of the producers that the reviewer reviews."""
    return tuple(task.identity_key for task in story[reviewer].reviewed_tasks)


def reviewers(story, producer):
    """Return the keys of the reviewers of the producer."""
    return tuple(task.identity_key for task in story[producer].reviewers)


def passing(story, reviewer):
    """Let the reviewer pass every producer in a new round."""
    task = story[reviewer]
    return task.write_review({}, task.get_fingerprints())


# --- the relation and the paths ----------------------------------------------------


def test_a_reviewer_reviews_its_producer_dependencies(project):
    story = Story(project)

    assert reviewed(story, "check-facts") == tuple(story.key(c) for c in CHAPTERS)
    assert reviewed(story, "check-outline") == (story.key("write-outline"),)
    # check-facts depends on the outline but declines it in should_review(task); the
    # plain fetch-sources and the skipped shadow-check take no part.
    assert reviewers(story, "write-chapter (1)") == (
        story.key("check-facts"),
        story.key("check-style"),
    )
    assert story["shadow-check"].reviewed_tasks == ()


def test_a_group_dependency_and_a_reviewer_dependency_keep_pipeline_order(project):
    story = Story(project)

    # audit-outline names the outline through its group and depends on
    # check-outline, a reviewer that it does not review.
    assert reviewed(story, "audit-outline") == (story.key("write-outline"),)
    assert reviewers(story, "write-outline") == (
        story.key("check-outline"),
        story.key("audit-outline"),
    )


def test_the_paths_come_from_the_identity_keys(project):
    story = Story(project)
    reviewer = story["check-facts"]

    folder = passing(story, "check-facts")

    assert reviewer.review_folder.path == (
        project / "reviews" / story.workflow.cache_namespace / reviewer.identity_key
    )
    assert folder == reviewer.review_folder.round_path(1)
    assert sorted(path.name for path in folder.iterdir()) == sorted(
        f"{story.key(c)}.yaml" for c in CHAPTERS
    )


# --- the statuses ------------------------------------------------------------------


def test_a_reviewer_waits_until_its_producers_are_complete(project):
    story = Story(project)
    story.write("write-chapter (1)")

    outcomes = story.submit("check", "check-facts", "check-style")

    assert {label: outcome.status for label, outcome in outcomes.items()} == {
        "check-facts": "BLOCKED",
        "check-style": "BLOCKED",
        "write-chapter (1)": "COMPLETED",
        "write-chapter (2)": "FAILED",
    }
    facts = outcomes["check-facts"]
    assert facts.signal_message == ("waiting for producers: write-chapter (2) (FAILED)")
    assert facts.signal_context == {"tasks": [story.key(CHAPTERS[1])]}


def test_no_round_asks_each_reviewer_for_a_review(project):
    story = Story(project)
    story.write(*CHAPTERS)

    outcomes = story.submit("check", "check-facts", "check-style")

    assert {label: outcome.status for label, outcome in outcomes.items()} == {
        "check-facts": "ACTION_REQUIRED",
        "check-style": "ACTION_REQUIRED",
        **dict.fromkeys(CHAPTERS, "COMPLETED"),
    }
    facts = outcomes["check-facts"]
    assert facts.signal_message == "the work is not reviewed as it stands"
    assert facts.signal_context == {"tasks": [story.key(c) for c in CHAPTERS]}


def test_a_failure_asks_the_producer_and_holds_both_reviewers(project):
    story = Story(project)
    story.write(*CHAPTERS)
    story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})

    outcomes = story.submit("check", "check-facts", "check-style")

    producer = outcomes[CHAPTERS[0]]
    assert (producer.status, producer.signal_message) == (
        "ACTION_REQUIRED",
        "the reviews have failures",
    )
    assert producer.signal_context == {
        "failures": {story.key("check-facts"): [FAILURE]}
    }
    assert outcomes[CHAPTERS[1]].status == "COMPLETED"
    # Both reviewers wait: the chapter is about to change. The style reviewer
    # has no round yet, and does not review a chapter that changes.
    for reviewer in ("check-facts", "check-style"):
        waiting = outcomes[reviewer]
        assert (waiting.status, waiting.signal_message) == (
            "BLOCKED",
            "waiting for producers: write-chapter (1) (ACTION REQUIRED)",
        )
        assert waiting.signal_context == {"tasks": [story.key(CHAPTERS[0])]}
    assert story.state("check-facts", CHAPTERS[0]) == "fix"


def test_two_reviewers_fail_one_producer(project):
    story = Story(project)
    story.write(*CHAPTERS)
    story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story.round("check-style", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})

    outcomes = story.submit("check", "check-facts", "check-style")

    assert outcomes[CHAPTERS[0]].signal_context == {
        "failures": {
            story.key("check-facts"): [FAILURE],
            story.key("check-style"): [FAILURE],
        }
    }
    # One change of the work answers both.
    story.write(CHAPTERS[0], text="fixed")
    assert story.statuses("check", "check-facts", "check-style") == {
        **dict.fromkeys(CHAPTERS, "COMPLETED"),
        "check-facts": "ACTION_REQUIRED",
        "check-style": "ACTION_REQUIRED",
    }


def test_the_gate_of_the_task_itself_runs_after_the_reviews(project):
    story = Story(project)
    passing(story, "check-outline")
    passing(story, "audit-outline")
    assert story.statuses("check", "write-outline") == {"write-outline": "COMPLETED"}

    (project / "work").mkdir(exist_ok=True)
    (project / "work" / "outline.hold").write_text("")
    outcome = story.submit("check", "write-outline")["write-outline"]

    assert (outcome.status, outcome.signal_message) == (
        "BLOCKED",
        "the outline is on hold",
    )


def test_a_change_of_the_work_answers_a_failure_and_asks_every_reviewer(project):
    story = Story(project)
    story.write(*CHAPTERS)
    passing(story, "check-style")
    story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})

    # The producer changes its work and writes no review file.
    story.write(CHAPTERS[0], text="fixed")

    outcomes = story.submit("check", "check-facts", "check-style")
    assert {label: outcome.status for label, outcome in outcomes.items()} == {
        **dict.fromkeys(CHAPTERS, "COMPLETED"),
        "check-facts": "ACTION_REQUIRED",
        "check-style": "ACTION_REQUIRED",
    }
    assert outcomes["check-style"].signal_context == {"tasks": [story.key(CHAPTERS[0])]}
    assert story[CHAPTERS[0]].get_review_failures() == {}


def test_actioned_on_the_same_work_waits_for_a_person(project):
    story = Story(project)
    story.write(*CHAPTERS)
    passing(story, "check-style")
    producer = story[CHAPTERS[0]]
    path = story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})[
        CHAPTERS[0]
    ]

    # The producer leaves its work as it is, and sets actioned in the file.
    path.write_text(path.read_text().replace("actioned: false", "actioned: true"))
    outcomes = story.submit("check", "check-facts", "check-style")

    blocked = outcomes[CHAPTERS[0]]
    assert (blocked.status, blocked.signal_message) == (
        "BLOCKED",
        "actioned, but the work is the version that failed",
    )
    assert blocked.signal_context == {"failures": {story.key("check-facts"): [FAILURE]}}
    assert story.state("check-facts", CHAPTERS[0]) == "declined"
    assert {outcomes[r].status for r in ("check-facts", "check-style")} == {"BLOCKED"}

    # A person finds the failure wrong and removes it from the file.
    path.write_text(
        yaml.safe_dump({**yaml.safe_load(path.read_text()), "failures": []})
    )

    assert producer.get_review_failures() == {}
    assert story.statuses("check", "check-facts", "check-style") == {
        **dict.fromkeys(CHAPTERS, "COMPLETED"),
        "check-facts": "COMPLETED",
        "check-style": "COMPLETED",
    }


def test_actioned_on_changed_work_asks_the_reviewer(project):
    story = Story(project)
    story.write(*CHAPTERS)
    story.round("check-facts", 1, {CHAPTERS[0]: ([FAILURE], True), CHAPTERS[1]: []})

    story.write(CHAPTERS[0], text="fixed")

    assert story.state("check-facts", CHAPTERS[0]) == "review"


def test_a_failure_is_open_again_when_the_work_goes_back(project):
    story = Story(project)
    story.write(*CHAPTERS)
    story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story.write(CHAPTERS[0], text="fixed")
    assert story[CHAPTERS[0]].get_review_failures() == {}
    assert story.state("check-facts", CHAPTERS[0]) == "review"

    story.write(CHAPTERS[0])

    assert story[CHAPTERS[0]].get_review_failures() == {
        story.key("check-facts"): [FAILURE]
    }
    assert story.statuses("check", CHAPTERS[0])[CHAPTERS[0]] == "ACTION_REQUIRED"


def test_a_change_by_a_reviewer_asks_every_reviewer(project):
    story = Story(project)
    story.write(*CHAPTERS)
    passing(story, "check-facts")
    style = story["check-style"]

    # The style reviewer rewords chapter 1 itself, and sends no failure.
    fingerprints = style.get_fingerprints()
    story.write(CHAPTERS[0], text="the citadel of Messina")
    style.write_review({}, fingerprints)

    # The fact reviewer did not read the new words. The style reviewer read the
    # words before its change, so it reviews once more as well.
    assert story.statuses("check", "check-facts", "check-style") == {
        **dict.fromkeys(CHAPTERS, "COMPLETED"),
        "check-facts": "ACTION_REQUIRED",
        "check-style": "ACTION_REQUIRED",
    }
    passing(story, "check-facts")
    passing(story, "check-style")
    assert story.statuses("check", "check-facts", "check-style") == {
        **dict.fromkeys(CHAPTERS, "COMPLETED"),
        "check-facts": "COMPLETED",
        "check-style": "COMPLETED",
    }


def test_a_change_by_hand_asks_every_reviewer_and_a_change_back_does_not(project):
    story = Story(project)
    story.write(*CHAPTERS)
    passing(story, "check-facts")
    passing(story, "check-style")
    reviewers = ("check-facts", "check-style")

    story.write(CHAPTERS[1], text="edited by a person")

    assert [story.state(r, CHAPTERS[1]) for r in reviewers] == ["review", "review"]
    assert [story.state(r, CHAPTERS[0]) for r in reviewers] == ["passed", "passed"]

    story.write(CHAPTERS[1])

    assert [story.state(r, CHAPTERS[1]) for r in reviewers] == ["passed", "passed"]


def test_a_new_round_of_one_reviewer_leaves_the_other_asked(project):
    story = Story(project)
    story.write(*CHAPTERS)
    passing(story, "check-style")
    story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story.write(CHAPTERS[0], text="fixed")

    passing(story, "check-facts")

    # The style reviewer holds the fingerprint of the work before the fix.
    assert story.statuses("check", "check-facts", "check-style") == {
        **dict.fromkeys(CHAPTERS, "COMPLETED"),
        "check-facts": "COMPLETED",
        "check-style": "ACTION_REQUIRED",
    }
    passing(story, "check-style")
    assert story.statuses("check", "check-style")["check-style"] == "COMPLETED"


def test_a_file_with_another_fingerprint_asks_for_a_review(project):
    story = Story(project)
    story.round(
        "check-style", 1, {CHAPTERS[0]: [], CHAPTERS[1]: []}, fingerprint="other"
    )

    assert story.state("check-style", CHAPTERS[0]) == "review"


def test_a_producer_with_no_file_in_the_last_round_asks_for_a_review(project):
    story = Story(project)
    story.write(*CHAPTERS)
    story.round("check-facts", 1, {CHAPTERS[0]: []})

    assert story.statuses("check", "check-facts")["check-facts"] == "ACTION_REQUIRED"
    assert story.state("check-facts", CHAPTERS[1]) == "review"


def test_a_change_during_a_review_asks_for_the_next_review(project):
    story = Story(project)
    story.write(*CHAPTERS)
    reviewer = story["check-facts"]

    fingerprints = reviewer.get_fingerprints()
    story.write(CHAPTERS[0], text="changed during the review")
    reviewer.write_review({}, fingerprints)

    # The round read the work before the change, so the change is not reviewed.
    assert story.state("check-facts", CHAPTERS[0]) == "review"
    assert story.state("check-facts", CHAPTERS[1]) == "passed"


def test_a_reviewer_with_no_producer_is_complete(project):
    story = Story(project)

    assert story.statuses("check", "review-retired") == {"review-retired": "COMPLETED"}
    assert story["review-retired"].get_fingerprints() == {}


# --- the limit ---------------------------------------------------------------------


def test_a_round_for_one_producer_is_no_review_of_the_other(project):
    story = Story(project)
    story.write(*CHAPTERS)
    style = story["check-style"]
    story.round("check-style", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story.write(CHAPTERS[0], text="fixed")
    passing(story, "check-style")

    # The failures of chapter 1 count. Chapter 2 passed each round, and its
    # second file repeats its first.
    counts = [style._review_count(story[chapter]) for chapter in CHAPTERS]
    assert counts == [1, 0]
    assert story.state("check-style", CHAPTERS[0]) == "passed"
    assert story.statuses("check", "check-style")["check-style"] == "COMPLETED"


def test_passed_rounds_of_a_changed_producer_do_not_count(project):
    story = Story(project)
    facts = story["check-facts"]
    assert facts.get_max_reviews() == 5

    # Each change comes from outside the review, and each review passes.
    for number in range(6):
        story.write(*CHAPTERS, text=f"edited by a person {number}")
        passing(story, "check-facts")

    counts = [facts._review_count(story[chapter]) for chapter in CHAPTERS]
    assert counts == [0, 0]
    assert [story.state("check-facts", chapter) for chapter in CHAPTERS] == [
        "passed",
        "passed",
    ]
    story.write(CHAPTERS[0], text="edited once more")
    assert story.state("check-facts", CHAPTERS[0]) == "review"


def test_failed_rounds_reach_the_limit(project):
    story = Story(project)
    story.write(*CHAPTERS)
    facts = story["check-facts"]
    for number in range(5):
        story.write(CHAPTERS[0], text=f"fix {number}")
        story.round(
            "check-facts", number + 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []}
        )
    story.write(CHAPTERS[0], text="the last fix")

    outcomes = story.submit("check", "check-facts")

    assert outcomes["check-facts"].status == "BLOCKED"
    assert outcomes["check-facts"].signal_message == "the limit is reached"
    assert outcomes["check-facts"].signal_context == {"tasks": [story.key(CHAPTERS[0])]}
    counts = [facts._review_count(story[chapter]) for chapter in CHAPTERS]
    assert counts == [5, 0]


def test_failures_count_and_passes_do_not(project):
    story = Story(project)
    facts = story["check-facts"]
    for number, failures in enumerate([[FAILURE], [], [FAILURE], [], [], [FAILURE]]):
        story.write(*CHAPTERS, text=f"version {number}")
        story.round("check-facts", number + 1, {CHAPTERS[0]: failures, CHAPTERS[1]: []})

    counts = [facts._review_count(story[chapter]) for chapter in CHAPTERS]
    assert counts == [3, 0]
    assert story.state("check-facts", CHAPTERS[0]) == "fix"


def test_a_person_raises_the_limit_to_allow_one_more_review(project, monkeypatch):
    story = Story(project)
    story.write(*CHAPTERS)
    style = story["check-style"]
    story.round("check-style", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story.write(CHAPTERS[0], text="changed")
    story.round("check-style", 2, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story.write(CHAPTERS[0], text="changed again")

    outcomes = story.submit("check", "check-style")
    assert outcomes["check-style"].status == "BLOCKED"
    assert outcomes["check-style"].signal_message == "the limit is reached"
    assert outcomes["check-style"].signal_context == {"tasks": [story.key(CHAPTERS[0])]}
    # The failures stand for the work before the change, so the chapter has
    # no open failure and keeps its own check.
    assert outcomes[CHAPTERS[0]].status == "COMPLETED"
    assert story.state("check-style", CHAPTERS[0]) == "limit"

    monkeypatch.setattr(type(style), "max_reviews", 3)

    assert story.statuses("check", "check-style")["check-style"] == "ACTION_REQUIRED"


def test_rounds_that_all_repeat_reach_the_limit(project):
    story = Story(project)
    story.write(*CHAPTERS)
    facts = story["check-facts"]
    fingerprints = facts.get_fingerprints()
    story.write(CHAPTERS[0], text="edited by a person")

    # An agent writes each round with the fingerprints of the round before, so
    # no round reads the edit. The first round reads new work, and each later
    # round repeats it.
    for _ in range(6):
        facts.write_review({}, fingerprints)

    counts = [facts._review_count(story[chapter]) for chapter in CHAPTERS]
    assert counts == [5, 5]
    assert story.statuses("check", "check-facts")["check-facts"] == "BLOCKED"


def test_failures_at_the_limit_wait_for_a_person(project):
    story = Story(project)
    story.write(*CHAPTERS)
    # check-style allows two reviews. Chapter 1 has two: a round with
    # failures counts, also when the work is the same. Chapter 2 passed.
    story.round("check-style", 1, {CHAPTERS[0]: [], CHAPTERS[1]: []})
    story.round("check-style", 2, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story.round("check-style", 3, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})

    outcomes = story.submit("check", "check-style")

    blocked = outcomes[CHAPTERS[0]]
    assert (blocked.status, blocked.signal_message) == (
        "BLOCKED",
        "a reviewer reached its limit",
    )
    assert blocked.signal_context == {"failures": {story.key("check-style"): [FAILURE]}}
    assert outcomes[CHAPTERS[1]].status == "COMPLETED"
    assert outcomes["check-style"].signal_message == (
        "waiting for producers: write-chapter (1) (BLOCKED)"
    )
    style = story["check-style"]
    counts = [style._review_count(story[chapter]) for chapter in CHAPTERS]
    assert counts == [2, 0]
    assert [story.state("check-style", chapter) for chapter in CHAPTERS] == [
        "limit",
        "passed",
    ]


# --- the files ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, problem",
    [
        ("", "is empty"),
        ("failures: []\nactioned: false\n", "has no fingerprint - write the"),
        # A file of Winslow 0.9 holds seen, and no fingerprint.
        ("failures: []\nseen: 2\n", 'has no fingerprint .* add fingerprint: ""'),
        # YAML reads unquoted digits as a number.
        ("failures: []\nfingerprint: 17\n", "has fingerprint: 17, which is not text"),
        ("failures: [one]\nfingerprint: a\n", "has a failure that is not a mapping"),
        (
            "failures: []\nfingerprint: a\nafter: 17\n",
            "has after: 17, which is not text",
        ),
        (
            "failures: []\nfingerprint: a\nnote: !!binary aGk=\n",
            "holds a value that is not JSON data",
        ),
        ("failures: [\n", "is unreadable"),
    ],
)
def test_a_malformed_file_errors_its_producer_and_holds_its_reviewer(
    project, text, problem
):
    story = Story(project)
    story.write(*CHAPTERS)
    path = story.round("check-facts", 1, {CHAPTERS[0]: [], CHAPTERS[1]: []})[
        CHAPTERS[0]
    ]
    path.write_text(text)

    statuses = story.statuses("check", "check-facts")

    assert (statuses[CHAPTERS[0]], statuses["check-facts"]) == ("ERROR", "BLOCKED")
    assert statuses[CHAPTERS[1]] == "COMPLETED"
    with pytest.raises(ReviewCycleError, match=problem):
        story[CHAPTERS[0]].get_review_failures()


def test_only_round_folders_count_and_a_stray_file_is_reported(project, caplog):
    story = Story(project)
    story.write(*CHAPTERS)
    passing(story, "check-facts")
    folder = story["check-facts"].review_folder.path
    (folder / ".review-2.abc.tmp").mkdir()
    (folder / "review-09").mkdir()
    (folder / "review-5.yaml").write_text("failures: []")
    stray = folder / "review-1" / "write-chapter-renamed.yaml"
    stray.write_text(
        yaml.safe_dump({"failures": [FAILURE], "actioned": False, "fingerprint": "a"})
    )

    with caplog.at_level("WARNING"):
        assert story["check-facts"].review_folder.last_round == 1
        story.statuses("check", "check-facts")

    assert any(
        "write-chapter-renamed.yaml has failures" in r.getMessage()
        for r in caplog.records
    )


def test_write_review_checks_its_arguments_and_refuses_a_second_writer(
    project, monkeypatch
):
    story = Story(project)
    reviewer = story["check-facts"]
    fingerprints = reviewer.get_fingerprints()

    with pytest.raises(ReviewCycleError, match="does not review"):
        reviewer.write_review({story.key("write-outline"): []}, fingerprints)
    with pytest.raises(ReviewCycleError, match="takes a fingerprint as text"):
        reviewer.write_review({}, {})
    with pytest.raises(ReviewCycleError, match="takes a fingerprint as text"):
        reviewer.write_review({}, {**fingerprints, story.key(CHAPTERS[0]): 1})
    with pytest.raises(ReviewCycleError, match="takes a list of mappings"):
        reviewer.write_review({story.key(CHAPTERS[0]): ["a reason"]}, fingerprints)

    first = reviewer.write_review({story.key(CHAPTERS[0]): [FAILURE]}, fingerprints)
    # A second writer that still sees no round.

    def zero(self):
        return 0

    monkeypatch.setattr(ReviewFolder, "last_round", property(zero))
    with pytest.raises(ReviewCycleError, match="another writer wrote it first"):
        reviewer.write_review({}, fingerprints)
    assert sorted(p.name for p in first.parent.iterdir()) == ["review-1"]


def test_a_round_file_has_the_default_mode(project):
    story = Story(project)
    umask = os.umask(0)
    os.umask(umask)

    fresh = passing(story, "check-style") / f"{story.key(CHAPTERS[0])}.yaml"

    assert stat.S_IMODE(fresh.stat().st_mode) == 0o666 & ~umask
    assert yaml.safe_load(fresh.read_text()) == {
        "failures": [],
        "actioned": False,
        "fingerprint": story[CHAPTERS[0]].review_fingerprint(),
    }


# --- the fingerprint ---------------------------------------------------------------


def test_a_fingerprint_that_is_not_text_is_refused(project, monkeypatch):
    story = Story(project)
    passing(story, "check-facts")
    chapter = type(story[CHAPTERS[0]])

    def numeric_fingerprint(self):
        return 3

    monkeypatch.setattr(chapter, "review_fingerprint", numeric_fingerprint)

    with pytest.raises(ReviewCycleError, match="returned 3, which is not text"):
        story["check-facts"].get_fingerprints()
    with pytest.raises(ReviewCycleError, match="returned 3, which is not text"):
        story[CHAPTERS[0]].get_review_failures()
    assert story.statuses("check", "check-facts") == {
        **dict.fromkeys(CHAPTERS, "ERROR"),
        "check-facts": "BLOCKED",
    }


def test_fingerprint_follows_the_content_and_not_the_place(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    for root in (first, second):
        (root / "book" / "part").mkdir(parents=True)
        (root / "book" / "part" / "one.md").write_text("one")
        (root / "book" / "two.md").write_text("two")
        (root / "notes.md").write_text("notes")

    def read(root):
        return fingerprint(root / "notes.md", root / "book", root / "absent")

    before = read(first)
    assert len(before) == 64
    # The same content in another place.
    assert read(second) == before

    (first / "book" / "part" / "one.md").write_text("ONE")
    changed = read(first)
    (first / "book" / "part" / "one.md").write_text("one")
    (first / "book" / "two.md").rename(first / "book" / "three.md")
    renamed = read(first)

    assert len({before, changed, renamed}) == 3
    assert fingerprint(first / "book", first / "notes.md") != fingerprint(
        first / "notes.md", first / "book"
    )


def test_fingerprint_tells_similar_inputs_apart(tmp_path):
    def file(name, text):
        path = tmp_path / name
        path.write_text(text)
        return path

    def directory(name, files):
        path = tmp_path / name
        path.mkdir()
        for file_name, text in files.items():
            (path / file_name).write_text(text)
        return path

    empty_file, empty_directory = file("empty", ""), directory("none", {})
    inputs = [
        (file("ab", "ab"), file("c", "c")),
        (file("a", "a"), file("bc", "bc")),
        (empty_file,),
        (empty_directory,),
        (tmp_path / "absent",),
        (file("word", "missing"),),
        # A file inside a directory, and the same file after the directory.
        (directory("holds", {"file": "x"}),),
        (empty_directory, file("x", "x")),
    ]

    assert len({fingerprint(*paths) for paths in inputs}) == len(inputs)
    with pytest.raises(ReviewCycleError, match="got no path"):
        fingerprint()


def test_fingerprint_follows_a_link_and_names_a_path_it_cannot_read(tmp_path):
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "one.md").write_text("one")
    (tmp_path / "book").mkdir()
    (tmp_path / "book" / "part").symlink_to(tmp_path / "shared")

    before = fingerprint(tmp_path / "book")
    (tmp_path / "shared" / "one.md").write_text("ONE")

    assert fingerprint(tmp_path / "book") != before
    (tmp_path / "book" / "gone.md").symlink_to(tmp_path / "nowhere")
    with pytest.raises(ReviewCycleError, match="cannot read .*book"):
        fingerprint(tmp_path / "book")


# --- the startup checks ------------------------------------------------------------


@pytest.mark.parametrize(
    "workflow, named",
    [
        ("both-mixins", "SelfReviewing is both a Producer and a Reviewer"),
        ("wrong-order", "Draft declares Producer after Task"),
        ("ttl-set", "Trusted is a review task and sets check_ttl = 60"),
        ("premier-producer", "Setup is a premier Producer"),
        (
            "no-fingerprint",
            "Draft is a Producer and does not define review_fingerprint",
        ),
        ("forgotten-mixin", "CheckDraft is a Reviewer, and none of its dependencies"),
        (
            "unknown-review-type",
            r"CheckDraft sets content_types = \('fact',\), and no producer",
        ),
        ("content-types-empty-name", r"Draft sets content_types = \['wording', ''\]"),
        ("own-changes-not-bool", "CheckDraft sets reviews_own_changes = 'yes'"),
    ],
)
def test_a_wrong_declaration_stops_the_workflow_at_startup(project, workflow, named):
    with pytest.raises(MisconfigurationError, match=named):
        build_workflow(project, workflow, Mode.TUI)


def test_the_checks_skip_the_skipped_tasks(project):
    story = Story(project)

    # legacy-check would fail the forgotten-mixin check if it were eligible.
    assert story.workflow.store[story["legacy-check"]] is S.SKIPPED
    assert story.workflow.store[story["shadow-check"]] is S.SKIPPED
    assert story.workflow.store[story["retired-draft"]] is S.SKIPPED


# --- the engine ---------------------------------------------------------------------


def test_a_batch_that_names_a_reviewer_takes_its_producers(project):
    story = Story(project)

    assert set(story.submit("check", "check-facts")) == {"check-facts", *CHAPTERS}
    assert set(story.submit("check", CHAPTERS[0])) == {CHAPTERS[0]}


def test_force_success_reaches_the_producers_of_a_named_reviewer(project):
    story = Story(project)

    assert story.statuses("run", "check-style", options={"force_success": True}) == {
        "check-style": "FORCE_SUCCESS",
        **dict.fromkeys(CHAPTERS, "FORCE_SUCCESS"),
    }


def test_a_producer_and_a_reviewer_with_a_run_go_round(project):
    story = Story(project)
    planned = project / "work" / "report-failures.json"
    planned.parent.mkdir(parents=True, exist_ok=True)
    planned.write_text('[{"says": "too short"}]')

    first = story.statuses("run", "review-report")
    # The producer ran before the review existed. It acts on it next batch.
    assert first == {"draft-report": "COMPLETED", "review-report": "BLOCKED"}

    planned.write_text("[]")
    second = story.statuses("run", "review-report")

    assert second == {"draft-report": "COMPLETED", "review-report": "COMPLETED"}
    reviewer, producer = story["review-report"], story["draft-report"]
    files = reviewer.review_folder.files(producer.identity_key)
    # The run of the producer changed the draft, and wrote no review file.
    assert [(f.failures != [], f.actioned) for f in files] == [
        (True, False),
        (False, False),
    ]
    # The second round read the draft that answered the first.
    assert files[0].fingerprint != files[1].fingerprint == producer.review_fingerprint()


def test_a_reviewer_with_a_run_that_changes_the_work_runs_one_more_round(project):
    story = Story(project)
    assert story.statuses("run", "review-report")["review-report"] == "COMPLETED"
    (project / "work" / "report-reworded.txt").write_text("a reworded draft")
    (project / "work" / "report.txt").write_text("a draft that a person edited")

    # The run reads the edited draft and rewords it, so its round is out of
    # date when its check follows.
    first = story.submit("run", "review-report")
    second = story.statuses("run", "review-report")

    assert first["review-report"].status == "FAILED"
    assert (
        first["review-report"].signal_message == "the work is not reviewed as it stands"
    )
    assert second == {"draft-report": "COMPLETED", "review-report": "COMPLETED"}
    assert story["review-report"].review_folder.last_round == 3


def test_a_probe_of_a_reviewer_checks_its_producers_first(project):
    assert Story(project).statuses("run", "review-report") == {
        "draft-report": "COMPLETED",
        "review-report": "COMPLETED",
    }

    # A new session has no status yet. The run of ship probes the reviewer,
    # which is outside the batch, and the reviewer checks its producer.
    later = Story(project)

    assert later.statuses("run", "ship") == {"ship": "COMPLETED"}
    assert later.workflow.store[later["draft-report"]] in PASSING


def test_a_producer_that_passed_is_checked_again_in_a_run_batch(project):
    story = Story(project)
    assert story.statuses("run", "draft-report") == {"draft-report": "COMPLETED"}
    story.round("review-report", 1, {"draft-report": [FAILURE]})

    assert story.statuses("run", "draft-report") == {"draft-report": "COMPLETED"}
    # The run changed the draft, so the failure is answered.
    assert story["draft-report"].get_review_failures() == {}
    assert story.state("review-report", "draft-report") == "review"


def test_a_review_task_ignores_the_check_ttl_and_rechecks_after_a_restore(
    project, state_store
):
    first = Story(project, state_store=state_store)
    first.write(CHAPTERS[0])
    assert first.statuses("check", CHAPTERS[0], "publish") == {
        CHAPTERS[0]: "COMPLETED",
        "publish": "COMPLETED",
    }
    first.workflow.persistence_listener.flush()
    first.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})

    second = Story(project, first.session.session_id, state_store)
    second.workflow.seed_from_state()

    assert second.workflow.effective_check_ttl(second["publish"]) == 3600
    assert second.workflow.effective_check_ttl(second[CHAPTERS[0]]) is None
    assert second.workflow.store[second["publish"]] is S.COMPLETED
    assert second.workflow.store[second[CHAPTERS[0]]] is S.STALE
    assert second.statuses("run", CHAPTERS[0]) == {CHAPTERS[0]: "ACTION_REQUIRED"}


# --- the review_files read -----------------------------------------------------------


def test_review_files_serves_the_paths_and_the_fingerprints(project):
    story = Story(project)
    story.round("check-style", 1, {CHAPTERS[0]: ([FAILURE], True), CHAPTERS[1]: []})
    story.round("check-style", 2, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})

    reviewer = story.client.review_files(story.key("check-style"))
    producer = story.client.review_files(story.key(CHAPTERS[0]))
    plain = story.client.review_files(story.key("publish"))

    style = story["check-style"]
    assert reviewer.producer is None
    assert reviewer.reviewer.folder == str(style.review_folder.path.resolve())
    assert reviewer.reviewer.next_round == 3
    assert reviewer.reviewer.fingerprints == {
        story.key(c): story[c].review_fingerprint() for c in CHAPTERS
    }
    assert producer.reviewer is None
    with_style, with_facts = (
        producer.producer[story.key(r)] for r in ("check-style", "check-facts")
    )
    assert (with_style.round, with_style.state) == (2, "limit")
    assert with_style.path == str(
        (style.review_folder.round_path(2) / f"{story.key(CHAPTERS[0])}.yaml").resolve()
    )
    assert (with_facts.round, with_facts.path, with_facts.state) == (
        None,
        None,
        "review",
    )
    assert (plain.reviewer, plain.producer) == (None, None)


def test_the_websocket_and_mcp_serve_review_files(project):
    story = Story(project)
    story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    key = story.key(CHAPTERS[0])
    local = story.client.review_files(key)

    process = ServedProcess(story.registry).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    try:
        remote = client.session(story.session.session_id).review_files(key)
    finally:
        client.close()
        process.stop()
    (served,) = call_tools(
        mcp_app(story.registry),
        [("review_files", {"session_id": story.session.session_id, "task_key": key})],
    )

    assert remote == local
    assert served["reviewer"] is None
    assert served["producer"][story.key("check-facts")]["state"] == "fix"


def test_the_websocket_and_mcp_serve_the_fingerprints_of_a_reviewer(project):
    story = Story(project)
    story.write(*CHAPTERS)
    key = story.key("check-facts")
    expected = {story.key(c): story[c].review_fingerprint() for c in CHAPTERS}

    process = ServedProcess(story.registry).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    try:
        remote = client.session(story.session.session_id).review_files(key)
    finally:
        client.close()
        process.stop()
    (served,) = call_tools(
        mcp_app(story.registry),
        [("review_files", {"session_id": story.session.session_id, "task_key": key})],
    )

    assert remote.reviewer.fingerprints == expected
    assert served["reviewer"]["fingerprints"] == expected


def test_dependency_statuses_serves_the_producers_of_a_reviewer(project):
    story = Story(project)
    story.write(*CHAPTERS)
    story.submit("check", "check-facts")

    statuses = story.client.dependency_statuses(story.key("check-facts"))

    assert {(s.label, s.status) for s in statuses} >= {
        (c, "COMPLETED") for c in CHAPTERS
    }


# --- typed changes -------------------------------------------------------------------

SECTIONS = ("write-section (1)", "write-section (2)")
TYPED = ("review-texts", "check-section-facts", "edit-sections")
AUDIT = "audit-sections"


def write_section(story, label, text):
    """Write the text of the section and return its fingerprint."""
    path = story.root / "work" / f"section-{label[-2]}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return story[label].review_fingerprint()


def typed_story(project):
    """Return a story whose sections each typed reviewer passed."""
    story = Story(project)
    for label in SECTIONS:
        write_section(story, label, "draft")
    for reviewer in (*TYPED, AUDIT):
        passing(story, reviewer)
    return story


def change_by(story, reviewer, label, text, types, failures=None):
    """Let the reviewer change the section during its review, and write its
    round with the types of the change."""
    task = story[reviewer]
    fingerprints = task.get_fingerprints()
    write_section(story, label, text)
    key = story.key(label)
    return task.write_review(
        {key: failures} if failures else {}, fingerprints, {key: types}
    )


def typed_round(story, reviewer, label, data):
    """Write the next round of the reviewer by hand, with one file."""
    folder = story[reviewer].review_folder
    path = folder.round_path(folder.last_round + 1) / f"{story.key(label)}.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({"failures": [], "actioned": False, **data}))
    return path


def typed_states(story, label, reviewers=TYPED):
    """Return {reviewer label: (state, carried)} of the section with each of
    the reviewers."""
    labels = {story.key(reviewer): reviewer for reviewer in reviewers}
    return {
        labels[review.reviewer]: (review.state.value, review.carried)
        for review in story[label].review_states()
        if review.reviewer in labels
    }


def asked(project):
    path = project / "work" / "accepts-asked.txt"
    return len(path.read_text().splitlines()) if path.exists() else 0


def test_a_typed_change_asks_only_the_reviewers_of_its_type(project):
    story = typed_story(project)
    section = story[SECTIONS[0]]

    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])

    # review-texts made the change, and check-section-facts reviews facts only.
    assert typed_states(story, SECTIONS[0]) == {
        "review-texts": ("passed", True),
        "check-section-facts": ("passed", True),
        "edit-sections": ("review", False),
    }
    assert story.statuses("check", *TYPED) == {
        **dict.fromkeys(SECTIONS, "COMPLETED"),
        "review-texts": "COMPLETED",
        "check-section-facts": "COMPLETED",
        "edit-sections": "ACTION_REQUIRED",
    }
    assert [story[r].review_folder.last_round for r in TYPED] == [2, 1, 1]
    facts = story["check-section-facts"]
    assert [(r.producer, r.carried) for r in facts.review_states()] == [
        (story.key(SECTIONS[0]), True),
        (story.key(SECTIONS[1]), False),
    ]
    # A project that reads the folders by path reads the same rule.
    folders = [story[r].review_folder.path for r in TYPED]

    def accept(*change):
        return True

    edges = producer_edges(folders, section.identity_key, accept, section.content_types)
    fingerprint_now = section.review_fingerprint()
    assert [edge.types for edge in edges] == [frozenset({"wording"})]
    assert review_passed(
        facts.review_folder.path, section.identity_key, fingerprint_now, edges, ["fact"]
    )
    assert not review_passed(
        story["edit-sections"].review_folder.path,
        section.identity_key,
        fingerprint_now,
        edges,
        None,
    )


def test_a_typed_change_of_a_reviewed_type_asks_that_reviewer(project):
    story = typed_story(project)

    change_by(story, "review-texts", SECTIONS[0], "a new date", ["fact"])

    assert typed_states(story, SECTIONS[0]) == {
        "review-texts": ("passed", True),
        "check-section-facts": ("review", False),
        "edit-sections": ("review", False),
    }


def test_an_untyped_change_after_a_typed_change_asks_every_reviewer(project):
    story = typed_story(project)
    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])

    write_section(story, SECTIONS[0], "rewritten by the producer")

    assert typed_states(story, SECTIONS[0]) == dict.fromkeys(TYPED, ("review", False))


def test_two_typed_changes_in_a_row_carry_over_together(project):
    story = typed_story(project)

    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])
    change_by(story, "edit-sections", SECTIONS[0], "reworded again", ["wording"])

    assert typed_states(story, SECTIONS[0]) == {
        # The change of edit-sections is of a type that review-texts reviews.
        "review-texts": ("review", False),
        "check-section-facts": ("passed", True),
        "edit-sections": ("passed", True),
    }


def test_two_typed_changes_from_one_fingerprint_do_not_join(project):
    story = typed_story(project)
    before = story[SECTIONS[0]].review_fingerprint()
    first = write_section(story, SECTIONS[0], "reworded by review-texts")
    second = write_section(story, SECTIONS[0], "reworded by edit-sections")
    for reviewer, after in (("review-texts", first), ("edit-sections", second)):
        typed_round(
            story,
            reviewer,
            SECTIONS[0],
            {"fingerprint": before, "changes": ["wording"], "after": after},
        )

    write_section(story, SECTIONS[0], "both rewordings")

    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("review", False)
    # Each after can hold the change of the other author, so both are refused.
    write_section(story, SECTIONS[0], "reworded by edit-sections")
    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("review", False)
    assert [edge.accepted for edge in story[SECTIONS[0]]._edges()] == [False, False]
    assert asked(project) == 0


def test_a_change_inside_the_window_of_another_change_asks_the_reviewers(project):
    story = typed_story(project)
    texts, editor = story["review-texts"], story["edit-sections"]
    key = story.key(SECTIONS[0])
    # Both reviewers read the same version.
    read_by_texts, read_by_editor = texts.get_fingerprints(), editor.get_fingerprints()

    # edit-sections corrects a date, and review-texts rewords the sentence
    # after it. The fingerprint after the rewording holds the new date too.
    write_section(story, SECTIONS[0], "a new date")
    editor.write_review({}, read_by_editor, {key: ["fact"]})
    write_section(story, SECTIONS[0], "a new date, reworded")
    texts.write_review({}, read_by_texts, {key: ["wording"]})

    # check-section-facts did not read the new date.
    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("review", False)


def test_an_empty_content_types_carries_over_each_typed_change(project):
    story = typed_story(project)

    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])
    change_by(story, "edit-sections", SECTIONS[0], "a new date", ["fact"])

    assert typed_states(story, SECTIONS[0], (AUDIT,)) == {AUDIT: ("passed", True)}
    assert story.statuses("check", AUDIT)[AUDIT] == "COMPLETED"
    write_section(story, SECTIONS[0], "rewritten by the producer")
    assert typed_states(story, SECTIONS[0], (AUDIT,)) == {AUDIT: ("review", False)}


def test_a_reviewer_carries_over_a_revert(project):
    story = typed_story(project)
    start = story[SECTIONS[0]].review_fingerprint()

    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])
    middle = story[SECTIONS[0]].review_fingerprint()
    change_by(story, "edit-sections", SECTIONS[0], "draft", ["wording"])
    change_by(story, "review-texts", SECTIONS[0], "reworded at last", ["wording"])

    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("passed", True)
    edges = story[SECTIONS[0]]._edges()
    assert carried_from(edges, "a third reviewer", frozenset({"fact"}), start) == {
        start,
        middle,
        story[SECTIONS[0]].review_fingerprint(),
    }


def test_carried_from_ends_on_a_cycle_and_skips_the_edges_that_wake():
    def edge(author, before, after, types=("wording",), accepted=True):
        return Edge(author, 1, frozenset(types), before, after, accepted)

    edges = [
        edge("a", "x", "y"),
        edge("b", "y", "x"),
        edge("a", "y", "z", types=("fact",)),
        edge("b", "x", "w", accepted=False),
    ]

    assert carried_from(edges, "c", frozenset({"fact"}), "x") == {"x", "y"}
    # The author of an accepted edge carries over it, whatever its type.
    assert carried_from(edges, "a", frozenset({"fact"}), "x") == {"x", "y", "z"}
    assert carried_from(edges, "c", None, "x") == {"x"}
    assert carried_from(edges, "c", frozenset(), "x") == {"x", "y", "z"}


@pytest.mark.parametrize("answer", ["no", "raise"])
def test_a_refused_change_asks_every_reviewer_and_is_asked_once(
    project, caplog, answer
):
    story = typed_story(project)
    (project / "work" / "accepts.txt").write_text(answer)

    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])

    with caplog.at_level("ERROR"):
        for _ in range(3):
            assert typed_states(story, SECTIONS[0]) == dict.fromkeys(
                TYPED, ("review", False)
            )
        story.statuses("check", *TYPED)
    assert asked(project) == 1
    (edge,) = story[SECTIONS[0]]._edges()
    assert not edge.accepted
    raised = any("accepts_change raised" in r.getMessage() for r in caplog.records)
    assert raised is (answer == "raise")


@pytest.mark.parametrize(
    "changes, problem",
    [
        ({"changes": ["wordng"], "after": None}, "does not declare"),
        ({"changes": "wording", "after": None}, "is not a list of types"),
        ({"changes": ["wording"]}, "has changes but no after"),
    ],
)
def test_a_wrong_change_in_a_file_makes_no_edge_and_a_warning(
    project, caplog, changes, problem
):
    story = typed_story(project)
    before = story[SECTIONS[0]].review_fingerprint()
    after = write_section(story, SECTIONS[0], "reworded")
    data = {key: after if key == "after" else value for key, value in changes.items()}
    path = typed_round(
        story, "review-texts", SECTIONS[0], {"fingerprint": before, **data}
    )

    with caplog.at_level("WARNING"):
        assert typed_states(story, SECTIONS[0])["check-section-facts"] == (
            "review",
            False,
        )

    warnings = [r.getMessage() for r in caplog.records if str(path) in r.getMessage()]
    assert warnings and problem in warnings[0]
    assert "['fact', 'wording']" in warnings[0]


def test_write_review_writes_after_and_refuses_an_undeclared_type(project):
    story = typed_story(project)
    reviewer = story["review-texts"]
    key = story.key(SECTIONS[0])
    fingerprints = reviewer.get_fingerprints()

    with pytest.raises(ReviewCycleError, match="declares in content_types"):
        reviewer.write_review({}, fingerprints, {key: ["style"]})
    with pytest.raises(ReviewCycleError, match="does not review"):
        reviewer.write_review({}, fingerprints, {story.key(CHAPTERS[0]): ["fact"]})
    after = write_section(story, SECTIONS[0], "reworded")
    folder = reviewer.write_review({}, fingerprints, {key: ["wording"]})

    assert yaml.safe_load((folder / f"{key}.yaml").read_text()) == {
        "failures": [],
        "actioned": False,
        "fingerprint": fingerprints[key],
        "changes": ["wording"],
        "after": after,
    }
    other = story.key(SECTIONS[1])
    assert set(yaml.safe_load((folder / f"{other}.yaml").read_text())) == {
        "failures",
        "actioned",
        "fingerprint",
    }


def test_failures_with_a_change_ask_the_producer_and_its_fix_asks_all(project):
    story = typed_story(project)

    change_by(
        story, "check-section-facts", SECTIONS[0], "a new date", ["fact"], [FAILURE]
    )

    # The failures stand for the work after the change of the reviewer.
    assert story[SECTIONS[0]].get_review_failures() == {
        story.key("check-section-facts"): [FAILURE]
    }
    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("fix", False)
    assert story.statuses("check", SECTIONS[0]) == {SECTIONS[0]: "ACTION_REQUIRED"}

    write_section(story, SECTIONS[0], "fixed by the producer")

    assert typed_states(story, SECTIONS[0]) == dict.fromkeys(TYPED, ("review", False))


def test_a_carried_producer_uses_none_of_the_limit(project):
    story = typed_story(project)
    facts = story["check-section-facts"]
    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])
    write_section(story, SECTIONS[1], "edited by a person")
    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("passed", True)

    passing(story, "check-section-facts")

    counts = [facts._review_count(story[label]) for label in SECTIONS]
    # Section 1 repeats through the carry, and the passed file of the
    # changed section 2 does not count.
    assert counts == [0, 0]
    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("passed", False)


def test_reviewers_that_change_the_work_of_each_other_reach_the_limit(project):
    story = typed_story(project)
    facts = story["check-section-facts"]

    # Each change of one reviewer asks the other. A passed round counts
    # when the reviewer changed the work in it.
    for number in range(5):
        change_by(story, "review-texts", SECTIONS[0], f"texts {number}", ["fact"])
        change_by(
            story, "check-section-facts", SECTIONS[0], f"facts {number}", ["fact"]
        )

    counts = [facts._review_count(story[label]) for label in SECTIONS]
    assert counts == [5, 0]
    change_by(story, "review-texts", SECTIONS[0], "texts again", ["fact"])
    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("limit", False)


def test_a_round_whose_files_all_repeat_through_a_carry_counts(project):
    story = typed_story(project)
    facts = story["check-section-facts"]
    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])

    # The new round has no reason: section 1 repeats through the carry, and
    # section 2 did not change.
    passing(story, "check-section-facts")

    # The first round read new work and passed, so only the second counts.
    counts = [facts._review_count(story[label]) for label in SECTIONS]
    assert counts == [1, 1]


def test_the_removal_of_a_folder_asks_the_reviewers_that_carried_its_edges(project):
    story = typed_story(project)
    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])
    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("passed", True)

    shutil.rmtree(story["review-texts"].review_folder.path)

    assert typed_states(story, SECTIONS[0]) == dict.fromkeys(TYPED, ("review", False))


def test_review_files_serves_the_edges(project):
    story = typed_story(project)
    before = story[SECTIONS[0]].review_fingerprint()
    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])
    key = story.key(SECTIONS[0])
    local = story.client.review_files(key)

    process = ServedProcess(story.registry).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    try:
        remote = client.session(story.session.session_id).review_files(key)
    finally:
        client.close()
        process.stop()
    (served,) = call_tools(
        mcp_app(story.registry),
        [("review_files", {"session_id": story.session.session_id, "task_key": key})],
    )

    texts = story.key("review-texts")
    expected = ReviewEdge(
        author=texts,
        round=2,
        types=("wording",),
        before=before,
        after=story[SECTIONS[0]].review_fingerprint(),
        accepted=True,
    )
    assert local.producer[texts].edges == (expected,)
    assert local.producer[story.key("edit-sections")].edges == ()
    assert remote == local
    assert served["producer"][texts]["edges"] == [
        {**dataclasses.asdict(expected), "types": ["wording"]}
    ]


def test_an_unreadable_old_file_makes_no_edge_and_one_warning(
    project, caplog, monkeypatch
):
    story = typed_story(project)
    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])
    old = story["review-texts"].review_folder.round_path(1)
    (old / f"{story.key(SECTIONS[0])}.yaml").write_text("failures: [\n")
    # A new process reads the folders again.
    monkeypatch.setattr(review_files, "_INDEX", {})

    with caplog.at_level("WARNING"):
        for _ in range(2):
            assert typed_states(story, SECTIONS[0])["check-section-facts"] == (
                "passed",
                True,
            )

    warnings = [r.getMessage() for r in caplog.records if str(old) in r.getMessage()]
    assert len(warnings) == 1
    assert "is unreadable" in warnings[0]


def test_a_check_with_no_new_round_parses_no_file(project, monkeypatch):
    story = typed_story(project)
    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])
    write_section(story, SECTIONS[1], "edited by a person")
    first = story.statuses("check", *TYPED, AUDIT)
    parsed = []
    read = review_files.ReviewFile.read.__func__

    def recorded_read(cls, path, number):
        parsed.append(path)
        return read(cls, path, number)

    monkeypatch.setattr(
        review_files.ReviewFile,
        "read",
        classmethod(recorded_read),
    )

    assert story.statuses("check", *TYPED, AUDIT) == first
    assert parsed == []


def test_the_index_reads_a_round_again_when_its_files_change(project):
    story = typed_story(project)
    folder = story["review-texts"].review_folder
    before = story[SECTIONS[0]].review_fingerprint()
    after = write_section(story, SECTIONS[0], "reworded")
    # An agent makes the round folder before it writes the file in it.
    (folder.round_path(2)).mkdir()
    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("review", False)

    path = folder.round_path(2) / f"{story.key(SECTIONS[0])}.yaml"
    path.write_text(
        yaml.safe_dump(
            {"failures": [], "fingerprint": before, "changes": ["wording"]}
            | {"after": after}
        )
    )
    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("passed", True)

    # A person edits the passed last file in place: it read the new words.
    path.write_text(yaml.safe_dump({"failures": [], "fingerprint": after}))
    assert typed_states(story, SECTIONS[0])["review-texts"] == ("passed", False)

    # A removed folder leaves the index.
    shutil.rmtree(folder.path)
    assert typed_states(story, SECTIONS[0])["review-texts"] == ("review", False)
    assert os.path.abspath(folder.path) not in review_files._INDEX


@pytest.mark.parametrize(
    "declared, names",
    [
        ("fact", {"fact"}),
        (("fact", "wording"), {"fact", "wording"}),
        (["fact", "wording"], {"fact", "wording"}),
        ((), set()),
        ("", set()),
    ],
)
def test_content_types_take_the_forms_of_groups(declared, names):
    class Work(Producer, Task):
        content_types = declared

        def review_fingerprint(self):
            return "work"

    class Check(Reviewer, Task):
        content_types = declared

    assert Work.get_content_types() == frozenset(names)
    assert Check.get_content_types() == frozenset(names)


def test_a_reviewer_with_no_content_types_reviews_every_change():
    class Check(Reviewer, Task):
        pass

    assert Check.get_content_types() is None


# --- a reviewer and its own changes ------------------------------------------------


def declare_by(story, reviewer, chapter, text, failures=None):
    """Let the reviewer change the chapter during its review, and declare the
    change with no type in its round."""
    task = story[reviewer]
    fingerprints = task.get_fingerprints()
    story.write(chapter, text=text)
    key = story.key(chapter)
    return task.write_review(
        {key: failures} if failures else {}, fingerprints, {key: []}
    )


def reviewed_chapters(project):
    """Return a story whose chapters both reviewers passed."""
    story = Story(project)
    story.write(*CHAPTERS)
    passing(story, "check-facts")
    passing(story, "check-style")
    return story


def chapter_states(story, chapter=CHAPTERS[0]):
    return [story.state(r, chapter) for r in ("check-facts", "check-style")]


def test_a_declared_change_with_no_type_asks_every_reviewer_but_its_author(project):
    story = reviewed_chapters(project)
    key = story.key(CHAPTERS[0])
    before = story[CHAPTERS[0]].review_fingerprint()

    folder = declare_by(story, "check-style", CHAPTERS[0], "reworded")

    # write_review records the change of a producer that declares no type.
    assert yaml.safe_load((folder / f"{key}.yaml").read_text()) == {
        "failures": [],
        "actioned": False,
        "fingerprint": before,
        "after": story[CHAPTERS[0]].review_fingerprint(),
    }
    other = story.key(CHAPTERS[1])
    assert "after" not in yaml.safe_load((folder / f"{other}.yaml").read_text())
    assert story.statuses("check", "check-facts", "check-style") == {
        **dict.fromkeys(CHAPTERS, "COMPLETED"),
        "check-facts": "ACTION_REQUIRED",
        "check-style": "COMPLETED",
    }
    (edge,) = story[CHAPTERS[0]]._edges()
    assert (edge.author, edge.types, edge.accepted) == (
        story.key("check-style"),
        frozenset(),
        True,
    )
    served = story.client.review_files(key).producer[story.key("check-style")]
    assert [(e.types, e.accepted) for e in served.edges] == [((), True)]
    # A project that reads the folders by path reads the same rule.
    style, facts = (story[r].review_folder.path for r in ("check-style", "check-facts"))

    def accept(*change):
        return True

    edges = producer_edges([facts, style], key, accept, ())
    now = story[CHAPTERS[0]].review_fingerprint()
    assert review_passed(style, key, now, edges, None)
    assert not review_passed(style, key, now, edges, None, True)
    assert not review_passed(facts, key, now, edges, None)


def test_a_reviewer_that_reviews_its_own_changes_is_asked_for_them(
    project, monkeypatch
):
    story = reviewed_chapters(project)
    monkeypatch.setattr(type(story["check-style"]), "reviews_own_changes", True)

    declare_by(story, "check-style", CHAPTERS[0], "reworded")

    assert chapter_states(story) == ["review", "review"]
    assert story.statuses("check", "check-style")["check-style"] == "ACTION_REQUIRED"


def test_a_reviewer_that_reviews_its_own_changes_is_asked_for_a_typed_change(
    project, monkeypatch
):
    story = typed_story(project)
    monkeypatch.setattr(type(story["review-texts"]), "reviews_own_changes", True)

    change_by(story, "review-texts", SECTIONS[0], "reworded", ["wording"])

    assert typed_states(story, SECTIONS[0]) == {
        "review-texts": ("review", False),
        "check-section-facts": ("passed", True),
        "edit-sections": ("review", False),
    }


def test_a_reviewer_that_reviews_its_own_changes_reaches_the_limit(
    project, monkeypatch
):
    story = Story(project)
    story.write(*CHAPTERS)
    style = story["check-style"]
    monkeypatch.setattr(type(style), "reviews_own_changes", True)
    assert style.get_max_reviews() == 2

    # Each round passes the chapter and rewords it once more, which asks for
    # the next round.
    for number in range(2):
        declare_by(story, "check-style", CHAPTERS[0], f"reworded {number}")

    counts = [style._review_count(story[chapter]) for chapter in CHAPTERS]
    assert counts == [2, 0]
    assert story.state("check-style", CHAPTERS[0]) == "limit"


@pytest.mark.parametrize("own_changes", [False, True])
def test_failures_with_a_declared_change_ask_the_producer(
    project, monkeypatch, own_changes
):
    story = reviewed_chapters(project)
    monkeypatch.setattr(type(story["check-style"]), "reviews_own_changes", own_changes)

    declare_by(story, "check-style", CHAPTERS[0], "reworded", [FAILURE])

    # The failures stand for the work after the change of the reviewer.
    assert story[CHAPTERS[0]].get_review_failures() == {
        story.key("check-style"): [FAILURE]
    }
    assert story.state("check-style", CHAPTERS[0]) == "fix"
    assert story.statuses("check", CHAPTERS[0]) == {CHAPTERS[0]: "ACTION_REQUIRED"}

    story.write(CHAPTERS[0], text="fixed by the producer")

    assert chapter_states(story) == ["review", "review"]


@pytest.mark.parametrize("own_changes", [False, True])
def test_typed_failures_with_a_change_ask_the_producer_whatever_the_attribute(
    project, monkeypatch, own_changes
):
    story = typed_story(project)
    facts = story["check-section-facts"]
    monkeypatch.setattr(type(facts), "reviews_own_changes", own_changes)

    change_by(
        story, "check-section-facts", SECTIONS[0], "a new date", ["fact"], [FAILURE]
    )

    assert typed_states(story, SECTIONS[0])["check-section-facts"] == ("fix", False)
    assert story[SECTIONS[0]].get_review_failures() == {
        story.key("check-section-facts"): [FAILURE]
    }
    assert story.statuses("check", SECTIONS[0]) == {SECTIONS[0]: "ACTION_REQUIRED"}


def test_winslow_reads_the_getter_and_not_the_attribute(project, monkeypatch):
    story = reviewed_chapters(project)
    style = type(story["check-style"])

    def reviews_own_changes(self):
        return True

    monkeypatch.setattr(style, "get_reviews_own_changes", reviews_own_changes)
    assert style.reviews_own_changes is False

    declare_by(story, "check-style", CHAPTERS[0], "reworded")

    assert chapter_states(story) == ["review", "review"]


def test_an_undeclared_change_asks_a_reviewer_that_reviews_its_own_changes(
    project, monkeypatch
):
    story = reviewed_chapters(project)
    style = story["check-style"]
    monkeypatch.setattr(type(style), "reviews_own_changes", True)

    fingerprints = style.get_fingerprints()
    story.write(CHAPTERS[0], text="reworded")
    style.write_review({}, fingerprints)

    assert chapter_states(story) == ["review", "review"]


def test_the_declared_word_of_a_reviewer_is_trusted_for_a_change_of_the_producer(
    project,
):
    story = reviewed_chapters(project)
    style = story["check-style"]
    fingerprints = style.get_fingerprints()

    # The producer changes the chapter during the review, and the reviewer
    # declares the change as its own. Winslow cannot tell the two apart.
    story.write(CHAPTERS[0], text="rewritten by the producer")
    style.write_review({}, fingerprints, {story.key(CHAPTERS[0]): []})

    assert chapter_states(story) == ["review", "passed"]


def test_a_file_with_an_empty_changes_and_after_declares_a_change_with_no_type(
    project, caplog
):
    story = reviewed_chapters(project)
    chapter = story[CHAPTERS[0]]
    before = chapter.review_fingerprint()
    story.write(CHAPTERS[0], text="reworded")
    data = {"fingerprint": before, "changes": [], "after": chapter.review_fingerprint()}
    path = typed_round(story, "check-style", CHAPTERS[0], data)

    with caplog.at_level("WARNING"):
        assert chapter_states(story) == ["review", "passed"]

    assert [edge.types for edge in chapter._edges()] == [frozenset()]
    assert not [r for r in caplog.records if str(path) in r.getMessage()]


def test_a_type_in_a_file_of_a_producer_that_declares_none_gives_a_warning(
    project, caplog
):
    story = reviewed_chapters(project)
    chapter = story[CHAPTERS[0]]
    before = chapter.review_fingerprint()
    story.write(CHAPTERS[0], text="reworded")
    path = typed_round(
        story,
        "check-style",
        CHAPTERS[0],
        {
            "fingerprint": before,
            "changes": ["wording"],
            "after": chapter.review_fingerprint(),
        },
    )

    with caplog.at_level("WARNING"):
        assert chapter_states(story) == ["review", "review"]

    (warning,) = [r.getMessage() for r in caplog.records if str(path) in r.getMessage()]
    assert "does not declare" in warning
    assert "leave changes out or write an empty list" in warning
    assert "declared types" not in warning


@pytest.mark.parametrize("answer", ["no", "raise"])
def test_a_producer_with_no_types_refuses_a_change_with_no_type(
    project, monkeypatch, caplog, answer
):
    story = reviewed_chapters(project)
    given = []

    def accepts_change(self, types, before, after):
        given.append(types)
        if answer == "raise":
            raise ValueError(f"no rule for {set(types)}")
        return False

    monkeypatch.setattr(type(story[CHAPTERS[0]]), "accepts_change", accepts_change)

    with caplog.at_level("ERROR"):
        declare_by(story, "check-style", CHAPTERS[0], "reworded")
        assert chapter_states(story) == ["review", "review"]

    assert given == [frozenset()]
    raised = any("accepts_change raised" in r.getMessage() for r in caplog.records)
    assert raised is (answer == "raise")


def test_a_change_with_no_type_asks_a_reviewer_that_declares_content_types(project):
    story = typed_story(project)
    key = story.key(SECTIONS[0])
    texts = story["review-texts"]
    fingerprints = texts.get_fingerprints()
    write_section(story, SECTIONS[0], "restructured")

    texts.write_review({}, fingerprints, {key: []})

    assert typed_states(story, SECTIONS[0], (*TYPED, AUDIT)) == {
        "review-texts": ("passed", True),
        "check-section-facts": ("review", False),
        "edit-sections": ("review", False),
        AUDIT: ("review", False),
    }


def test_a_file_with_after_alone_declares_a_change_with_no_type(project, caplog):
    story = typed_story(project)
    before = story[SECTIONS[0]].review_fingerprint()
    after = write_section(story, SECTIONS[0], "restructured")
    path = typed_round(
        story, "review-texts", SECTIONS[0], {"fingerprint": before, "after": after}
    )

    with caplog.at_level("WARNING"):
        states = typed_states(story, SECTIONS[0])

    assert states == {
        "review-texts": ("passed", True),
        "check-section-facts": ("review", False),
        "edit-sections": ("review", False),
    }
    assert not [r for r in caplog.records if str(path) in r.getMessage()]
    # The producer is asked for a change with no type too.
    (edge,) = story[SECTIONS[0]]._edges()
    assert (edge.types, edge.accepted, asked(project)) == (frozenset(), True, 1)
    assert story["review-texts"]._review_count(story[SECTIONS[0]]) == 1


def test_a_refused_change_with_no_type_asks_its_author_too(project):
    story = typed_story(project)
    (project / "work" / "accepts.txt").write_text("no")
    key = story.key(SECTIONS[0])
    texts = story["review-texts"]
    fingerprints = texts.get_fingerprints()
    write_section(story, SECTIONS[0], "restructured")

    texts.write_review({}, fingerprints, {key: []})

    assert typed_states(story, SECTIONS[0]) == dict.fromkeys(TYPED, ("review", False))
    assert [edge.accepted for edge in story[SECTIONS[0]]._edges()] == [False]


def test_two_declared_changes_from_one_fingerprint_ask_both_authors(project):
    story = reviewed_chapters(project)
    chapter = story[CHAPTERS[0]]
    before = chapter.review_fingerprint()
    for reviewer in ("check-facts", "check-style"):
        story.write(CHAPTERS[0], text=f"reworded by {reviewer}")
        typed_round(
            story,
            reviewer,
            CHAPTERS[0],
            {"fingerprint": before, "after": chapter.review_fingerprint()},
        )

    # The work holds the change of check-style, which read no change of
    # check-facts.
    assert [edge.accepted for edge in chapter._edges()] == [False, False]
    assert chapter_states(story) == ["review", "review"]


def test_write_review_refuses_a_type_of_a_producer_that_declares_none(project):
    story = reviewed_chapters(project)
    reviewer = story["check-style"]

    with pytest.raises(ReviewCycleError, match="an empty list for a change with no"):
        reviewer.write_review(
            {}, reviewer.get_fingerprints(), {story.key(CHAPTERS[0]): ["wording"]}
        )
    assert reviewer.review_folder.last_round == 1


def test_only_the_reviewer_that_reviews_its_own_changes_is_woken_by_its_edge():
    own = Edge("a", 1, frozenset({"wording"}), "x", "y", True)
    untyped = Edge("b", 1, frozenset(), "y", "z", True)

    assert carried_from([own, untyped], "a", None, "x") == {"x", "y"}
    assert carried_from([own, untyped], "a", None, "x", True) == {"x"}
    assert carried_from([own, untyped], "b", frozenset({"fact"}), "x") == {
        "x",
        "y",
        "z",
    }
    # A change with no type asks a reviewer of types, and a reviewer of none.
    assert carried_from([untyped], "c", frozenset({"fact"}), "y") == {"y"}
    assert carried_from([untyped], "c", frozenset(), "y") == {"y"}
