"""How the graph and the reads use the reviews: the relation between the tasks,
the startup checks, and the review files of a task for a client."""

from winslow.util import to_tuple
from winslow.exceptions import MisconfigurationError, error_text
from winslow.model import (
    ProducerReview,
    ReviewEdge,
    ReviewerFiles,
    ReviewFiles,
    ReviewPair,
)

from .mixins import Producer, Reviewer, _Reads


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
            _check_content_types(task)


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
        fingerprint, reads = task._fingerprint(), _Reads()
        producer = {
            r.identity_key: _producer_review(task, r, fingerprint, reads)
            for r in task.reviewers
        }
        return ReviewFiles(reviewer=None, producer=producer)
    return ReviewFiles(reviewer=None, producer=None)


def review_states(tasks, states=None, producer=None, reviewer=None):
    """Return the ReviewPair of each producer of tasks with each of its
    reviewers. tasks is in pipeline order, and so is the result. producer and
    reviewer are None or a task, and each keeps only the pairs of that task.
    states is None or a set of ReviewState values.

    A pair with an error has no state, so it passes states. A caller that
    asks for one state thus still sees each pair that the read cannot read."""
    reads = _Reads()
    kept = (
        (task, [r for r in task.reviewers if reviewer is None or r is reviewer])
        for task in tasks
        if isinstance(task, Producer) and (producer is None or task is producer)
    )
    pairs = (
        pair
        for task, reviewers in kept
        # A producer with no reviewer left is not asked for its fingerprint.
        if reviewers
        for pair in _pairs_of(task, reviewers, reads)
    )
    return tuple(
        pair
        for pair in pairs
        if states is None or pair.state is None or pair.state in states
    )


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
    content_types = task_class.content_types
    if is_producer and not _are_type_names(content_types):
        raise MisconfigurationError(
            f"{name} sets content_types = {content_types!r} - write one name or a "
            f'sequence of non-empty names, for example content_types = ("fact", "wording").'
        )
    if not is_producer and not (
        content_types is None or _are_type_names(content_types)
    ):
        raise MisconfigurationError(
            f"{name} sets content_types = {content_types!r} - write None to review "
            f'every change, or one name or a sequence of non-empty names, for example "fact".'
        )
    if not is_producer and not isinstance(task_class.reviews_own_changes, bool):
        raise MisconfigurationError(
            f"{name} sets reviews_own_changes = {task_class.reviews_own_changes!r} - "
            f"write True to review its own changes again, or False, the default."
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


def _are_type_names(value):
    """True for an empty value, one non-empty name, or a sequence of non-empty
    names: the forms that groups takes."""
    return not value or all(isinstance(item, str) and item for item in to_tuple(value))


def _check_content_types(reviewer):
    """Raise when the reviewer reviews a type that no producer of it declares.
    The graph links the reviews later, so the producers come from
    should_review, as in link_reviews."""
    if reviewer.get_content_types() is None:
        return
    producers = [
        dep
        for dep in reviewer.dependent_tasks
        if isinstance(dep, Producer) and reviewer.should_review(dep)
    ]
    declared = sorted({name for dep in producers for name in dep.get_content_types()})
    unknown = sorted(reviewer.get_content_types() - set(declared))
    if unknown:
        raise MisconfigurationError(
            f"{type(reviewer).__name__} sets content_types = {reviewer.content_types!r}, "
            f"and no producer that it reviews declares {unknown} in content_types - "
            f"the producers declare {declared}. Add the types to content_types of a "
            f"producer, or remove them from content_types."
        )


def _attempt(read):
    """Return (value, None) of the call, or (None, error text) when it raises.
    The code of a workflow and the files of a person are behind each call, and
    a fault of one pair must not hide the other pairs from the caller."""
    try:
        return read(), None
    except Exception as exc:
        return None, error_text(exc)


def _pairs_of(producer, reviewers, reads):
    """Return the ReviewPair of the producer with each of the reviewers. One
    fingerprint serves all of them, as in Producer._reviews."""
    fingerprint, error = _attempt(producer._fingerprint)
    return tuple(
        _unread_pair(producer, reviewer, error)
        if error
        else _pair(producer, reviewer, fingerprint, reads)
        for reviewer in reviewers
    )


def _pair(producer, reviewer, fingerprint, reads):
    read, read_error = _attempt(lambda: _read(producer, reviewer, fingerprint, reads))
    if read_error:
        return _unread_pair(producer, reviewer, read_error)
    # A gate counts the rounds only for work that did not pass. The count
    # reads each file of the reviewer, so it can fail where the state is good.
    used, count_error = _attempt(lambda: reviewer._review_count(producer, reads))
    limit, limit_error = _attempt(reviewer.get_max_reviews)
    return ReviewPair(
        producer=producer.identity_key,
        reviewer=reviewer.identity_key,
        used=used,
        limit=limit,
        error="; ".join(filter(None, (count_error, limit_error))) or None,
        **read,
    )


def _read(producer, reviewer, fingerprint, reads):
    """Return the fields of a ReviewPair that the last file of the reviewer for
    the producer gives. One read of the file gives all of them."""
    file, review = reviewer._file_and_review(producer, fingerprint, reads)
    return {
        "state": review.state.value,
        "actioned": bool(review.failures) and file.actioned,
        "path": str(file.path.resolve()) if file else None,
        "failures": tuple(review.failures),
    }


def _unread_pair(producer, reviewer, error):
    limit, limit_error = _attempt(reviewer.get_max_reviews)
    return ReviewPair(
        producer=producer.identity_key,
        reviewer=reviewer.identity_key,
        state=None,
        actioned=False,
        used=None,
        limit=limit,
        path=None,
        # The read of the state asks for the limit too, so a faulty getter
        # gives one reason two times.
        error="; ".join(dict.fromkeys(filter(None, (error, limit_error)))),
    )


def _producer_review(producer, reviewer, fingerprint, reads):
    file, review = reviewer._file_and_review(producer, fingerprint, reads)
    return ProducerReview(
        round=file.round if file else None,
        path=str(file.path.resolve()) if file else None,
        state=review.state.value,
        edges=tuple(
            ReviewEdge(
                author=edge.author,
                round=edge.round,
                types=tuple(sorted(edge.types)),
                before=edge.before,
                after=edge.after,
                accepted=edge.accepted,
            )
            for edge in reads.edges_of(producer)
            if edge.author == reviewer.identity_key
        ),
    )
