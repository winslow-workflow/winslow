"""The review_states read: each producer of a session with each of its
reviewers, as the review files stand. A caller with no person at hand finds
there the pairs that wait for a decision. The read writes nothing, and a fault
of one pair stays with that pair."""

import dataclasses
from pathlib import Path

import pytest
import yaml

from winslow.client.websocket import RemoteAppClient
from winslow.conf import settings
from winslow.exceptions import RequestError
from winslow.model import ReviewPair
from winslow.review import Producer, ReviewState

from harness import TOKEN, workflow_repo
from review_project import write_project
from test_port_contract import McpBridge, McpServedProcess, McpSessionPort
from test_reviews import CHAPTERS, FAILURE, Story

FACTS, STYLE = "check-facts", "check-style"
OUTLINE = "write-outline"
REPLIED = {"page": "p3", "says": "Mara is dead in chapter 1", "reply": "she is a twin"}


@pytest.fixture
def story(tmp_path, monkeypatch):
    with workflow_repo(write_project(tmp_path / "project")) as directory:
        monkeypatch.chdir(directory)
        monkeypatch.setattr(settings, "REVIEWS_DIR", str(Path(directory) / "reviews"))
        story = Story(Path(directory))
        story.write(*CHAPTERS)
        yield story


def pairs(story, **filters):
    """Return {(producer label, reviewer label): ReviewPair} of one read."""
    labels = {task.identity_key: label for label, task in story.tasks.items()}
    return {
        (labels[pair.producer], labels[pair.reviewer]): pair
        for pair in story.client.review_states(**filters)
    }


def pair(story, producer, reviewer):
    return pairs(story, producer=story.key(producer), reviewer=story.key(reviewer))[
        (producer, reviewer)
    ]


def file_of(story, reviewer, number, producer):
    folder = story[reviewer].review_folder.round_path(number)
    return str((folder / f"{story.key(producer)}.yaml").resolve())


