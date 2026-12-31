"""The live state of the sessions of one server: a snapshot, then the pushed
events. ServerMonitor follows a server over the wire with it, and
StatusPublisher follows the sessions of its own process."""

import re
import threading
import time
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from functools import cached_property

from winslow.events import (
    BatchCompletedEvent,
    BatchCreatedEvent,
    LogLineEvent,
    SessionEndedEvent,
    TaskStatusEvent,
)
from winslow.exceptions import WinslowError
from winslow.task.status import (
    ACTIVE_STATUSES,
    PASSING_STATUSES,
    PROBLEMATIC_STATUSES,
    UNSUCCESSFUL_STATUSES,
    TaskStatus,
)

# STALE is a restored success, so it asks nothing of a person.
ATTENTION_STATUSES = UNSUCCESSFUL_STATUSES - {TaskStatus.STALE}

# ValueError covers a payload that this version of the client cannot decode,
# KeyError a session that left the registry of this process.
FEED_FAILURES = (WinslowError, OSError, ValueError, KeyError)

# The batches whose stored log lines a new feed reads. A task that ran before
# them shows no line until it logs again.
SEED_BATCHES = 20
LOG_LENGTH = 200

# The time that starts a stored log line. A pushed line has none.
_STAMP = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC - ")


def _epoch(stamp):
    """The epoch seconds of a UTC stamp, or None for an impossible date."""
    try:
        return datetime.fromisoformat(f"{stamp}+00:00").timestamp()
    except ValueError:
        return None


@dataclass(frozen=True)
class LogLine:
    """The latest log line of one task, and the batch that wrote it."""

    text: str
    batch_uuid: str
    # Epoch seconds, or None when a stored line carries no time.
    logged_at: float | None

    @classmethod
    def of(cls, line, batch_uuid, now=None):
        """The first text line alone: a traceback fills many."""
        stamp = _STAMP.match(line)
        text = line[stamp.end() :] if stamp else line
        logged_at = _epoch(stamp[1]) if stamp else now
        first = next(iter(text.strip().splitlines()), "")
        return cls(first[:LOG_LENGTH], batch_uuid, logged_at)


def _is_open(batch):
    return batch.completed_at is None


def _latest(batches):
    return max(batches.values(), key=lambda batch: batch.created_at, default=None)


def _retained(batches):
    """The open batches and the latest one. A session can hold hundreds."""
    latest = _latest(batches)
    return {
        uuid: batch
        for uuid, batch in batches.items()
        if _is_open(batch) or batch is latest
    }


@dataclass(frozen=True)
class SessionState:
    """The task statuses and the batches of one session. Each method returns
    a new state."""

    statuses: dict = field(default_factory=dict)
    # {task key: epoch seconds}, for the changes this client saw.
    changed: dict = field(default_factory=dict)
    labels: dict = field(default_factory=dict)
    batches: dict = field(default_factory=dict)
    # {task key: (created_at, uuid)} of the latest batch that holds the task.
    owners: dict = field(default_factory=dict)
    # {task key: LogLine}, each one from the owner of its task.
    lines: dict = field(default_factory=dict)

    def seeded(self, snapshot, roster, history=()):
        """The state over a snapshot. The events in this state win: the
        subscription starts first, so each one is as new as the snapshot, or
        a newer event follows it."""
        batches = {batch.uuid: batch for batch in snapshot.batches}
        stored = {
            key: LogLine.of(outcome.last_log, batch.uuid)
            for batch in sorted(history, key=lambda batch: batch.created_at)
            for key, outcome in batch.tasks.items()
        }
        return replace(
            self,
            lines={**stored, **self.lines},
            statuses={
                **{key: TaskStatus[name] for key, name in snapshot.tasks.items()},
                **self.statuses,
            },
            labels={**{task.key: task.label for task in roster}, **self.labels},
            batches=_retained({**batches, **self.batches}),
        ).with_owners(snapshot.batches)

    def with_owners(self, batches):
        """The state after the batches took over their tasks. A line of an
        earlier batch says nothing about the new one, so it leaves."""
        claims = sorted(
            [
                *((claim, key) for key, claim in self.owners.items()),
                *(((b.created_at, b.uuid), key) for b in batches for key in b.tasks),
            ]
        )
        owners = {key: claim for claim, key in claims}
        return replace(
            self,
            owners=owners,
            lines={
                key: line
                for key, line in self.lines.items()
                if key not in owners or owners[key][1] == line.batch_uuid
            },
        )

    def with_line(self, key, line):
        owner = self.owners.get(key)
        if owner is not None and owner[1] != line.batch_uuid:
            return self
        return replace(self, lines={**self.lines, key: line})

    def with_status(self, key, status, now):
        # The heal of a sequence gap repeats every status (see SessionSnapshot.as_events).
        if self.statuses.get(key) is status:
            return self
        return replace(
            self,
            statuses={**self.statuses, key: status},
            changed={**self.changed, key: now},
        )

    def with_batch(self, batch):
        return replace(
            self,
            labels={**self.labels, **batch.tasks},
            batches=_retained({**self.batches, batch.uuid: batch}),
        ).with_owners((batch,))


@dataclass(frozen=True)
class TaskView:
    label: str
    status: TaskStatus
    changed_at: float | None = None
    # The latest log line, and its time in epoch seconds.
    log: str = ""
    logged_at: float | None = None

    @property
    def rank(self):
        if self.status in ACTIVE_STATUSES:
            return 0
        return 1 if self.status in ATTENTION_STATUSES else 2


@dataclass(frozen=True)
class BatchView:
    uuid: str
    action: str
    status: str
    task_count: int
    created_at: float
    started_at: float | None
    completed_at: float | None

    @classmethod
    def of(cls, info):
        return cls(**{f.name: getattr(info, f.name) for f in fields(cls)})


