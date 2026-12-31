import collections
import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum, auto
from typing import NamedTuple, Optional, TYPE_CHECKING

from winslow.conf import settings
from winslow.constraint_spans import ConstraintSpan, recording_constraint_spans
from winslow.task.status import TaskStatus

if TYPE_CHECKING:
    from winslow.task.context import TaskExecutionContext
    from winslow.model import TaskInfo
    from winslow.runner.store import ExecutionRecordStore


class ExecutionAction(Enum):
    RUN = "run"
    CHECK = "check"


class ExecutionStatus(Enum):
    QUEUED = auto()
    RUNNING = auto()
    FINISHED = auto()
    STOPPED = auto()
    # A framework error aborted the batch before it could finish its tasks
    # (see ExecutionBatch.complete). The error message rides BatchInfo.
    ERRORED = auto()
    # The process died while the batch ran: a restore found the record open
    # in the state store. Only a restore writes it, into history.
    INTERRUPTED = auto()

    def __str__(self):
        return self.name.replace("_", " ")


class ExecutionPhase(Enum):
    """The steps of a task in one batch.

    This enum controls the cache lifecycle of the transient properties (see
    TransientProperty and BaseRunner.task_scope). Each checkability gate opens a
    new logical pass and resets the cache. The phases after the gate inherit the
    pass. A standalone check, such as a check action or a dependency probe, is
    one pass. The run flow has two passes: the pre-run gate opens the pass for
    the runnability and the run, and the post-run gate opens the separate
    verification pass.

    The declaration order is the run order. Consumers iterate the enum to sort by
    execution order, for example the transients table of the task detail."""

    # check only flow
    CHECKABILITY = "checkability"
    CHECK = "check"

    # run flow
    PRE_RUN_CHECKABILITY = "pre_run_checkability"
    PRE_RUN_CHECK = "pre_run_check"
    RUNNABILITY = "runnability"
    RUN = "run"
    POST_RUN_CHECKABILITY = "post_run_checkability"
    POST_RUN_CHECK = "post_run_check"

    @property
    def resets_cache(self):
        return self in (
            ExecutionPhase.CHECKABILITY,
            ExecutionPhase.PRE_RUN_CHECKABILITY,
            ExecutionPhase.POST_RUN_CHECKABILITY,
        )

    @property
    def checkability(self):
        """The gate phase that opens the pass of this check phase."""
        return {
            ExecutionPhase.CHECK: ExecutionPhase.CHECKABILITY,
            ExecutionPhase.PRE_RUN_CHECK: ExecutionPhase.PRE_RUN_CHECKABILITY,
            ExecutionPhase.POST_RUN_CHECK: ExecutionPhase.POST_RUN_CHECKABILITY,
        }[self]

    def __str__(self):
        return self.value


@dataclass(frozen=True)
class PhaseSpan:
    phase: ExecutionPhase
    started_at: datetime
    completed_at: datetime | None = None
    # The constraints and the hook of the phase in call order, bound at the end
    # of the phase. The run phase has none.
    constraint_spans: tuple[ConstraintSpan, ...] = ()
    # The status of the task at the end of the phase. A later check can replace
    # the final status of the task, so only this value keeps an error of a run.
    status: TaskStatus | None = None

    @property
    def duration(self) -> float | None:
        if self.completed_at:
            return (self.completed_at - self.started_at).total_seconds()
        return None

    @classmethod
    def from_stored(cls, span):
        """The span of one stored phase (see winslow.model.stored_outcomes)."""
        completed_at = span["completed_at"]
        return cls(
            phase=ExecutionPhase(span["phase"]),
            started_at=datetime.fromtimestamp(span["started_at"]),
            completed_at=(
                datetime.fromtimestamp(completed_at)
                if completed_at is not None
                else None
            ),
            # A batch from an older winslow has no constraint spans.
            constraint_spans=tuple(
                ConstraintSpan.from_stored(c) for c in span.get("constraint_spans", ())
            ),
            # A batch from an older winslow has no phase status.
            status=TaskStatus.__members__.get(span.get("status")),
        )


class StatusNote(NamedTuple):
    """One status of a record with the message and the context of the task
    signal that set it. The message is empty and the context is None when no
    signal set the status."""

    status: object = None
    message: str = ""
    context: dict | None = None


def _new_log_buffer():
    return collections.deque(maxlen=settings.EXECUTION_RECORD_LOG_BUFFER_SIZE)


