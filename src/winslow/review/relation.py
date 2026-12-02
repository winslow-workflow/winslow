"""How the graph and the reads use the reviews: the relation between the tasks,
the startup checks, and the review files of a task for a client."""

from winslow.exceptions import MisconfigurationError
from winslow.model import ProducerReview, ReviewerFiles, ReviewFiles

from .mixins import Producer, Reviewer


def is_review_task(task):
    return isinstance(task, (Producer, Reviewer))


def link_reviews(tasks):
    """Record the reviews on the tasks: the producers of each eligible reviewer,
    and the reviewers of each producer. The graph calls this with the tasks in
    pipeline order, after it sorts the dependencies, so both are in that order."""
    reviewers = [t for t in tasks if isinstance(t, Reviewer) and t._check_eligibility()]
    for reviewer in reviewers:
        reviewer.reviewed_tasks = tuple(
            dep
            for dep in reviewer.dependent_tasks
            if isinstance(dep, Producer) and reviewer.should_review(dep)
        )
    for producer in tasks:
        if isinstance(producer, Producer):
            producer.reviewers = tuple(
                r for r in reviewers if producer in r.reviewed_tasks
            )


def check_reviews(tasks):
    """Raise MisconfigurationError when a review task is declared wrong. The
    graph calls this after it resolves the dependencies. Only the eligible tasks
    count, and each class is checked once."""
    eligible = [t for t in tasks if is_review_task(t) and t._check_eligibility()]
    for task_class in dict.fromkeys(type(task) for task in eligible):
        _check_declaration(task_class)
    for task in eligible:
        if isinstance(task, Reviewer):
            _check_reviews_a_producer(task)


def review_files(task):
    """Return the ReviewFiles of the task, with absolute paths, for an agent that
    writes the review files by hand."""
    if isinstance(task, Reviewer):
        folder = task.review_folder
        reviewer = ReviewerFiles(
            folder=str(folder.path.resolve()),
            next_round=folder.last_round + 1,
            fingerprints=task.get_fingerprints(),
        )
        return ReviewFiles(reviewer=reviewer, producer=None)
    if isinstance(task, Producer):
        producer = {r.identity_key: _producer_review(task, r) for r in task.reviewers}
        return ReviewFiles(reviewer=None, producer=producer)
    return ReviewFiles(reviewer=None, producer=None)


def _check_declaration(task_class):
    name = task_class.__name__
    is_producer = issubclass(task_class, Producer)
    if is_producer and issubclass(task_class, Reviewer):
        raise MisconfigurationError(
            f"{name} is both a Producer and a Reviewer - a task is one of the two. "
            f"Split it into two tasks."
        )
    mixin = Producer if is_producer else Reviewer
    if task_class._evaluate_check is not mixin._evaluate_check:
        raise MisconfigurationError(
            f"{name} declares {mixin.__name__} after Task, so the reviews do not "
            f"set its status - declare the mixin first: "
            f"class {name}({mixin.__name__}, Task)."
        )
    if task_class.check_ttl is not None:
        raise MisconfigurationError(
            f"{name} is a review task and sets check_ttl = {task_class.check_ttl} - "
            f"remove it. A review task answers from its review files on each check."
        )
    if is_producer and task_class.review_fingerprint is Producer.review_fingerprint:
        raise MisconfigurationError(
            f"{name} is a Producer and does not define review_fingerprint - add "
            f"the method, and return a text that changes when the work changes, for "
            f"example: return fingerprint(path_of_the_work)."
        )
    if is_producer and task_class.is_premier:
        raise MisconfigurationError(
            f"{name} is a premier Producer - every task depends on a premier task, so "
            f"every reviewer would review it. Remove premier, or the Producer mixin."
        )


def _check_reviews_a_producer(reviewer):
    declared = reviewer._declared_dependency_classes
    if not any(issubclass(task_class, Producer) for task_class in declared):
        raise MisconfigurationError(
            f"{type(reviewer).__name__} is a Reviewer, and none of its dependencies is "
            f"a Producer - add the Producer mixin to the task it reviews."
        )


def _producer_review(producer, reviewer):
    file = reviewer.review_folder.last_file(producer.identity_key)
    return ProducerReview(
        round=file.round if file else None,
        path=str(file.path.resolve()) if file else None,
        state=reviewer._review_of(producer, producer._fingerprint()).state.value,
    )
