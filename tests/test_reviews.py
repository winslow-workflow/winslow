"""Reviews: reviewer tasks review the work of producer tasks. The relation comes
from the dependencies, the paths from identity keys, a fix reopens every
reviewer of the producer, and each status is the answer of the task's own gate
and check. The reads serve the files over the local client, the websocket and
MCP."""

import os
import stat
from pathlib import Path

import pytest
import yaml

from winslow.client.local import LocalSessionClient
from winslow.client.websocket import RemoteAppClient
from winslow.conf import settings
from winslow.constants import Mode
from winslow.exceptions import MisconfigurationError, ReviewCycleError
from winslow.review import ReviewFolder
from winslow.session import Session, SessionRegistry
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

    def round(self, reviewer, number, files, seen=0):
        """Write a round of the reviewer by hand. files maps a producer label to
        its failures, or to (failures, actioned). Return {label: path}."""
        folder = self[reviewer].review_folder.round_path(number)
        folder.mkdir(parents=True, exist_ok=True)
        paths = {}
        for label, value in files.items():
            failures, actioned = value if isinstance(value, tuple) else (value, False)
            paths[label] = folder / f"{self.key(label)}.yaml"
            data = {"failures": failures, "actioned": actioned, "seen": seen}
            paths[label].write_text(yaml.safe_dump(data))
        return paths

    def write(self, *chapters):
        for label in chapters:
            path = self.root / "work" / f"chapter-{label[-2]}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("done")


def passing(story, reviewer):
    """Let the reviewer pass every producer in a new round."""
    task = story[reviewer]
    return task.write_review({}, task.actioned_counts())


# --- the relation and the paths ----------------------------------------------------


def test_a_reviewer_reviews_its_producer_dependencies(project):
    story = Story(project)

    assert story["check-facts"].get_reviewed_keys() == tuple(
        story.key(c) for c in CHAPTERS
    )
    assert story["check-outline"].get_reviewed_keys() == (story.key("write-outline"),)
    # check-facts depends on the outline but declines it in reviews(task); the
    # plain fetch-sources and the skipped shadow-check take no part.
    assert story["write-chapter (1)"].get_reviewer_keys() == (
        story.key("check-facts"),
        story.key("check-style"),
    )
    assert story["shadow-check"].reviewed_tasks == ()


def test_a_group_dependency_and_a_reviewer_dependency_keep_pipeline_order(project):
    story = Story(project)

    # audit-outline names the outline through its group and depends on
    # check-outline, a reviewer that it does not review.
    assert story["audit-outline"].get_reviewed_keys() == (story.key("write-outline"),)
    assert story["write-outline"].get_reviewer_keys() == (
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


def test_no_round_asks_each_reviewer_and_leaves_the_producers_their_own_check(project):
    story = Story(project)
    story.write("write-chapter (1)")

    statuses = story.statuses("check", "check-facts", "check-style")

    assert statuses == {
        "check-facts": "ACTION_REQUIRED",
        "check-style": "ACTION_REQUIRED",
        "write-chapter (1)": "COMPLETED",
        "write-chapter (2)": "FAILED",
    }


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
    facts, style = outcomes["check-facts"], outcomes["check-style"]
    assert (facts.status, facts.signal_message) == ("BLOCKED", "1 tasks to fix")
    assert facts.signal_context == {"pending": {story.key(CHAPTERS[0]): 1}}
    # The style reviewer waits: the chapter is about to change.
    assert (style.status, style.signal_message) == (
        "BLOCKED",
        "waiting for another reviewer",
    )
    assert style.signal_context == {"tasks": [story.key(CHAPTERS[0])]}
    # A gate without the waiting row still does not review a changing chapter.
    assert not story["check-style"].review_is_wanted()


def test_a_fix_reopens_every_reviewer_of_the_producer(project):
    story = Story(project)
    story.write(*CHAPTERS)
    passing(story, "check-style")
    story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})

    story[CHAPTERS[0]].mark_actioned()

    assert story.statuses("check", "check-facts", "check-style") == {
        **dict.fromkeys(CHAPTERS, "COMPLETED"),
        "check-facts": "ACTION_REQUIRED",
        "check-style": "ACTION_REQUIRED",
    }