@dataclass(frozen=True)
class SessionView:
    """One session as the hub shows it. A server publishes the same value
    (see ServerStatus), so a local and a published row follow one rule."""

    session_id: str
    name: str
    started_at: float
    # In the order of the workflow, as in the Tasks pane, so a row keeps its
    # place while its status changes. A skipped task is left out.
    tasks: tuple[TaskView, ...]
    # The latest open batch, or the latest batch, or None.
    batch: BatchView | None = None
    # The identifier options of the workflow, or empty (see
    # Workflow.identifier_suffix).
    identifier: str = ""

    @classmethod
    def of(cls, info, state):
        # The roster fills the labels first, in the order of the workflow.
        known = [key for key in state.labels if key in state.statuses]
        ordered = dict.fromkeys([*known, *state.statuses])
        views = (
            _task_view(state, key, state.statuses[key])
            for key in ordered
            if state.statuses[key] is not TaskStatus.SKIPPED
        )
        opened = {u: b for u, b in state.batches.items() if _is_open(b)}
        batch = _latest(opened or state.batches)
        return cls(
            session_id=info.session_id,
            name=info.display_name,
            started_at=info.started_at,
            tasks=tuple(views),
            batch=None if batch is None else BatchView.of(batch),
            identifier=info.identifier_suffix,
        )

    @cached_property
    def running(self):
        return tuple(task for task in self.tasks if task.rank == 0)

    @cached_property
    def attention(self):
        return tuple(task for task in self.tasks if task.rank == 1)

    @property
    def is_busy(self):
        return bool(self.running) or (self.batch is not None and _is_open(self.batch))

    @property
    def is_idle(self):
        return not self.is_busy and not self.attention

    @property
    def summary(self):
        """The (completed, problematic, total) counts of the shown tasks."""
        return (
            sum(1 for task in self.tasks if task.status in PASSING_STATUSES),
            sum(1 for task in self.tasks if task.status in PROBLEMATIC_STATUSES),
            len(self.tasks),
        )


def _task_view(state, key, status):
    # A passed task needs no line, as in the Tasks pane.
    line = None if status in PASSING_STATUSES else state.lines.get(key)
    return TaskView(
        label=state.labels.get(key, key),
        status=status,
        changed_at=state.changed.get(key),
        log=line.text if line else "",
        logged_at=line.logged_at if line else None,
    )


class SessionFeed:
    """The live state of one session: a snapshot, then the pushed events.
    The handlers run on the receiver thread of the wire."""

    def __init__(self, client):
        self.client = client
        self.state = SessionState()
        self.ended = False
        self._lock = threading.Lock()
        self._topics = {
            TaskStatusEvent: self._on_status,
            BatchCreatedEvent: self._on_batch,
            BatchCompletedEvent: self._on_batch,
            LogLineEvent: self._on_line,
            SessionEndedEvent: self._on_ended,
        }

    def open(self):
        for topic, handler in self._topics.items():
            self.client.subscribe(topic, handler)
        snapshot, roster = self.client.snapshot(), self.client.roster()
        history = self._history()
        self._update(lambda state: state.seeded(snapshot, roster, history))
        return self

    def close(self):
        for topic, handler in self._topics.items():
            self.client.unsubscribe(topic, handler)

    def _history(self):
        """The latest batches with their outcomes. The log lines are optional:
        a server of another version can refuse the read."""
        try:
            return self.client.history(limit=SEED_BATCHES)
        except FEED_FAILURES:
            return ()

    def _update(self, change):
        with self._lock:
            self.state = change(self.state)

    def _on_status(self, event):
        now = time.time()
        self._update(lambda state: state.with_status(event.key, event.status, now))

    def _on_batch(self, event):
        self._update(lambda state: state.with_batch(event.info))

    def _on_line(self, event):
        line = LogLine.of(event.line, event.batch_uuid, time.time())
        self._update(lambda state: state.with_line(event.task_key, line))

    def _on_ended(self, event):
        self.ended = True


class SessionFollower:
    """The feeds of the live sessions of one AppClient."""

    def __init__(self):
        # {session id: (SessionInfo, SessionFeed)}, replaced whole by follow.
        self._feeds = {}
        # The ids of the live sessions that the last follow could not read.
        self.unread = frozenset()

    @property
    def sessions(self):
        return tuple(
            SessionView.of(info, feed.state) for info, feed in self._feeds.values()
        )

    def follow(self, client, infos, reopen=False):
        """Open a feed per new live session, and close the feeds of the others.
        reopen replaces every feed: a restarted server no longer knows a batch
        that closed with the connection, so its close event never comes."""
        live = {i.session_id: i for i in infos if i.status not in ("ENDED", "ERROR")}
        kept = {
            session_id: feed
            for session_id, (_, feed) in self._feeds.items()
            if session_id in live and not feed.ended and not reopen
        }
        for session_id, (_, feed) in self._feeds.items():
            if session_id not in kept:
                feed.close()
        followed = (
            (session_id, info, kept.get(session_id) or _open_feed(client, session_id))
            for session_id, info in live.items()
        )
        self._feeds = {
            session_id: (info, feed)
            for session_id, info, feed in followed
            if feed is not None
        }
        self.unread = frozenset(live) - frozenset(self._feeds)

    def close(self):
        for _, feed in self._feeds.values():
            feed.close()
        self._feeds = {}


def _open_feed(client, session_id):
    """The open feed of one session, or None when the server refuses the
    read, for example because the session ended after the list was read."""
    feed = None
    try:
        feed = SessionFeed(client.session(session_id))
        return feed.open()
    except FEED_FAILURES:
        if feed is not None:
            feed.close()
        return None
