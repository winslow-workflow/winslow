"""The data model of the session port: every value shape that crosses the
port or the serve boundary (the payload rule, see winslow.events). Every
field is JSON-safe. The local adapter hands these instances through
in-process (see winslow.client.local). winslow.protocol.codec writes each
to the wire and decodes the payload back, so a wire shape has exactly one
declaration.

The producing side keeps the from_x classmethods, for example from_task and
from_batch. A constructor that needs core machinery imports it inside the
method, so this module imports nothing from winslow at module level."""

import copy
from dataclasses import asdict, dataclass, fields, replace
from enum import StrEnum
from pathlib import Path
from typing import Optional


# --- the cache value shapes --------------------------------------------------


class EntryState(StrEnum):
    """The freshness of one entry, derived at peek time (see BaseCache.inspect)."""

    COLD = "cold"
    WARM = "warm"
    STALE = "stale"
    # A loader produces the value right now. A live observation only: the
    # state never appears in a history snapshot.
    COMPUTING = "computing"
    # A delete or a loader failed on the entry. The error context of the
    # projection names the operation and the layer (see CacheEntryError).
    ERRORED = "errored"


# States with a trustworthy value: ERRORED can carry a leftover one.
PREVIEWABLE_STATES = frozenset((EntryState.WARM, EntryState.STALE))


class ErrorOrigin(StrEnum):
    """The operation that left an entry in the ERRORED state."""

    DELETE = "delete"
    LOAD = "load"


@dataclass(frozen=True)
class CacheEntryError:
    """The error context of one entry: the failed operation and its layer.
    Plain strings only, so the context stays wire-ready. A successful write
    of the entry clears it (see BaseCache._entry_value)."""

    origin: ErrorOrigin
    tier: Optional[str]  # the failing storage layer; None for a loader error
    message: str
    at: float
    # The traceback, formatted at failure time: a string retains no frame,
    # so the context stays GC-safe and a value view can show the full cause.
    traceback: Optional[str] = None


class SnapshotEncoding(StrEnum):
    """What the rendered field of a snapshot holds. TEXT displays as it is;
    JSON deserializes back into a value for a tree view."""

    TEXT = "text"
    JSON = "json"


@dataclass(frozen=True)
class CacheReadSnapshot:
    """One recorded cache read of a task phase, rendered and bounded. Plain
    strings only, so a history record outlives the session and its caches.
    A summary marks a bounded rendering; a full rendering carries none."""

    scope: str
    cache_name: str
    entry_name: str
    written_at: float
    rendered: str
    summary: Optional[str]
    encoding: SnapshotEncoding


@dataclass(frozen=True)
class CacheEntryInfo:
    """The projection of one cache entry for a UI layer. Plain scalar fields
    only, so the projection is wire-ready. It never carries the value."""

    scope: str
    cache_name: str
    entry_name: str
    state: EntryState
    written_at: Optional[float]
    ttl: Optional[float]
    eager: bool
    depends_on: tuple[str, ...]
    storage: str
    error: Optional[CacheEntryError]
    # The user whose load wrote the value, or None (see StorageRecord.written_by).
    written_by: Optional[str] = None


# --- the task view model -----------------------------------------------------

# The value of a property that no automatic capture evaluated (see
# TaskInfo.from_task). Only the on-demand capture runs a getter.
NOT_EVALUATED = "<not evaluated>"

# One attribute section of a full TaskInfo capture: a (title, columns, rows)
# triple of plain strings (see winslow.task.info._attribute_sections).
AttributeSection = tuple[str, tuple[str, ...], tuple[tuple[str, ...], ...]]


@dataclass(frozen=True)
class SourceNode:
    """A node in the inheritance source tree of a task. label and location
    are display-ready, so a consumer renders the tree without the origin
    rules of winslow.task.info."""

    name: str
    module: str
    source: str
    path: str | None  # the absolute source file
    children: tuple["SourceNode", ...]
    # The name, with the location in parentheses only for an ambiguous name.
    label: str = ""
    # The project-relative path, or the dotted module outside the project.
    location: str = ""


@dataclass(frozen=True)
class TaskRef:
    """A renderable pointer to another task: what a dependency row needs. No
    nested dependencies, so a TaskInfo stays bounded on a deep graph."""

    key: str
    label: str
    is_premier: bool
    is_terminal: bool
    is_noop: bool

    def __str__(self):
        return self.label

    @classmethod
    def from_task(cls, task):
        return cls(
            key=task.identity_key,
            label=str(task),
            is_premier=task.is_premier,
            is_terminal=task.is_terminal,
            is_noop=task.is_noop,
        )


