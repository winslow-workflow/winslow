"""The state of one producer with one reviewer.

The state follows from the last file of the reviewer for the producer, from
the fingerprint of the producer now, and from the typed changes of the work
(see Edge). It names the party that acts next::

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
    identity keys. failures holds the open failures (see open_failures).
    carried is True when the state is PASSED through typed changes of the
    work after the review (see carried_from)."""

    reviewer: str
    producer: str
    state: ReviewState
    failures: list
    carried: bool = False


@dataclass(frozen=True)
class Edge:
    """A typed change of the work of one producer, which a reviewer made in a
    round. author is the identity key of the reviewer. before is the
    fingerprint that the round read, and after is the fingerprint after the
    change. accepted is False when the producer refuses the change (see
    Producer.accepts_change)."""

    author: str
    round: int
    types: frozenset
    before: str
    after: str
    accepted: bool


def wakes(edge, reviewer_key, content_types):
    """Return True when the edge asks the reviewer for a new review. An edge
    that the producer refuses counts as an untyped change. content_types is
    None or a set of types."""
    if not edge.accepted:
        return True
    if edge.author == reviewer_key:
        return False
    return content_types is None or bool(edge.types & content_types)


def carried_from(edges, reviewer_key, content_types, start):
    """Return the frozenset of fingerprints reachable from start through the
    edges that do not wake the reviewer, start included. A revert gives a
    cycle, and the visited set ends the search."""
    quiet = [edge for edge in edges if not wakes(edge, reviewer_key, content_types)]
    reached = frozenset((start,))
    while True:
        grown = reached | {edge.after for edge in quiet if edge.before in reached}
        if grown == reached:
            return reached
        reached = grown


def current_of(file):
    """Return the fingerprint that the failures of the file stand for. A file
    whose changes is a non-empty list of texts, and that has after, binds its
    failures to after. Any other file binds them to fingerprint."""
    return file.after if file.records_change else file.fingerprint


def review_state(file, fingerprint, at_limit, carried):
    """Return (ReviewState, carried). file is the last ReviewFile of the
    reviewer for the producer, or None. fingerprint is the fingerprint of the
    producer now. at_limit is a callable. It is called only for work that did
    not pass. carried is the frozenset that carried_from returns for the
    file, or an empty set when file is None.

    Failures are bound to the work after the change of the reviewer, and do
    not carry over. A passed file carries over to each fingerprint of
    carried. A refused or undeclared change of the reviewer itself is not in
    carried, so it asks the reviewer again."""
    if file is None:
        is_read = False
    elif file.failures:
        is_read = fingerprint == current_of(file)
    else:
        is_read = fingerprint in carried
    if not is_read:
        return (ReviewState.LIMIT if at_limit() else ReviewState.REVIEW), False
    if not file.failures:
        return ReviewState.PASSED, fingerprint != file.fingerprint
    if at_limit():
        return ReviewState.LIMIT, False
    return (ReviewState.DECLINED if file.actioned else ReviewState.FIX), False


def open_failures(file, fingerprint):
    """Return the failures of the file when they stand for the work as it
    stands (see current_of), else an empty list."""
    is_read = file is not None and current_of(file) == fingerprint
    return file.failures if is_read else []