def test_a_new_round_of_the_acting_reviewer_does_not_cancel_the_reopen(project):
    story = Story(project)
    story.write(*CHAPTERS)
    passing(story, "check-style")
    story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story[CHAPTERS[0]].mark_actioned()

    passing(story, "check-facts")

    # The count spans every round, so the fix still asks the style reviewer.
    assert story["check-style"].actioned_counts()[story.key(CHAPTERS[0])] == 1
    assert story.statuses("check", "check-facts", "check-style") == {
        **dict.fromkeys(CHAPTERS, "COMPLETED"),
        "check-facts": "COMPLETED",
        "check-style": "ACTION_REQUIRED",
    }
    passing(story, "check-style")
    assert story.statuses("check", "check-style")["check-style"] == "COMPLETED"


def test_a_count_that_differs_from_seen_asks_for_a_round(project):
    story = Story(project)
    # seen is higher than the count: a reviewer that held an actioned file
    # dropped out. The review is out of date as well.
    story.round("check-style", 1, {CHAPTERS[0]: [], CHAPTERS[1]: []}, seen=3)

    assert story["check-style"].review_is_wanted()


def test_a_producer_with_no_file_in_the_last_round_asks_for_a_round(project):
    story = Story(project)
    story.write(*CHAPTERS)
    story.round("check-facts", 1, {CHAPTERS[0]: []})

    assert story.statuses("check", "check-facts")["check-facts"] == "ACTION_REQUIRED"


def test_an_action_during_a_review_asks_for_the_next_round(project):
    story = Story(project)
    reviewer = story["check-facts"]
    story.round("check-style", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})

    seen = reviewer.actioned_counts()
    story[CHAPTERS[0]].mark_actioned()
    reviewer.write_review({}, seen)

    # The round saw the count before the action, so the fix is not reviewed yet.
    assert reviewer.review_is_wanted()


def test_a_reopen_can_pass_the_own_limit_of_a_reviewer(project):
    story = Story(project)
    style = story["check-style"]
    passing(story, "check-style")
    passing(story, "check-style")
    story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story[CHAPTERS[0]].mark_actioned()

    # check-style allows two rounds with failures; it had none, so it reviews.
    assert style.review_is_wanted()
    assert passing(story, "check-style").name == "review-3"


def test_a_file_without_failures_does_not_count_as_actioned(project):
    story = Story(project)
    story.round("check-facts", 1, {CHAPTERS[0]: ([], True), CHAPTERS[1]: []})

    assert story["check-style"].actioned_counts() == dict.fromkeys(
        (story.key(c) for c in CHAPTERS), 0
    )


def test_the_limit_counts_the_rounds_with_failures_for_one_producer(project):
    story = Story(project)
    story.write(*CHAPTERS)
    # check-style allows two rounds with failures. Its first round passes, so
    # only rounds 2 and 3 count, and chapter 2 never failed.
    story.round("check-style", 1, {CHAPTERS[0]: [], CHAPTERS[1]: []})
    story.round("check-style", 2, {CHAPTERS[0]: ([FAILURE], True), CHAPTERS[1]: []})
    story.round("check-style", 3, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})

    outcomes = story.submit("check", "check-style")

    assert outcomes[CHAPTERS[0]].status == "BLOCKED"
    assert outcomes[CHAPTERS[0]].signal_message == "a reviewer reached its limit"
    assert outcomes[CHAPTERS[1]].status == "COMPLETED"
    assert outcomes["check-style"].signal_message == "the limit is reached"
    style = story["check-style"]
    assert (style.at_limit(story[CHAPTERS[0]]), style.at_limit(story[CHAPTERS[1]])) == (
        True,
        False,
    )


