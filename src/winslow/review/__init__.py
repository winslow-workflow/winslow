"""Reviews: reviewer tasks review the work of producer tasks.

A reviewer depends on the producers that it reviews, so the graph stays
acyclic. A producer can have several reviewers, and a reviewer several
producers. Each reviewer has a folder under REVIEWS_DIR, named by its identity
key, with a folder for each round and a file for each producer in it. A
producer sets ``actioned`` only in its own files, so no two producers write the
same file.

- files: the folders, the rounds and the files on disk
- mixins: Reviewer and Producer
- relation: the relation between the tasks, the startup checks, the reads
"""

from .files import ReviewFile, ReviewFolder
from .mixins import Producer, Reviewer
from .relation import check_reviews, is_review_task, link_reviews, review_files

__all__ = [
    "Producer",
    "Reviewer",
    "ReviewFile",
    "ReviewFolder",
    "check_reviews",
    "is_review_task",
    "link_reviews",
    "review_files",
]
