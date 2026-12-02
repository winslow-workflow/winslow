"""The state of one producer with one reviewer.

The state follows from the last file of the reviewer for the producer and from
the fingerprint of the producer now. It names the party that acts next::

      PASSED      nobody: the reviewer passed the work as it stands
      REVIEW      the reviewer: it did not read the work as it stands
      FIX         the producer: the reviewer failed the work as it stands
      DECLINED    a person: the producer set actioned and left the work as it was
      LIMIT       a person: the reviews of the producer reached the limit
"""

from dataclasses import dataclass
from enum import Enum


class ReviewState(Enum):
    PASSED = "passed"
    REVIEW = "review"
    FIX = "fix"
    DECLINED = "declined"
    LIMIT = "limit"


@dataclass(frozen=True)
class Review:
    """The state of one producer with one reviewer. reviewer and producer are
    identity keys. failures holds the open failures: the failures of the last
    file, when it has the fingerprint of the work as it stands."""

    reviewer: str
    producer: str
    state: ReviewState
    failures: list


def review_state(file, fingerprint, at_limit):
    """Return the ReviewState. file is the last ReviewFile of the reviewer for
    the producer, or None. fingerprint is the fingerprint of the producer now.
    at_limit is a callable. It is called only for work that did not pass."""
    if file is None or file.fingerprint != fingerprint:
        return ReviewState.LIMIT if at_limit() else ReviewState.REVIEW
    if not file.failures:
        return ReviewState.PASSED
    if at_limit():
        return ReviewState.LIMIT
    return ReviewState.DECLINED if file.actioned else ReviewState.FIX


def open_failures(file, fingerprint):
    """Return the failures of the file when it has the fingerprint of the
    work as it stands, else an empty list."""
    is_read = file is not None and file.fingerprint == fingerprint
    return file.failures if is_read else []