def test_mark_actioned_skips_a_file_at_the_limit_and_refuses_when_none_is_left(project):
    story = Story(project)
    style = story.round(
        "check-style", 1, {CHAPTERS[0]: ([FAILURE], True), CHAPTERS[1]: []}
    )
    style = story.round("check-style", 2, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    facts = story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    producer = story[CHAPTERS[0]]

    assert producer.mark_actioned() == [facts[CHAPTERS[0]]]
    assert yaml.safe_load(style[CHAPTERS[0]].read_text())["actioned"] is False
    with pytest.raises(ReviewCycleError, match="reached the limit of their reviewer"):
        producer.mark_actioned()


def test_mark_actioned_names_one_reviewer(project):
    story = Story(project)
    style = story.round("check-style", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    facts = story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    producer = story[CHAPTERS[0]]

    assert producer.mark_actioned(story.key("check-style")) == [style[CHAPTERS[0]]]
    assert yaml.safe_load(facts[CHAPTERS[0]].read_text())["actioned"] is False
    with pytest.raises(ReviewCycleError, match="'nope' is not a reviewer of this task"):
        producer.mark_actioned("nope")
    with pytest.raises(ReviewCycleError, match="found no pending file"):
        story[CHAPTERS[1]].mark_actioned()


def test_a_reviewer_with_no_producer_completes_on_an_empty_round(project):
    story = Story(project)
    reviewer = story["review-retired"]

    assert story.statuses("check", "review-retired") == {
        "review-retired": "ACTION_REQUIRED"
    }
    assert list(passing(story, "review-retired").iterdir()) == []
    assert story.statuses("check", "review-retired") == {"review-retired": "COMPLETED"}
    assert reviewer.get_reviewed_keys() == ()


# --- the files ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, problem",
    [
        ("", "is empty"),
        ("failures: []\nactioned: false\n", "has no seen - write the actioned count"),
        ("failures: []\nseen: -1\n", "has seen: -1"),
        ("failures: [one]\nseen: 0\n", "has a failure that is not a mapping"),
        (
            "failures: []\nseen: 0\nnote: !!binary aGk=\n",
            "holds a value that is not JSON data",
        ),
        ("failures: [\n", "is unreadable"),
    ],
)
def test_a_malformed_file_errors_its_producer_and_its_reviewer(project, text, problem):
    story = Story(project)
    story.write(*CHAPTERS)
    path = story.round("check-facts", 1, {CHAPTERS[0]: [], CHAPTERS[1]: []})[
        CHAPTERS[0]
    ]
    path.write_text(text)

    statuses = story.statuses("check", "check-facts")

    assert (statuses[CHAPTERS[0]], statuses["check-facts"]) == ("ERROR", "ERROR")
    assert statuses[CHAPTERS[1]] == "COMPLETED"
    with pytest.raises(ReviewCycleError, match=problem):
        story[CHAPTERS[0]].review_failures()


def test_only_round_folders_count_and_a_stray_file_is_reported(project, caplog):
    story = Story(project)
    passing(story, "check-facts")
    folder = story["check-facts"].review_folder.path
    (folder / ".review-2.abc.tmp").mkdir()
    (folder / "review-09").mkdir()
    (folder / "review-5.yaml").write_text("failures: []")
    stray = folder / "review-1" / "write-chapter-renamed.yaml"
    stray.write_text(
        yaml.safe_dump({"failures": [FAILURE], "actioned": False, "seen": 0})
    )

    with caplog.at_level("WARNING"):
        assert story["check-facts"].get_current_review_count() == 1
        story["check-facts"].review_is_wanted()

    assert any(
        "write-chapter-renamed.yaml has failures" in r.getMessage()
        for r in caplog.records
    )


def test_write_review_checks_its_arguments_and_refuses_a_second_writer(
    project, monkeypatch
):
    story = Story(project)
    reviewer = story["check-facts"]
    seen = reviewer.actioned_counts()

    with pytest.raises(ReviewCycleError, match="does not review"):
        reviewer.write_review({story.key("write-outline"): []}, seen)
    with pytest.raises(ReviewCycleError, match="takes seen as a whole number"):
        reviewer.write_review({}, {})
    with pytest.raises(ReviewCycleError, match="takes seen as a whole number"):
        reviewer.write_review({}, {**seen, story.key(CHAPTERS[0]): "x"})
    with pytest.raises(ReviewCycleError, match="takes a list of mappings"):
        reviewer.write_review({story.key(CHAPTERS[0]): ["a reason"]}, seen)

    first = reviewer.write_review({story.key(CHAPTERS[0]): [FAILURE]}, seen)
    # A second writer that still sees no round.
    monkeypatch.setattr(ReviewFolder, "last_round", property(lambda self: 0))
    with pytest.raises(ReviewCycleError, match="another writer wrote it first"):
        reviewer.write_review({}, seen)
    assert sorted(p.name for p in first.parent.iterdir()) == ["review-1"]


def test_a_rewrite_keeps_the_mode_and_the_other_keys(project):
    story = Story(project)
    path = story.round("check-facts", 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})[
        CHAPTERS[0]
    ]
    path.write_text(path.read_text() + "by: eve\n")
    path.chmod(0o640)

    story[CHAPTERS[0]].mark_actioned()

    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert yaml.safe_load(path.read_text()) == {
        "failures": [FAILURE],
        "actioned": True,
        "seen": 0,
        "by": "eve",
    }
    umask = os.umask(0)
    os.umask(umask)
    fresh = passing(story, "check-style") / f"{story.key(CHAPTERS[0])}.yaml"
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o666 & ~umask