@dataclass(frozen=True, eq=False)
class TaskInfo:
    """The value view model of a task: plain values only, so asdict is
    JSON-serializable and history can hold it without a retention of the task.

    from_task has two depths. The stub, the default, carries the identity and
    the dependency refs. The full capture adds attributes, docs, source and
    transients, and it evaluates a getter only with evaluate=True, which only
    the on-demand detail view passes. Equality and hash use the key."""

    key: str
    label: str
    name: str
    is_premier: bool
    is_terminal: bool
    is_noop: bool
    task_class: str
    index: int
    groups: tuple[str, ...] = ()
    # The agent that does the work of the task, or None (see Task.agent_name).
    agent_name: str | None = None
    parameters: dict | None = None
    dependencies: tuple[TaskRef, ...] = ()
    premier_dependencies: tuple[TaskRef, ...] = ()
    terminal_dependencies: tuple[TaskRef, ...] = ()
    # The trust fields of the check_ttl rule, from the session snapshots. None
    # means no verification on record, or no TTL (see Workflow.task_info).
    checked_at: float | None = None
    effective_ttl: float | None = None
    # Full-capture fields. None marks a stub, an empty tuple marks a capture
    # that found nothing. A doc is a (title, markdown) pair.
    attributes: tuple[AttributeSection, ...] | None = None
    docs: tuple[tuple[str, str], ...] | None = None
    source: SourceNode | None = None
    transients: tuple[str, ...] | None = None

    def __str__(self):
        return self.label

    def __hash__(self):
        return hash(self.key)

    def __eq__(self, other):
        if not isinstance(other, TaskInfo):
            return NotImplemented
        return self.key == other.key

    def get_name(self):
        return self.name

    def get_groups(self):
        return frozenset(self.groups)

    def get_agent_name(self):
        return self.agent_name

    @property
    def groups_readable(self):
        return ", ".join(self.groups) if self.groups else None

    @classmethod
    def from_stored(cls, key, label, index, task=None, parameters=None):
        """The stub of a task in a stored batch, from the live task when the
        workflow still has it. The label is the one the batch stored. The
        stored parameters serve a task that the workflow no longer has: the
        key of a live task fixes its parameters."""
        if task is not None:
            return replace(cls.from_task(task), label=label)
        return cls(
            key=key,
            label=label,
            name=label,
            is_premier=False,
            is_terminal=False,
            is_noop=False,
            task_class="",
            index=index,
            parameters=parameters,
        )

    @classmethod
    def from_task(
        cls,
        task,
        full=False,
        evaluate=False,
        root_dir=None,
        checked_at=None,
        effective_ttl=None,
    ):
        # The capture machinery walks live classes and files, so it stays in
        # winslow.task.info; only the value shape lives here.
        from winslow.decorators import declared_transient_properties
        from winslow.task.info import (
            _attribute_sections,
            _display_parameters,
            _safe_sourcefile,
            _task_docs,
            labeled_source_tree,
        )

        full = full or evaluate
        deps = task.dependent_tasks
        task_cls = task.__class__

        return cls(
            key=task.identity_key,
            checked_at=checked_at,
            effective_ttl=effective_ttl,
            label=str(task),
            name=task.instance_name,
            is_terminal=task.is_terminal,
            is_premier=task.is_premier,
            is_noop=task.is_noop,
            index=task._index,
            # The real source file through inspect, and not the synthetic scoped
            # __module__.
            task_class=f"{task_cls.__qualname__} ({_safe_sourcefile(task_cls) or task_cls.__module__})",
            groups=tuple(sorted(task.get_groups())),
            agent_name=task.get_agent_name(),
            parameters=_display_parameters(task) or None,
            dependencies=tuple(
                TaskRef.from_task(d)
                for d in deps
                if not (d.is_premier or d.is_terminal)
            ),
            premier_dependencies=tuple(
                TaskRef.from_task(d) for d in deps if d.is_premier
            ),
            terminal_dependencies=tuple(
                TaskRef.from_task(d) for d in deps if d.is_terminal
            ),
            attributes=_attribute_sections(task, root_dir, evaluate) if full else None,
            docs=_task_docs(task) if full else None,
            source=labeled_source_tree(task_cls, root_dir) if full else None,
            transients=(
                tuple(sorted(declared_transient_properties(task_cls))) if full else None
            ),
        )


# --- the batch and session state shapes --------------------------------------


def _batch_options(batch):
    """The batch option snapshot of the execution context, without the uuid."""
    context = batch.execution_context
    if context is None:
        return None
    return {
        name: value for name, value in asdict(context).items() if name != "batch_uuid"
    }


