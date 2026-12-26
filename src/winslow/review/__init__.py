"""Reviews: reviewer tasks review the work of producer tasks.

A reviewer depends on the producers that it reviews, so the graph stays
acyclic. A producer can have several reviewers, and a reviewer several
producers. Each reviewer has a folder under REVIEWS_DIR, named by its identity
key, with a folder for each round and a file for each producer in it.

- files: the folders, the rounds and the files on disk
- fingerprint: the digest of the work of a producer
- state: the state of one producer with one reviewer, and the declared changes
- mixins: Reviewer and Producer
- relation: the relation between the tasks, the startup checks, the reads
"""

from .files import ReviewFile, ReviewFolder, producer_edges, review_passed
from .fingerprint import fingerprint
from .mixins import Producer, Reviewer
from .relation import (
    check_reviews,
    is_review_task,
    link_reviews,
    review_files,
    review_states,
)
from .state import Edge, Review, ReviewState, carried_from

__all__ = [
    "Edge",
    "Producer",
    "Review",
    "ReviewState",
    "Reviewer",
    "ReviewFile",
    "ReviewFolder",
    "carried_from",
    "check_reviews",
    "fingerprint",
    "is_review_task",
    "link_reviews",
    "producer_edges",
    "review_files",
    "review_states",
    "review_passed",
]