def at_the_limit(story, last):
    """Bring chapter 1 to the limit of check-style, which allows two reviews.
    last is the value of chapter 1 in the last round."""
    story.round(STYLE, 1, {CHAPTERS[0]: [], CHAPTERS[1]: []})
    story.round(STYLE, 2, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story.round(STYLE, 3, {CHAPTERS[0]: last, CHAPTERS[1]: []})


def break_file(story, reviewer, producer):
    """Write a first round of the reviewer in which the file of the producer
    is no YAML. The other producers of the reviewer pass."""
    reviewed = [str(task) for task in story[reviewer].reviewed_tasks]
    path = story.round(reviewer, 1, dict.fromkeys(reviewed, []))[producer]
    path.write_text("failures: [\n")


def raise_for_chapter_1(monkeypatch, story):
    chapter = type(story[CHAPTERS[0]])
    original = chapter.review_fingerprint

    def fingerprint(self):
        if self.chapter == "1":
            raise RuntimeError("the work is gone")
        return original(self)

    monkeypatch.setattr(chapter, "review_fingerprint", fingerprint)


def tree(folder):
    """Return {path: (content, modification time)} of each file below."""
    return {
        str(path): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(Path(folder).rglob("*"))
        if path.is_file()
    }


# --- the states ----------------------------------------------------------------


def test_each_state_is_served_with_its_pair(story):
    story.round(FACTS, 1, {CHAPTERS[0]: [REPLIED], CHAPTERS[1]: []})
    at_the_limit(story, [FAILURE])
    story.round("audit-outline", 1, {OUTLINE: ([FAILURE], True)})

    answer = pairs(story)

    assert answer[(CHAPTERS[0], FACTS)] == ReviewPair(
        producer=story.key(CHAPTERS[0]),
        reviewer=story.key(FACTS),
        state="fix",
        actioned=False,
        used=1,
        limit=5,
        path=file_of(story, FACTS, 1, CHAPTERS[0]),
        failures=(REPLIED,),
    )
    assert answer[(CHAPTERS[1], FACTS)] == ReviewPair(
        producer=story.key(CHAPTERS[1]),
        reviewer=story.key(FACTS),
        state="passed",
        actioned=False,
        used=0,
        limit=5,
        path=file_of(story, FACTS, 1, CHAPTERS[1]),
    )
    assert answer[(CHAPTERS[0], STYLE)] == ReviewPair(
        producer=story.key(CHAPTERS[0]),
        reviewer=story.key(STYLE),
        state="limit",
        actioned=False,
        used=2,
        limit=2,
        path=file_of(story, STYLE, 3, CHAPTERS[0]),
        failures=(FAILURE,),
    )
    assert answer[(OUTLINE, "audit-outline")] == ReviewPair(
        producer=story.key(OUTLINE),
        reviewer=story.key("audit-outline"),
        state="declined",
        actioned=True,
        used=1,
        limit=5,
        path=file_of(story, "audit-outline", 1, OUTLINE),
        failures=(FAILURE,),
    )
    assert answer[(OUTLINE, "check-outline")] == ReviewPair(
        producer=story.key(OUTLINE),
        reviewer=story.key("check-outline"),
        state="review",
        actioned=False,
        used=0,
        limit=5,
        path=None,
    )
    assert {each.state for each in answer.values()} == {s.value for s in ReviewState}


def test_the_state_is_the_state_of_the_tasks_own_reviews(story):
    story.round(FACTS, 1, {CHAPTERS[0]: ([FAILURE], True), CHAPTERS[1]: []})
    at_the_limit(story, [FAILURE])

    for (producer, reviewer), served in pairs(story).items():
        assert served.state == story.state(reviewer, producer)
    reviews = [r for chapter in CHAPTERS for r in story[chapter].review_states()]
    assert {
        (r.producer, r.reviewer): (r.state.value, tuple(r.failures)) for r in reviews
    } == {
        (p.producer, p.reviewer): (p.state, p.failures)
        for p in story.client.review_states()
        if p.producer in {story.key(chapter) for chapter in CHAPTERS}
    }


def test_actioned_shows_a_declined_pair_at_the_limit(story):
    at_the_limit(story, ([FAILURE], True))

    served = pair(story, CHAPTERS[0], STYLE)

    assert (served.state, served.actioned, served.failures) == (
        "limit",
        True,
        (FAILURE,),
    )
    declined = pairs(story, states=["declined"])
    assert (CHAPTERS[0], STYLE) not in declined
    assert not pair(story, CHAPTERS[1], STYLE).actioned


def test_actioned_on_changed_work_is_not_actioned(story):
    story.round(FACTS, 1, {CHAPTERS[0]: ([FAILURE], True), CHAPTERS[1]: []})
    assert pair(story, CHAPTERS[0], FACTS).actioned

    story.write(CHAPTERS[0], text="fixed")

    served = pair(story, CHAPTERS[0], FACTS)
    assert (served.state, served.actioned, served.failures) == ("review", False, ())
    # The path still names the file that the state came from.
    assert served.path == file_of(story, FACTS, 1, CHAPTERS[0])


def test_the_limit_without_failures_has_nothing_to_rule(story):
    story.round(STYLE, 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story.write(CHAPTERS[0], text="changed")
    story.round(STYLE, 2, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story.write(CHAPTERS[0], text="changed again")

    served = pair(story, CHAPTERS[0], STYLE)

    assert (served.state, served.used, served.limit) == ("limit", 2, 2)
    assert (served.failures, served.actioned) == ((), False)


# --- used and limit ------------------------------------------------------------


def test_used_counts_the_rounds_with_failures_and_not_the_passes(story):
    for number, failures in enumerate([[FAILURE], [], [FAILURE], [], [], [FAILURE]]):
        story.write(*CHAPTERS, text=f"version {number}")
        story.round(FACTS, number + 1, {CHAPTERS[0]: failures, CHAPTERS[1]: []})

    used = [pair(story, chapter, FACTS).used for chapter in CHAPTERS]

    assert used == [3, 0]
    assert pair(story, CHAPTERS[0], FACTS).state == "fix"


def test_limit_follows_the_getter_of_the_reviewer(story, monkeypatch):

    def seven(self):
        return 7

    monkeypatch.setattr(type(story[STYLE]), "get_max_reviews", seven)

    limits = {reviewer: each.limit for (_, reviewer), each in pairs(story).items()}

    assert (limits[STYLE], limits[FACTS]) == (7, 5)


def test_a_limit_that_raises_stays_with_the_pairs_of_its_reviewer(story, monkeypatch):
    def no_limit(self):
        raise RuntimeError("no limit today")

    story.round(FACTS, 1, {CHAPTERS[0]: ([FAILURE], True), CHAPTERS[1]: []})
    # A passed pair asks no gate for the limit, so only the read meets the fault.
    story.round(STYLE, 1, {CHAPTERS[0]: [], CHAPTERS[1]: []})
    monkeypatch.setattr(type(story[STYLE]), "get_max_reviews", no_limit)

    answer = pairs(story)

    of_style = [each for (_, reviewer), each in answer.items() if reviewer == STYLE]
    others = [each for (_, reviewer), each in answer.items() if reviewer != STYLE]
    assert of_style and others
    assert {each.limit for each in of_style} == {None}
    assert all("RuntimeError: no limit today" in each.error for each in of_style)
    assert all(each.error is None and each.limit is not None for each in others)
    assert {each.state for each in of_style} == {"passed"}
    assert answer[(CHAPTERS[0], FACTS)].state == "declined"


def test_a_limit_that_raises_on_an_unpassed_pair_gives_its_reason_one_time(
    story, monkeypatch
):
    def no_limit(self):
        raise RuntimeError("no limit today")

    # The state of an unpassed pair asks for the limit, so the pair is unread.
    story.round(STYLE, 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    story.round(FACTS, 1, {CHAPTERS[0]: [], CHAPTERS[1]: []})
    monkeypatch.setattr(type(story[STYLE]), "get_max_reviews", no_limit)

    answer = pairs(story)

    unread = answer[(CHAPTERS[0], STYLE)]
    assert (unread.state, unread.limit) == (None, None)
    assert unread.error == "RuntimeError: no limit today"
    assert answer[(CHAPTERS[0], FACTS)].state == "passed"
    assert answer[(CHAPTERS[0], FACTS)].error is None


def test_a_limit_of_zero_puts_each_pair_at_the_limit_with_no_round(story, monkeypatch):
    monkeypatch.setattr(type(story[STYLE]), "max_reviews", 0)

    served = pairs(story, reviewer=story.key(STYLE))

    assert [
        (p.state, p.used, p.limit, p.path, p.failures, p.actioned)
        for p in served.values()
    ] == [("limit", 0, 0, None, (), False)] * 2


# --- the failures and the path -------------------------------------------------


def test_the_failures_are_those_of_the_file_with_the_reply(story):
    story.round(FACTS, 1, {CHAPTERS[0]: [REPLIED, FAILURE], CHAPTERS[1]: []})

    served = pair(story, CHAPTERS[0], FACTS)

    assert served.failures == (REPLIED, FAILURE)
    assert isinstance(served.failures, tuple)
    assert Path(served.path).is_absolute()
    assert yaml.safe_load(Path(served.path).read_text())["failures"] == [
        REPLIED,
        FAILURE,
    ]
    assert pair(story, CHAPTERS[1], FACTS).failures == ()
    assert pair(story, CHAPTERS[0], STYLE).failures == ()


# --- one pair, one error -------------------------------------------------------


def test_a_fingerprint_that_raises_stays_with_its_producer(story, monkeypatch):
    story.round(FACTS, 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})
    raise_for_chapter_1(monkeypatch, story)

    answer = pairs(story)

    for reviewer in (FACTS, STYLE):
        assert answer[(CHAPTERS[0], reviewer)] == ReviewPair(
            producer=story.key(CHAPTERS[0]),
            reviewer=story.key(reviewer),
            state=None,
            actioned=False,
            used=None,
            limit=story[reviewer].get_max_reviews(),
            path=None,
            failures=(),
            error="RuntimeError: the work is gone",
        )
    assert answer[(CHAPTERS[1], FACTS)].state == "passed"
    assert answer[(CHAPTERS[1], STYLE)].state == "review"
    assert [p.error for key, p in answer.items() if key[0] != CHAPTERS[0]] == [None] * (
        len(answer) - 2
    )


def test_a_fingerprint_that_is_not_text_gives_the_reason(story, monkeypatch):

    def numeric_fingerprint(self):
        return 3

    monkeypatch.setattr(type(story[OUTLINE]), "review_fingerprint", numeric_fingerprint)

    served = pair(story, OUTLINE, "check-outline")

    assert served.state is None
    assert served.error.startswith("ReviewCycleError: ")
    assert "returned 3, which is not text" in served.error


def test_a_broken_file_stays_with_its_pair_and_keeps_a_passed_state(story):
    break_file(story, FACTS, CHAPTERS[0])

    answer = pairs(story)

    broken = answer[(CHAPTERS[0], FACTS)]
    assert (broken.state, broken.used, broken.failures, broken.path) == (
        None,
        None,
        (),
        None,
    )
    assert broken.error.startswith("ReviewCycleError: The review file ")
    assert "is unreadable" in broken.error
    # The count reads each file of the reviewer, the broken one too. A gate
    # does not count for a pair that passed, so the state stands.
    beside = answer[(CHAPTERS[1], FACTS)]
    assert (beside.state, beside.used) == ("passed", None)
    assert "is unreadable" in beside.error
    assert beside.path == file_of(story, FACTS, 1, CHAPTERS[1])
    assert [answer[(chapter, STYLE)].error for chapter in CHAPTERS] == [None, None]
    assert story.statuses("check", FACTS)[CHAPTERS[1]] == "COMPLETED"


def test_a_pair_with_no_state_passes_a_filter_of_states(story, monkeypatch):
    story.round(FACTS, 1, {CHAPTERS[0]: [], CHAPTERS[1]: ([FAILURE], True)})
    raise_for_chapter_1(monkeypatch, story)

    answer = pairs(story, states=["declined"])

    assert {key: each.state for key, each in answer.items()} == {
        (CHAPTERS[0], FACTS): None,
        (CHAPTERS[0], STYLE): None,
        (CHAPTERS[1], FACTS): "declined",
    }


# --- the filters ---------------------------------------------------------------


def test_the_filters_narrow_the_pairs_alone_and_together(story):
    story.round(FACTS, 1, {CHAPTERS[0]: ([FAILURE], True), CHAPTERS[1]: []})
    at_the_limit(story, [FAILURE])
    everything = pairs(story)

    assert set(pairs(story, producer=story.key(CHAPTERS[0]))) == {
        (CHAPTERS[0], FACTS),
        (CHAPTERS[0], STYLE),
    }
    assert set(pairs(story, reviewer=story.key(STYLE))) == {
        (CHAPTERS[0], STYLE),
        (CHAPTERS[1], STYLE),
    }
    assert set(pairs(story, states=["declined", "limit"])) == {
        (CHAPTERS[0], FACTS),
        (CHAPTERS[0], STYLE),
    }
    assert set(pairs(story, states=("declined",))) == {(CHAPTERS[0], FACTS)}
    assert pairs(story, producer=story.key(CHAPTERS[1]), reviewer=story.key(STYLE)) == {
        (CHAPTERS[1], STYLE): everything[(CHAPTERS[1], STYLE)]
    }
    assert (
        pairs(
            story,
            states=["limit"],
            producer=story.key(CHAPTERS[1]),
            reviewer=story.key(STYLE),
        )
        == {}
    )
    assert pairs(story, states=[s.value for s in ReviewState]) == everything


def test_a_filter_by_producer_asks_no_other_fingerprint(story, monkeypatch):
    raise_for_chapter_1(monkeypatch, story)

    answer = pairs(story, producer=story.key(CHAPTERS[1]))

    assert [each.error for each in answer.values()] == [None, None]


def test_a_filter_by_reviewer_asks_no_fingerprint_of_work_it_does_not_review(
    story, monkeypatch
):
    asked = []
    producers = {type(t) for t in story.tasks.values() if isinstance(t, Producer)}
    for producer in producers:

        def recorded_fingerprint(self, original=producer.review_fingerprint):
            asked.append(str(self))
            return original(self)

        monkeypatch.setattr(
            producer,
            "review_fingerprint",
            recorded_fingerprint,
        )

    answer = pairs(story, reviewer=story.key(FACTS))

    reviewed = {str(task) for task in story[FACTS].reviewed_tasks}
    assert answer and set(asked) == reviewed
    assert len(asked) == len(reviewed)


def test_the_paths_are_absolute(story):
    story.round(FACTS, 1, {CHAPTERS[0]: [FAILURE], CHAPTERS[1]: []})

    served = pair(story, CHAPTERS[0], FACTS)

    assert Path(served.path).is_absolute()
    assert served.path == file_of(story, FACTS, 1, CHAPTERS[0])


def test_the_pairs_are_in_pipeline_order(story):
    answer = story.client.review_states()

    tasks = {task.identity_key: task for task in story.workflow.tasks}
    order = [(tasks[p.producer]._index, tasks[p.reviewer]._index) for p in answer]
    assert order == sorted(order)
    assert [(p.producer, p.reviewer) for p in answer] == [
        (task.identity_key, reviewer.identity_key)
        for task in story.workflow.tasks
        if isinstance(task, Producer)
        for reviewer in task.reviewers
    ]
    # The name of audit-outline sorts first, and the pipeline places it last.
    outline = [p.reviewer for p in answer if p.producer == story.key(OUTLINE)]
    assert outline == [story.key("check-outline"), story.key("audit-outline")]
    assert len(answer) == 15


def test_a_skipped_producer_and_a_skipped_reviewer_give_no_pair(story):
    answer = story.client.review_states()

    skipped = {
        story.key(label)
        for label in ("retired-draft", "review-retired", "shadow-check", "legacy-check")
    }
    assert not skipped & {key for p in answer for key in (p.producer, p.reviewer)}
    assert story.client.review_states(producer=story.key("retired-draft")) == ()
    assert story.client.review_states(reviewer=story.key("shadow-check")) == ()


# --- the refusals --------------------------------------------------------------


@pytest.mark.parametrize(
    "states, named",
    [
        (["done"], r"got \['done'\]"),
        (["declined", "Limit"], r"got \['declined', 'Limit'\]"),
        ([], r"got \[\]"),
        ("declined", "got 'declined'"),
        ([3], r"got \[3\]"),
        ({"declined": True}, "got {'declined': True}"),
    ],
)
def test_states_that_name_no_state_are_refused_with_the_five_values(
    story, states, named
):
    values = r"\['passed', 'review', 'fix', 'declined', 'limit'\]"

    with pytest.raises(RequestError, match=f"one or more of {values}, {named}"):
        story.client.review_states(states=states)
    with pytest.raises(RequestError, match="or omit states for every state"):
        story.client.review_states(states=states)


def test_a_key_of_the_wrong_kind_is_refused(story):
    with pytest.raises(
        RequestError,
        match=r"takes the key of a Producer as producer, and .* is check-facts, "
        r"which is no Producer",
    ):
        story.client.review_states(producer=story.key(FACTS))
    with pytest.raises(
        RequestError,
        match=r"takes the key of a Reviewer as reviewer, and .* is "
        r"write-chapter \(1\), which is no Reviewer",
    ):
        story.client.review_states(reviewer=story.key(CHAPTERS[0]))
    with pytest.raises(RequestError, match="is publish, which is no Producer"):
        story.client.review_states(producer=story.key("publish"))


def test_an_unknown_key_and_an_ended_session_are_refused(story):
    with pytest.raises(RequestError, match="does not resolve to a live task"):
        story.client.review_states(producer="no-such-task")
    with pytest.raises(RequestError, match="does not resolve to a live task"):
        story.client.review_states(reviewer="no-such-task")

    story.session.end()

    assert story.session.has_ended
    with pytest.raises(RequestError, match="has ended"):
        story.client.review_states()


# --- the read writes nothing ---------------------------------------------------


def test_the_read_writes_no_status_and_no_file(story, monkeypatch):
    reviews = Path(settings.REVIEWS_DIR)
    story.client.review_states()
    assert not reviews.exists()

    story.round(FACTS, 1, {CHAPTERS[0]: ([FAILURE], True), CHAPTERS[1]: []})
    at_the_limit(story, [FAILURE])
    break_file(story, "check-outline", OUTLINE)
    story.submit("check", FACTS, STYLE)
    statuses, files = dict(story.workflow.store.current), tree(reviews)
    work = tree(story.root / "work")

    story.client.review_states()
    story.client.review_states(states=["declined", "limit"])
    story.client.review_states(producer=story.key(CHAPTERS[0]))
    raise_for_chapter_1(monkeypatch, story)
    story.client.review_states(reviewer=story.key(STYLE))

    assert dict(story.workflow.store.current) == statuses
    assert tree(reviews) == files
    assert tree(story.root / "work") == work
    # The state is of the files now, and the status is of the last check.
    assert statuses[story.key(CHAPTERS[0])].name == "BLOCKED"


def test_a_status_follows_the_state_at_the_next_check(story):
    story.round(FACTS, 1, {CHAPTERS[0]: [], CHAPTERS[1]: []})
    story.round(STYLE, 1, {CHAPTERS[0]: [], CHAPTERS[1]: []})
    assert story.statuses("check", FACTS)[CHAPTERS[0]] == "COMPLETED"

    story.round(FACTS, 2, {CHAPTERS[0]: ([FAILURE], True), CHAPTERS[1]: []})

    assert pair(story, CHAPTERS[0], FACTS).state == "declined"
    assert story.workflow.store.current[story.key(CHAPTERS[0])].name == "COMPLETED"
    assert story.statuses("check", FACTS)[CHAPTERS[0]] == "BLOCKED"


# --- the transports ------------------------------------------------------------


@pytest.fixture
def lanes(story):
    """The session over the in-process client, the websocket and MCP."""
    process = McpServedProcess(story.registry).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    bridge = McpBridge(f"http://127.0.0.1:{process.port}/mcp", TOKEN).start()
    session_id = story.session.session_id
    try:
        yield {
            "local": story.client,
            "ws": client.session(session_id),
            "mcp": McpSessionPort(bridge, session_id),
        }
    finally:
        bridge.close()
        client.close()
        process.stop()


def test_the_websocket_and_mcp_serve_the_answer_of_the_local_client(
    story, lanes, monkeypatch
):
    story.round(FACTS, 1, {CHAPTERS[0]: ([REPLIED], True), CHAPTERS[1]: []})
    at_the_limit(story, [FAILURE])
    break_file(story, "check-outline", OUTLINE)
    filters = [
        {},
        {"states": ["declined", "limit"]},
        {"producer": story.key(CHAPTERS[0])},
        {"reviewer": story.key(STYLE), "states": ["passed"]},
        {"producer": story.key(CHAPTERS[1]), "reviewer": story.key(FACTS)},
    ]

    for each in filters:
        local = lanes["local"].review_states(**each)
        assert lanes["ws"].review_states(**each) == local, each
        assert lanes["mcp"].review_states(**each) == local, each

    local = lanes["local"].review_states()
    assert len(local) == 15
    declined = lanes["mcp"].review_states(states=["declined"])
    assert [(p.producer, p.reviewer, p.failures) for p in declined if p.state] == [
        (story.key(CHAPTERS[0]), story.key(FACTS), (REPLIED,))
    ]
    (unread,) = [p for p in declined if p.state is None]
    assert unread == dataclasses.replace(
        unread, producer=story.key(OUTLINE), reviewer=story.key("check-outline")
    )
    assert "is unreadable" in unread.error


@pytest.mark.parametrize("transport", ["local", "ws", "mcp"])
def test_each_transport_refuses_with_the_reason(story, lanes, transport):
    lane = lanes[transport]

    with pytest.raises(RequestError, match="one or more of .*'limit'.*got .'done'"):
        lane.review_states(states=["done"])
    with pytest.raises(RequestError, match=r"got \[\]"):
        lane.review_states(states=[])
    with pytest.raises(RequestError, match="which is no Producer"):
        lane.review_states(producer=story.key(FACTS))
    with pytest.raises(RequestError, match="does not resolve to a live task"):
        lane.review_states(reviewer="no-such-task")
