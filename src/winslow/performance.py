"""The queries and the results of the performance history: the times and the
errors of the stored batches (see StateStore.load_performance_tasks)."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class BatchOrder(StrEnum):
    """The value that sorts the batches of a task."""

    CREATED_AT = "created_at"
    CHECK = "check_seconds"
    RUN = "run_seconds"
    FULL = "full_seconds"
    ERROR_RATE = "error_rate"


@dataclass(frozen=True)
class BatchFilter:
    """The batches of one workflow. parameters selects the sessions with
    exactly these workflow parameters, and None selects every session. since
    and until bound the creation time of the batch, and both are included."""

    workflow: str
    parameters: dict | None = None
    since: datetime | None = None
    until: datetime | None = None


@dataclass(frozen=True)
class BatchPage:
    """One page of the batches of a task. A batch without a value for the
    order comes last in both directions."""

    order: BatchOrder = BatchOrder.CREATED_AT
    descending: bool = True
    limit: int = 50
    offset: int = 0


@dataclass(frozen=True)
class WorkflowHistory:
    """One workflow with stored batches, and the distinct parameters of its
    sessions."""

    workflow: str
    parameters: tuple[dict, ...]


@dataclass(frozen=True, kw_only=True)
class Performance:
    """The times and the errors of a set of task executions. check_seconds is
    the median of every check, run_seconds the median of every run.
    full_seconds is the median of the phase total of each execution. An
    execution is an error when one of its phases raised. The error rate is
    errors out of attempts: the executions with a phase, without dry runs."""

    executions: int
    check_seconds: float | None
    run_seconds: float | None
    full_seconds: float | None
    attempts: int
    errors: int
    error_rate: float | None


@dataclass(frozen=True, kw_only=True)
class TaskPerformance(Performance):
    """The performance of one task over the batches of a filter. index is its
    place in the run order of the newest batch that holds it."""

    task: str
    index: int
    batches: int


@dataclass(frozen=True, kw_only=True)
class BatchPerformance(Performance):
    """The performance of one task in one batch."""

    batch_uuid: str
    created_at: datetime
    parameters: dict
    code_version: str | None
    action: str
    dry_run: bool
    force_run: bool
    force_success: bool


@dataclass(frozen=True)
class TaskBatches:
    """One page of batches. total counts the batches of every page."""

    total: int
    batches: tuple[BatchPerformance, ...]


@dataclass(frozen=True)
class ConstraintTiming:
    name: str
    result: str
    started_at: datetime
    seconds: float


@dataclass(frozen=True)
class PhaseTiming:
    phase: str
    status: str | None
    started_at: datetime
    seconds: float | None
    constraints: tuple[ConstraintTiming, ...] = ()


@dataclass(frozen=True)
class ExecutionTiming:
    key: str
    label: str
    parameters: dict
    status: str
    message: str
    phases: tuple[PhaseTiming, ...] = ()


@dataclass(frozen=True)
class UsualTime:
    """The median time of one constraint of a phase, or of the whole phase
    when constraint is None. The samples come from every stored batch of the
    same workflow and parameters."""

    phase: str
    constraint: str | None
    samples: int
    seconds: float


@dataclass(frozen=True)
class TaskSteps:
    """What one task did in one batch: the phases and the constraints of each
    execution, and the usual time of each."""

    workflow: str
    batch_uuid: str
    task: str
    executions: tuple[ExecutionTiming, ...] = field(default=())
    usual: tuple[UsualTime, ...] = field(default=())