@dataclass(frozen=True)
class BatchInfo:
    """The value snapshot of one batch, for events and the wire (the payload
    rule, see winslow.events). Enum values travel by name, timestamps as epoch
    seconds."""

    uuid: str
    action: str
    status: str
    task_count: int
    # The roster, {identity key: label} (see BatchRecord.tasks).
    tasks: dict[str, str]
    # The batch option snapshot of the execution context, without the uuid.
    options: dict | None
    created_at: float
    started_at: float | None
    completed_at: float | None
    # The message of the framework error that aborted the batch, or None.
    error: str | None = None
    # The user that submitted the batch and the kind and id of its credential.
    # None for a local run.
    user: str | None = None
    credential: str | None = None
    credential_id: str | None = None

    @classmethod
    def from_batch(cls, batch, tasks):
        return cls._build(batch, {task.identity_key: str(task) for task in tasks})

    @classmethod
    def from_stored(cls, batch, store):
        """The info of a stored batch: the labels come from its records, so
        a snapshot carries the value the created event carried. The
        reconnect heal re-emits it (see RemoteSessionClient._on_snapshot)."""
        labels = (
            {key: store.get_record(key).info.label for key, _ in store.items()}
            if store is not None
            else {}
        )
        return cls._build(batch, labels)

    @classmethod
    def _build(cls, batch, tasks):
        return cls(
            uuid=batch.uuid,
            action=batch.action.name,
            status=batch.status.name,
            task_count=batch.task_count,
            tasks=tasks,
            options=_batch_options(batch),
            created_at=batch.created_at.timestamp(),
            started_at=(batch.started_at.timestamp() if batch.started_at else None),
            completed_at=(
                batch.completed_at.timestamp() if batch.completed_at else None
            ),
            error=batch.error,
            user=batch.user,
            credential=batch.credential,
            credential_id=batch.credential_id,
        )


@dataclass(frozen=True)
class DependencyStatus:
    """The live status of one dependency of a task (see
    SessionClient.dependency_statuses). active is True while a batch works on
    the dependency. Its status then changes without a new batch."""

    key: str
    label: str
    status: str
    active: bool = False


@dataclass(frozen=True)
class GateResult:
    """The result of one gate of a run: a runnability constraint, or can_run
    (see SessionClient.runnability). passed is None for a gate that the read
    did not call, and for a gate that raised an error. message and context
    are those of a rejection or a block. error is the text of a raised error."""

    name: str
    passed: bool | None = None
    message: str = ""
    context: dict | None = None
    error: str = ""


@dataclass(frozen=True)
class Runnability:
    """What holds back a run of one task (see SessionClient.runnability).
    dependencies holds the unsatisfied dependencies in pipeline order.
    constraints holds one result for each runnability constraint, in declared
    order."""

    key: str
    status: str
    dependencies: tuple[DependencyStatus, ...]
    constraints: tuple[GateResult, ...]
    can_run: GateResult


@dataclass(frozen=True)
class ReviewerFiles:
    """Where a reviewer writes its next round (see ReviewFiles)."""

    folder: str
    next_round: int
    # The fingerprint of each reviewed producer, which a round writes into
    # the file of that producer.
    fingerprints: dict[str, str]


@dataclass(frozen=True)
class ReviewEdge:
    """A change of the work of a producer, which a reviewer declared in a
    round (see winslow.review.state.Edge). types is sorted, and empty for a
    change with no type."""

    author: str
    round: int
    types: tuple[str, ...]
    before: str
    after: str
    accepted: bool


@dataclass(frozen=True)
class ProducerReview:
    """The state of one producer with one reviewer (see ReviewFiles). round and
    path are None when the reviewer has no round, or no file for the producer
    in its last round."""

    round: int | None
    path: str | None
    # The value of the ReviewState: passed, review, fix, declined or limit.
    state: str
    # The declared changes of the work that this reviewer made, in round order.
    edges: tuple[ReviewEdge, ...] = ()


@dataclass(frozen=True)
class ReviewFiles:
    """The review files of one task, for an agent that writes them by hand:
    reviewer is set for a Reviewer task, producer for a Producer task, keyed by
    the reviewer key."""

    reviewer: ReviewerFiles | None
    producer: dict[str, ProducerReview] | None