# --- the startup checks ------------------------------------------------------------


@pytest.mark.parametrize(
    "workflow, named",
    [
        ("both-mixins", "SelfReviewing is both a Producer and a Reviewer"),
        ("ttl-set", "Trusted is a review task and sets check_ttl = 60"),
        ("premier-producer", "Setup is a premier Producer"),
        ("forgotten-mixin", "CheckDraft is a Reviewer, and none of its dependencies"),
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
    files = reviewer.files_of(producer)
    assert [(f.failures != [], f.actioned, f.seen) for f in files] == [
        (True, True, 0),
        (False, False, 1),
    ]


def test_a_producer_that_passed_is_checked_again_in_a_run_batch(project):
    story = Story(project)
    assert story.statuses("run", "draft-report") == {"draft-report": "COMPLETED"}
    story.round("review-report", 1, {"draft-report": [FAILURE]})

    assert story.statuses("run", "draft-report") == {"draft-report": "COMPLETED"}
    assert story["review-report"].last_file_of(story["draft-report"]).actioned is True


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


def test_review_files_serves_the_paths_and_the_counts(project):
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
    assert reviewer.reviewer.actioned_counts == {
        story.key(CHAPTERS[0]): 1,
        story.key(CHAPTERS[1]): 0,
    }
    assert producer.reviewer is None
    with_style, with_facts = (
        producer.producer[story.key(r)] for r in ("check-style", "check-facts")
    )
    assert (with_style.round, with_style.pending, with_style.at_limit) == (
        2,
        True,
        True,
    )
    assert with_style.path == str(
        (style.review_folder.round_path(2) / f"{story.key(CHAPTERS[0])}.yaml").resolve()
    )
    assert (with_facts.round, with_facts.path, with_facts.pending) == (
        None,
        None,
        False,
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
    assert served["producer"][story.key("check-facts")]["pending"] is True


def test_dependency_statuses_serves_the_producers_of_a_reviewer(project):
    story = Story(project)
    story.write(*CHAPTERS)
    story.submit("check", "check-facts")

    statuses = story.client.dependency_statuses(story.key("check-facts"))

    assert {(s.label, s.status) for s in statuses} >= {
        (c, "COMPLETED") for c in CHAPTERS
    }