@dataclass(eq=False)
class ExecutionRecord:
    # A value snapshot, never the task: the record outlives the session. The
    # batch-completion sweep replaces the registration stub (see TaskInfo).
    info: "TaskInfo"
    store: "Optional[ExecutionRecordStore]" = field(default=None, repr=False)
    logs: collections.deque = field(default_factory=_new_log_buffer)
    # Each container below is rebound per write, so a reader on another
    # thread holds a complete value (see track_phase).
    # PhaseSpan items in execution order. The same phase can occur more than one
    # time, for example when a later group probes a dependency again.
    phases: tuple = ()
    # ExecutionPhase -> {transient_property name: safe str | NOT_MATERIALIZED}.
    # Captured per phase while the task runs (see snapshot_phase).
    transient_snapshots: dict = field(default_factory=dict)
    # ExecutionPhase -> tuple[CacheReadSnapshot]. A repeated phase overwrites,
    # so the last occurrence wins, exactly like transient_snapshots.
    cache_snapshots: dict = field(default_factory=dict)
    # The last status write with its message and its context, rebound as one
    # value. A reader on another thread thus gets them together with the status.
    note: StatusNote = StatusNote()
    # The last status that the runner set. A status that a waiting thread mirrors
    # does not change it (see InteractiveRunner.set_status).
    runner_status: TaskStatus | None = None
    # The CODE_VERSION setting of the process that ran the task.
    code_version: str | None = None

    def __post_init__(self):
        # append_log runs on worker threads while log_tail snapshots on the
        # serve loop; an unguarded list(deque) raises mid-append.
        self._log_lock = threading.Lock()

    def __hash__(self):
        return hash(self.info.key)

    def __eq__(self, other):
        if not isinstance(other, ExecutionRecord):
            return NotImplemented
        return self.info.key == other.info.key

    @property
    def last_log(self) -> str:
        return self.logs[-1] if self.logs else ""

    @property
    def started_at(self) -> datetime | None:
        return self.phases[0].started_at if self.phases else None

    @property
    def completed_at(self) -> datetime | None:
        return self.phases[-1].completed_at if self.phases else None

    @property
    def duration(self) -> float | None:
        if self.started_at and self.completed_at:
            return (self.completed_at - self.started_at).total_seconds()
        return None

    @contextmanager
    def track_phase(self, phase):
        """One phase of the timeline. The task runs on one worker at a time
        (see InteractiveRunner._claims), so the record has one writer and the
        rebinds need no lock."""
        span = PhaseSpan(phase, datetime.now())
        self.phases = (*self.phases, span)
        with recording_constraint_spans() as spans:
            try:
                yield
            finally:
                closed = replace(
                    span,
                    completed_at=datetime.now(),
                    constraint_spans=tuple(spans),
                    status=self.runner_status,
                )
                self.phases = tuple(closed if s is span else s for s in self.phases)

    def snapshot_phase(self, phase, transients=None, cache_reads=None):
        """The values that one phase materialized (see InteractiveRunner.task_scope)."""
        if transients:
            self.transient_snapshots = {**self.transient_snapshots, phase: transients}
        if cache_reads:
            self.cache_snapshots = {**self.cache_snapshots, phase: cache_reads}

    def annotate(self, status, message="", context=None):
        """Bind the message and the context to the status. A repeated status
        with neither keeps the note of the first write."""
        if message or context is not None or self.note.status is not status:
            self.note = StatusNote(status, message, context)

    def note_for(self, status) -> StatusNote:
        """Return the note of the status. The result is an empty note when the
        last note belongs to another status."""
        note = self.note
        return note if note.status is status else StatusNote(status)

    def append_log(self, line: str):
        with self._log_lock:
            self.logs.append(line)

    def log_tail(self, limit):
        """The last `limit` log lines, as a consistent copy."""
        with self._log_lock:
            return list(self.logs)[-limit:]

    def detail(self):
        """The RecordDetail of this record."""
        # A lazy import: winslow.model builds on this module.
        from winslow.model import RecordDetail

        return RecordDetail.from_record(self)

    def notify_display_log(self, line: str):
        if self.store:
            self.store.emit_log_appended(self.info.key, line)


def nothing():
    """The loader of a record that has no stored value."""
    return None