@dataclass(frozen=True)
class ReviewPair:
    """One producer with one of its reviewers, as the files stand (see
    SessionClient.review_states). producer and reviewer are identity keys. One
    read of the last file of the reviewer for the producer gives state,
    actioned, path and failures."""

    producer: str
    reviewer: str
    # The value of the ReviewState. None where error says why it is unread.
    state: str | None
    # True where the failures stand and the producer set actioned. A pair at
    # the limit has the state limit, so only this shows that it is declined.
    actioned: bool
    # The rounds that count toward limit, and the limit of the reviewer.
    # Each is None where error says why.
    used: int | None
    limit: int | None
    path: str | None
    # The open failures, as the file holds them.
    failures: tuple[dict, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class TaskOutcome:
    """The outcome of one task in one batch: the status of the record store
    plus the record fields a history row shows."""

    status: str
    started_at: float | None
    duration: float | None
    last_log: str
    # The message behind the status: the text of the block, fail or
    # require_action signal, or the reason of the runner for a block. The
    # value is empty when the status has no message.
    signal_message: str = ""
    # The structured data that the task signal gave beside its message: a dict
    # of JSON values. The value is None when the signal gave no context.
    signal_context: dict | None = None
    # The version of the code that ran the task (see the CODE_VERSION setting).
    code_version: str | None = None
    # The parameters of the task as {name: display value}. None for a task
    # with no parameters (see TaskInfo.parameters).
    parameters: dict | None = None

    @classmethod
    def from_record(cls, status, record):
        note = record.note_for(status)
        return cls(
            status=status.name,
            started_at=(record.started_at.timestamp() if record.started_at else None),
            duration=record.duration,
            last_log=record.last_log,
            signal_message=note.message,
            # A copy, so a change by the reader does not reach the record.
            signal_context=copy.deepcopy(note.context),
            code_version=record.code_version,
            parameters=copy.copy(record.info.parameters),
        )


def task_outcomes(store):
    """{identity key: TaskOutcome} of one execution record store."""
    return {
        key: TaskOutcome.from_record(status, store.get_record(key))
        for key, status in store.items()
    }


def stored_outcomes(store):
    """{identity key: the outcome as plain values} of one execution record
    store, for the batch record (see BatchRecord.outcomes): the fields of
    TaskOutcome, the name, the index and is_noop of TaskInfo, and the phase
    timeline of the task under phases, one item per PhaseInfo in execution
    order."""
    return {
        key: {
            **asdict(TaskOutcome.from_record(status, store.get_record(key))),
            "name": store.get_record(key).info.name,
            "index": store.get_record(key).info.index,
            "is_noop": store.get_record(key).info.is_noop,
            "phases": [
                asdict(PhaseInfo.from_span(span))
                for span in store.get_record(key).phases
            ],
        }
        for key, status in store.items()
    }


def stored_logs(store):
    """{identity key: log lines} of one execution record store, for each task
    that logged. The lines are the ones that a log_tail read returns."""
    return {
        record.info.key: record.log_tail(record.logs.maxlen)
        for record in store.records
        if record.logs
    }


def stored_details(store):
    """{identity key: the RecordDetail as plain values} of one execution record
    store. The source code is left out: it is most of the size, and a restore
    reads it from the class (see RecordDetail.from_stored)."""
    details = {
        record.info.key: RecordDetail.from_record(record) for record in store.records
    }
    return {
        key: asdict(replace(detail, info=replace(detail.info, source=None)))
        for key, detail in details.items()
    }


@dataclass(frozen=True)
class BatchOutcome:
    """One batch of the history, with the per-task outcomes of its record
    store. A client that subscribes after the batch renders these rows
    without one log_tail call per task."""

    uuid: str
    action: str
    status: str
    task_count: int
    created_at: float
    completed_at: float | None
    # The batch option snapshot, without the uuid (see BatchInfo.options).
    options: dict | None
    tasks: dict[str, TaskOutcome]  # keyed by identity key
    # The user that submitted the batch and the kind and id of its credential.
    # None for a local run.
    user: str | None = None
    credential: str | None = None
    credential_id: str | None = None

    @classmethod
    def from_batch(cls, batch, store):
        return cls(
            uuid=batch.uuid,
            action=batch.action.name,
            status=batch.status.name,
            task_count=batch.task_count,
            created_at=batch.created_at.timestamp(),
            completed_at=(
                batch.completed_at.timestamp() if batch.completed_at else None
            ),
            options=_batch_options(batch),
            user=batch.user,
            credential=batch.credential,
            credential_id=batch.credential_id,
            tasks=task_outcomes(store) if store is not None else {},
        )


@dataclass(frozen=True)
class StatusSnapshot:
    """The latest snapshot of one task in one session. The key is the task
    identity key; the status is a TaskStatus name; checked_at is a wall-clock
    epoch."""

    key: str
    status: str
    checked_at: float


# --- the session info and snapshots -------------------------------------------


@dataclass(frozen=True)
class TaskStatusSummary:
    """The (completed, problematic, total) counts of one session (see
    Session.task_status_summary)."""

    completed: int
    problematic: int
    total: int


@dataclass(frozen=True)
class SessionInfo:
    """One row of the session list (see AppClient.sessions)."""

    session_id: str
    workflow: str
    status: str
    display_name: str
    instance_name: str
    identifier_suffix: str
    started_at: float
    elapsed: float
    task_status_summary: TaskStatusSummary
    # The scope name of the permissions on this session (see Workflow.permission_scope).
    permission_scope: str
    # The project root of the serving process. A client shortens the server
    # source paths with it (see TaskDetailRenderContext.root_dir).
    root_dir: str | None = None
    # The user that started the session, or None for a local start.
    user: str | None = None

    @classmethod
    def from_session(cls, session):
        workflow = session.workflow
        completed, problematic, total = session.task_status_summary
        return cls(
            session_id=session.session_id,
            workflow=str(workflow),
            status=session.status.name,
            display_name=workflow.get_display_name(),
            instance_name=workflow.instance_name,
            identifier_suffix=workflow.identifier_suffix,
            started_at=session.start,
            elapsed=session.elapsed,
            task_status_summary=TaskStatusSummary(
                completed=completed, problematic=problematic, total=total
            ),
            root_dir=workflow.root_dir,
            user=session.user,
            permission_scope=type(workflow).get_permission_scope(),
        )


@dataclass(frozen=True)
class SessionSnapshot:
    """The current state of one session: the task statuses, the batch rows,
    the session log backlog, and the session meta. The subscribe reply and
    the local snapshot read serve the same shape (see EventBridge.snapshot)."""

    session_id: str
    workflow: str
    status: str
    tasks: dict[str, str]  # {identity key: TaskStatus name}
    session_log_backlog: tuple[str, ...]
    batches: tuple[BatchInfo, ...]
    # The cache names of the session, so a client can decide whether to show
    # a caches pane before the first caches read. None once the session has
    # ended and released its caches; an empty tuple means no registered caches.
    cache_names: tuple[str, ...] | None = None

    @classmethod
    def _cache_names(cls, workflow):
        try:
            return tuple(cache.get_name() for cache in workflow.caches())
        except ValueError:
            # The session ended between the status read and this read.
            return None

    @classmethod
    def from_session(cls, session):
        workflow = session.workflow
        return cls(
            session_id=session.session_id,
            workflow=str(workflow),
            status=session.status.name,
            tasks={key: status.name for key, status in workflow.store.items()},
            session_log_backlog=(
                tuple(session.log_buffer.lines)
                if session.log_buffer is not None
                else ()
            ),
            batches=tuple(
                BatchInfo.from_stored(batch, workflow.runner.record_store(batch.uuid))
                for batch in workflow.runner.batches
            ),
            cache_names=cls._cache_names(workflow),
        )

    def as_events(self):
        """The events a live subscriber saw to reach this state: each batch
        created, then completed if it is, then every task status, then the
        end if the session ended. A subscriber that heals a sequence gap
        replays them (see RemoteSessionClient._on_snapshot)."""
        from winslow.events import (
            BatchCompletedEvent,
            BatchCreatedEvent,
            Origin,
            SessionEndedEvent,
            TaskStatusEvent,
        )
        from winslow.task.status import TaskStatus

        # A created event precedes the statuses of its tasks, as on the live bus.
        batches = [
            event
            for info in self.batches
            for event in (
                BatchCreatedEvent(info=info),
                *(
                    [BatchCompletedEvent(info=info)]
                    if info.completed_at is not None
                    else []
                ),
            )
        ]
        statuses = [
            TaskStatusEvent(key=key, status=TaskStatus[name], origin=Origin.RUN)
            for key, name in self.tasks.items()
        ]
        end = (
            [SessionEndedEvent(session_id=self.session_id)]
            if self.status == "ENDED"
            else []
        )
        return tuple(batches + statuses + end)


# --- the record detail --------------------------------------------------------


@dataclass(frozen=True)
class ConstraintInfo:
    """One constraint of a phase, or the hook of the task (see ConstraintSpan)."""

    name: str
    started_at: float
    completed_at: float
    duration: float
    # passed, rejected or errored (see ConstraintResult).
    result: str

    @classmethod
    def from_span(cls, span):
        return cls(
            name=span.name,
            started_at=span.started_at.timestamp(),
            completed_at=span.completed_at.timestamp(),
            duration=span.duration,
            result=span.result.value,
        )


@dataclass(frozen=True)
class PhaseInfo:
    """One entry of a record's phase timeline (see PhaseSpan)."""

    phase: str
    started_at: float
    completed_at: float | None
    duration: float | None
    constraint_spans: tuple[ConstraintInfo, ...] = ()
    # The TaskStatus name at the end of the phase. None while the phase runs, and
    # for a batch from an older winslow.
    status: str | None = None

    @classmethod
    def from_span(cls, span):
        return cls(
            phase=span.phase.value,
            started_at=span.started_at.timestamp(),
            completed_at=(span.completed_at.timestamp() if span.completed_at else None),
            duration=span.duration,
            constraint_spans=tuple(
                ConstraintInfo.from_span(c) for c in span.constraint_spans
            ),
            status=span.status.name if span.status else None,
        )

    @classmethod
    def from_stored(cls, phase):
        """The entry of one stored phase. A batch from an older winslow has no
        constraint spans. A field that this winslow does not know is dropped
        (see BatchRecord.from_stored)."""
        known = {field.name for field in fields(cls)}
        spans = tuple(ConstraintInfo(**c) for c in phase.get("constraint_spans", ()))
        own = {name: value for name, value in phase.items() if name in known}
        return cls(**{**own, "constraint_spans": spans})


def _as_tuples(value):
    """The value with each list as a tuple, at every depth."""
    return (
        tuple(_as_tuples(item) for item in value)
        if isinstance(value, (list, tuple))
        else value
    )


@dataclass(frozen=True)
class RecordDetail:
    """The full capture of one execution record: its TaskInfo, its phase
    timeline, and its transient and cache snapshots (see ExecutionRecord).
    The snapshot dicts key by the phase name."""

    info: TaskInfo
    phases: tuple[PhaseInfo, ...]
    transient_snapshots: dict
    cache_snapshots: dict[str, tuple[CacheReadSnapshot, ...]]  # by phase name

    @classmethod
    def from_record(cls, record):
        return cls(
            info=record.info,
            phases=tuple(PhaseInfo.from_span(span) for span in record.phases),
            transient_snapshots={
                phase.value: snapshot
                for phase, snapshot in record.transient_snapshots.items()
            },
            cache_snapshots={
                phase.value: tuple(snapshots)
                for phase, snapshots in record.cache_snapshots.items()
            },
        )

    @classmethod
    def from_stored(cls, detail, source):
        """The detail of a stored record (see stored_details). JSON holds each
        tuple as a list, so the tuples are built again. The stored form has no
        source, so the caller gives the tree of the current class, or None."""
        info = detail["info"]
        refs = ("dependencies", "premier_dependencies", "terminal_dependencies")
        plain = ("groups", "attributes", "docs", "transients")
        return cls(
            info=TaskInfo(
                **{
                    **info,
                    **{
                        name: tuple(TaskRef(**ref) for ref in info[name])
                        for name in refs
                    },
                    **{name: _as_tuples(info[name]) for name in plain},
                    "source": source,
                }
            ),
            phases=tuple(PhaseInfo.from_stored(phase) for phase in detail["phases"]),
            transient_snapshots=detail["transient_snapshots"],
            cache_snapshots={
                phase: tuple(
                    CacheReadSnapshot(
                        **{**read, "encoding": SnapshotEncoding(read["encoding"])}
                    )
                    for read in reads
                )
                for phase, reads in detail["cache_snapshots"].items()
            },
        )


# --- the cache cards and value views -------------------------------------------


def _entry_value_preview(cache, entry_name):
    from winslow.cache import StorageRecord
    from winslow.protection import MASKED, is_protected
    from winslow.util import safe_repr

    record = cache.peek(entry_name)
    if not isinstance(record, StorageRecord):
        return None
    return MASKED if is_protected(cache, entry_name) else safe_repr(record.value)


@dataclass(frozen=True)
class CacheInfo:
    """One cache: identity, storage, the declared entry names, and the current
    value preview of each written entry (see unobservable for the error form)."""

    name: str
    scope: str
    docstring: str | None
    storage: str
    entries: tuple[str, ...]
    info: tuple[CacheEntryInfo, ...]
    values: dict[str, str | None]  # {entry name: safe_repr preview}
    error: str | None = None

    @classmethod
    def _entry_names(cls, cache):
        from winslow.cache import declared_entries

        return tuple(declared_entries(type(cache)))

    @classmethod
    def from_cache(cls, cache):
        infos = tuple(cache.inspect())
        return cls(
            name=cache.get_name(),
            scope=cache.scope,
            docstring=type(cache).__doc__,
            storage=cache.describe_storage(),
            entries=cls._entry_names(cache),
            info=infos,
            values={
                info.entry_name: _entry_value_preview(cache, info.entry_name)
                for info in infos
                if info.state in PREVIEWABLE_STATES
            },
        )

    @classmethod
    def unobservable(cls, cache, error):
        """The info of a cache whose inspect or peek raised. The declarations
        stand, and the states and the values stay empty."""
        return cls(
            name=cache.get_name(),
            scope=cache.scope,
            docstring=type(cache).__doc__,
            storage=cache.describe_storage(),
            entries=cls._entry_names(cache),
            info=(),
            values={},
            error=error,
        )


@dataclass(frozen=True)
class CachesPayload:
    """Every cache of one session, in name order."""

    caches: tuple[CacheInfo, ...]

    @classmethod
    def from_workflow(cls, workflow):
        """One card per cache. A cache whose storage raises answers an
        unobservable card, so one broken storage cannot hide the others."""

        def card(cache):
            try:
                return CacheInfo.from_cache(cache)
            except Exception as exc:
                workflow.logger.debug(
                    f"The caches read cannot observe '{cache.get_name()}'.",
                    exc_info=True,
                )
                return CacheInfo.unobservable(cache, str(exc))

        return cls(caches=tuple(card(cache) for cache in workflow.caches()))


@dataclass(frozen=True)
class CacheValueView:
    """The rendered form of one cache entry value, built server-side. The
    live modal and a wire client thus render the same text the history path
    already serves (see CacheReadSnapshot). encoding and rendered stay None
    for a cold or a computing entry."""

    cache_name: str
    entry_name: str
    state: str
    encoding: str | None
    rendered: str | None
    summary: str | None
    written_at: float | None
    error: CacheEntryError | None

    @classmethod
    def from_entry(cls, cache, entry_name):
        from winslow.cache import MISSING, render_entry

        info = next(i for i in cache.inspect() if i.entry_name == entry_name)
        record = cache.peek(entry_name)
        if record is MISSING:
            return cls._unrendered(cache, entry_name, EntryState.COLD, info.error)
        if record is EntryState.COMPUTING:
            return cls._unrendered(cache, entry_name, EntryState.COMPUTING, info.error)
        rendered, summary, encoding = render_entry(cache, entry_name, record.value)
        return cls(
            cache_name=cache.get_name(),
            entry_name=entry_name,
            state=info.state.value,
            encoding=encoding.value,
            rendered=rendered,
            summary=summary,
            written_at=record.written_at,
            error=info.error,
        )

    @classmethod
    def _unrendered(cls, cache, entry_name, state, error):
        """The view of an entry with no value to render: cold, or a loader
        runs right now."""
        return cls(
            cache_name=cache.get_name(),
            entry_name=entry_name,
            state=state.value,
            encoding=None,
            rendered=None,
            summary=None,
            written_at=None,
            error=error,
        )


# --- the session parameters and manifests --------------------------------------


@dataclass(frozen=True)
class SessionParams:
    """settings_snapshot plus the resolved workflow_config values of one
    session (see WorkflowParams, the local modal with the same content)."""

    settings: dict
    workflow_config: dict

    @classmethod
    def from_workflow(cls, workflow):
        return cls(
            settings=workflow.settings_snapshot,
            workflow_config={
                name: workflow.config_meta[name].format_value(
                    getattr(workflow.workflow_config, name, None)
                )
                for name in workflow.config_option_names
            },
        )


@dataclass(frozen=True)
class ManifestInfo:
    """One restorable session manifest (see SessionManifest)."""

    session_id: str
    workflow_class: str
    orchestrator_overrides: dict | None
    workflow_values: dict | None
    # The scope name of the permissions on the workflow, or None for a class
    # this process does not collect (see Workflow.permission_scope).
    permission_scope: str | None

    @classmethod
    def from_manifest(cls, manifest, permission_scope):
        return cls(
            session_id=manifest.session_id,
            workflow_class=manifest.workflow_class,
            orchestrator_overrides=manifest.orchestrator_overrides,
            workflow_values=manifest.workflow_values,
            permission_scope=permission_scope,
        )


@dataclass(frozen=True)
class HostStats:
    """The resources of the host that runs the sessions: memory in bytes, the
    cpu load over the previous window (see HostStatsSampler), the hostname
    and the user. The user is None on a served host (see LocalAppClient)."""

    hostname: str
    user: str | None
    cpu_percent: float
    memory_used: int
    memory_total: int
    memory_percent: float

    @classmethod
    def sample(cls, cpu_percent, user):
        import socket

        import psutil

        memory = psutil.virtual_memory()
        return cls(
            hostname=socket.gethostname(),
            user=user,
            cpu_percent=cpu_percent,
            memory_used=memory.used,
            memory_total=memory.total,
            memory_percent=memory.percent,
        )


# --- the server environment -----------------------------------------------------------


@dataclass(frozen=True)
class EnvInfo:
    """The service name and the environment name of the process that runs
    the sessions, and the header color, a CSS color (see
    winslow.conf.defaults.ENV_COLORS)."""

    service: str
    name: str
    color: str


# --- the form descriptors -------------------------------------------------------


@dataclass(frozen=True)
class OptionInfo:
    """One ConfigOption as form metadata. Defaults travel as formatted
    strings: right for a form, accepted for an agent (see serve-spec 6.1).
    initial names the value a form should prefill. It is the live parsed
    value when the caller passes one, an orchestrator override already
    parsed from the CLI, and the declared default otherwise."""

    name: str
    help: str | None
    default: str | None
    initial: str | None
    required: bool
    choices: tuple[str, ...] | None
    multiselect: bool
    type: str | None
    identifier: bool
    depends_on: tuple[str, ...]
    action: str | None
    const: object
    # The initial value of a multiselect option, one string per selected
    # choice. The joined `initial` string cannot split a choice that holds a
    # comma, so a form preselects from this field.
    initial_selection: tuple[str, ...] | None = None

    @classmethod
    def from_option(cls, name, option, current=None):
        initial = option.default if current is None else current
        return cls(
            name=name,
            help=option.help_text,
            default=option.format_value(option.default),
            initial=option.format_value(initial),
            initial_selection=(
                tuple(str(value) for value in initial)
                if option.multiselect and initial is not None
                else None
            ),
            required=option.required,
            choices=(
                tuple(str(choice) for choice in option.choices)
                if option.choices
                else None
            ),
            multiselect=option.multiselect,
            type=option.type.__name__ if option.type else None,
            identifier=option.identifier,
            depends_on=tuple(option.depends_on),
            action=option.action,
            const=option.const,
        )


@dataclass(frozen=True)
class WorkflowDescriptor:
    """One collected workflow and the options its start form shows.
    auto_init marks a workflow the dashboard starts without a form (see
    Workflow.auto_init)."""

    workflow: str
    options: tuple[OptionInfo, ...]
    # The scope name of the permissions on this workflow (see Workflow.permission_scope).
    permission_scope: str
    auto_init: bool = False
    # The nearest listed workflow whose directory holds this one, None at the top level.
    parent: Optional[str] = None


def _parent_names(workflow_classes):
    """The parent of each workflow name: the listed workflow with the deepest
    directory that holds the directory of the workflow (see the nested
    workflows in docs/workflows.md)."""
    directories = {
        name: Path(kls.get_module_directory()) for name, kls in workflow_classes.items()
    }

    def parent_of(directory):
        enclosing = [
            (len(other.parts), name)
            for name, other in directories.items()
            if other != directory and directory.is_relative_to(other)
        ]
        return max(enclosing)[1] if enclosing else None

    return {name: parent_of(directory) for name, directory in directories.items()}


@dataclass(frozen=True)
class Descriptors:
    """The parameter context of one process: a descriptor per collected
    workflow (the `values` of create_session), plus the orchestrator options
    the start form shows (the `overrides`). A workflow's initial values come
    from the same CLI-supplied args that prefill the local start form (see
    Orchestrator.collect_workflow_args). A workflow the orchestrator config
    excludes from the local selector is excluded here too."""

    workflows: tuple[WorkflowDescriptor, ...]
    overrides: tuple[OptionInfo, ...]

    @classmethod
    def from_orchestrator(cls, orchestrator):
        workflow_args = orchestrator.collect_workflow_args()
        registry = orchestrator.workflow_registry
        listed = {
            name: registry[name]
            for name in registry.names
            if registry[name].should_be_initialized(orchestrator.orchestrator_config)
        }
        parents = _parent_names(listed)
        workflows = []
        for name, workflow_kls in listed.items():
            parsed = workflow_args.get(workflow_kls)
            workflows.append(
                WorkflowDescriptor(
                    workflow=name,
                    auto_init=workflow_kls.auto_init,
                    permission_scope=workflow_kls.get_permission_scope(),
                    parent=parents[name],
                    options=tuple(
                        OptionInfo.from_option(
                            option_name,
                            option,
                            current=getattr(parsed, option_name, None),
                        )
                        for option_name, option in workflow_kls.config_meta.items()
                        if option.show_on_ui
                    ),
                )
            )
        overrides = tuple(
            OptionInfo.from_option(
                option_name,
                option,
                current=getattr(orchestrator.orchestrator_config, option_name, None),
            )
            for option_name, option in orchestrator.config_meta.items()
            if option.show_on_ui
        )
        return cls(workflows=tuple(workflows), overrides=overrides)


# --- the port event lanes with no bus event class -------------------------------


@dataclass(frozen=True)
class CacheUpdatedEvent:
    """The repaint trigger of one cache. The port synthesizes it from the
    CacheListener callbacks (see winslow.client.local) or from cache_updated
    frames."""

    cache_name: str


@dataclass(frozen=True)
class SessionLogEvent:
    """One line of the session log lane: the workflow logger stream (init,
    eligibility, cache lines). LogLineEvent stays task-scoped."""

    line: str


@dataclass(frozen=True)
class TaskLogEvent:
    """One live line of a task log subscription (see
    SessionClient.subscribe_task_log)."""

    task_key: str
    line: str


@dataclass(frozen=True)
class ConnectionEvent:
    """The connection state of the wire transport: connected is False on a
    drop and True once the reconnect lands. code is the close code the server
    sent with a drop, or None when the socket died without one (see
    winslow.protocol.closes). Only the wire transport emits it (see
    AppClient.subscribe_connection)."""

    connected: bool
    code: int | None = None
