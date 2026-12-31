"""The timing of the constraints in one phase. The hook of the task counts as its
last constraint.

The runner opens a recorder for each phase (see ExecutionRecord.track_phase).
The task makes each call through timed_constraint. A call with no open recorder is
not timed, such as a gate that the UI reads outside a batch.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from winslow.exceptions import TaskSignal


class ConstraintResult(StrEnum):
    PASSED = "passed"
    # The constraint returned a false value, or gave a rejection or a task signal.
    REJECTED = "rejected"
    # The constraint raised any other exception.
    ERRORED = "errored"


@dataclass(frozen=True)
class ConstraintSpan:
    """One constraint of a phase. The name is its class name, or the name of the
    hook of the task, for example can_run."""

    name: str
    started_at: datetime
    completed_at: datetime
    result: ConstraintResult

    @property
    def duration(self) -> float:
        return (self.completed_at - self.started_at).total_seconds()

    @classmethod
    def from_stored(cls, span):
        """The span of one stored constraint (see winslow.model.stored_outcomes)."""
        return cls(
            name=span["name"],
            started_at=datetime.fromtimestamp(span["started_at"]),
            completed_at=datetime.fromtimestamp(span["completed_at"]),
            result=ConstraintResult(span["result"]),
        )


# The list that receives the spans of the current phase. A ContextVar and not a
# field of the constraint: one constraint instance serves a batch and a UI read
# at the same time, and their spans must stay apart.
_recorder: ContextVar[list | None] = ContextVar("constraint_recorder", default=None)


@contextmanager
def recording_constraint_spans():
    """Collect the constraint spans of the block in the list that it yields."""
    spans = []
    token = _recorder.set(spans)
    try:
        yield spans
    finally:
        _recorder.reset(token)


def timed_constraint(name, call):
    """Return the result of the call, and record its time and its result. An
    exception of the call goes to the caller unchanged."""
    spans = _recorder.get()
    if spans is None:
        return call()
    started_at, result = datetime.now(), ConstraintResult.ERRORED
    try:
        value = call()
        result = ConstraintResult.PASSED if value else ConstraintResult.REJECTED
        return value
    except TaskSignal:
        result = ConstraintResult.REJECTED
        raise
    finally:
        spans.append(ConstraintSpan(name, started_at, datetime.now(), result))