@dataclass(eq=False)
class StoredRecord(ExecutionRecord):
    """A record that a restore built from the state store. The log lines and
    the task detail stay in the store until a reader asks for them."""

    stored_last_log: str = ""
    load_log: Callable[[], list] = list
    # Returns the stored detail as plain values, or None when the batch has none.
    load_detail: Callable[[], dict | None] = nothing
    # Returns the source tree of the current task class, or None.
    load_source: Callable[[], object] = nothing

    @property
    def last_log(self) -> str:
        return self.stored_last_log

    def log_tail(self, limit):
        return self.load_log()[-limit:]

    def detail(self):
        from winslow.model import RecordDetail

        stored = self.load_detail()
        if stored is None:
            return super().detail()
        return RecordDetail.from_stored(stored, self.load_source())


@dataclass
class ExecutionBatch:
    uuid: str
    action: ExecutionAction
    created_at: datetime
    task_count: int = 0
    status: ExecutionStatus = ExecutionStatus.QUEUED
    # Not read yet. It equals created_at while a batch starts synchronously. It
    # becomes the measure of the queue wait when the runner does the dispatch.
    started_at: datetime | None = None
    completed_at: datetime | None = None
    execution_context: Optional["TaskExecutionContext"] = None
    # The user of the request that submitted the batch, the kind and the id of
    # its credential. None for a local run (see PermissionContext).
    user: str | None = None
    credential: str | None = None
    credential_id: str | None = None
    # Task identity keys, batch-scoped. The durable data stays in the
    # TaskStatus values, which fill this set again each batch.
    errored: set = field(default_factory=set)

    def __post_init__(self):
        self._stop_event = threading.Event()
        self._worker = None
        self._error = None
        # Serializes the status transitions: request_stop runs on an action
        # thread while start and complete run on the worker.
        self._transition_lock = threading.Lock()

    def attach_worker(self, thread):
        self._worker = thread

    def record_error(self, exc):
        self._error = exc

    @property
    def error(self):
        """The message of a recorded framework error, or None."""
        return str(self._error) if self._error is not None else None

    def release_error(self):
        """Replace a recorded error at session end with a type-and-message copy:
        frames, args and attributes such as AttributeError.obj retain tasks."""
        if self._error is not None:
            self._error = _detached_error(self._error)

    def wait(self, timeout=None):
        """Block until the worker of the batch finishes. The blocking runner APIs
        (bulk_run, headless run and check) submit and then wait. An exception
        that the body propagated (reraise_errors) is raised again here, on the
        thread of the submitter. Those APIs thus keep their abort behavior."""
        if self._worker is not None:
            self._worker.join(timeout)
        if self._error is not None:
            raise self._error

    def join(self, timeout=None):
        """Block until the worker finishes, or the timeout. Returns True when
        the worker is gone. wait() raises the recorded error, a shutdown drain
        must not (see ServeApp.drain)."""
        if self._worker is not None:
            self._worker.join(timeout)
            return not self._worker.is_alive()
        return True

    @property
    def stop_requested(self):
        return self._stop_event.is_set()

    def request_stop(self):
        with self._transition_lock:
            if self.status not in (ExecutionStatus.QUEUED, ExecutionStatus.RUNNING):
                return
            self._stop_event.set()
            self.status = ExecutionStatus.STOPPED

    def start(self):
        with self._transition_lock:
            self.status = ExecutionStatus.RUNNING
            self.started_at = datetime.now()

    def complete(self):
        with self._transition_lock:
            if self.status != ExecutionStatus.STOPPED:
                self.status = (
                    ExecutionStatus.ERRORED
                    if self._error is not None
                    else ExecutionStatus.FINISHED
                )
            self.completed_at = datetime.now()


def _detached_error(exc):
    """A new exception that keeps only the type and the message of exc. A
    constructor that refuses one string argument gets a RuntimeError."""
    try:
        return type(exc)(str(exc))
    except Exception:
        return RuntimeError(f"{type(exc).__name__}: {exc}")


def new_batch(uuid, action, tasks, execution_context, errored):
    # A lazy import: winslow.task imports the runner package.
    from winslow.task.context import current_permissions

    permissions = current_permissions()
    return ExecutionBatch(
        uuid=uuid,
        action=action,
        created_at=datetime.now(),
        task_count=len(tasks),
        execution_context=execution_context,
        user=permissions.user if permissions else None,
        credential=permissions.credential if permissions else None,
        credential_id=permissions.credential_id if permissions else None,
        errored=errored,
    )
