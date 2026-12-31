"""The two sides of a review: Reviewer and Producer.

A reviewer reviews its dependencies that are producers. Each producer has one
state with each of its reviewers (see ReviewState). The mixins read the states
in the gate and in the check of the task, and set its status from them. A task
adds its own can_check and check as usual.
"""

import functools
import operator
import threading
from pathlib import Path

from winslow.conf import settings
from winslow.constraints import ConstraintType
from winslow.util import to_tuple
from winslow.exceptions import MisconfigurationError, ReviewCycleError, json_data

from .files import ReviewFolder, producer_edges
from .state import Review, ReviewState, carried_from, open_failures, review_state

# The answers of accepts_change, for each (workflow identity, producer key,
# types, before, after). A producer is asked once for each change in one
# process. A lock for each key holds a miss until its answer is in the cache,
# so two producers do not wait for each other.
_ACCEPTED = {}
_ACCEPTED_LOCKS = {}
_ACCEPTED_LOCKS_LOCK = threading.Lock()


class _Reads:
    """The reads of one evaluation of the reviews. Each read runs one time for
    each task: edges_of(producer) gives the edges of the producer (see
    Producer._edges), and rounds_of(reviewer) gives the producers that each
    round counts toward the limit (see Reviewer._counted_by_round)."""

    def __init__(self):
        self.edges_of = functools.cache(operator.methodcaller("_edges"))
        self.rounds_of = functools.cache(self._read_rounds)

    def _read_rounds(self, reviewer):
        return reviewer._counted_by_round(self.edges_of)


class Reviewer:
    """The mixin of a reviewer task. Declare it before Task:
    ``class CheckFacts(Reviewer, Task)``."""

    max_reviews = 5
    # Self review cycles can cause unnecessary loops. Enable it only when a
    # task explicitly needs this behavior.
    reviews_own_changes = False
    # The types of change that ask this reviewer for a new review. None asks
    # it for each change. An untyped change asks each reviewer.
    content_types = None
    # The producers that this reviewer reviews, in pipeline order. The graph
    # sets it after it sorts the tasks (see link_reviews).
    reviewed_tasks = ()

    def get_max_reviews(self):
        """Return the limit: the counted rounds of one producer by this reviewer
        before a person decides. A round counts when it found failures in the
        producer, or changed the producer, or had no reason (see _review_count).
        A passed round of a changed producer does not count."""
        return self.max_reviews

    def get_reviews_own_changes(self):
        return self.reviews_own_changes

    @classmethod
    def get_content_types(cls):
        """Return None when this reviewer reviews every change, else the frozenset
        of the content types that it reviews. content_types takes one name or a
        sequence of names, like groups."""
        return None if cls.content_types is None else _type_names(cls.content_types)

    def should_review(self, task):
        """Return True when this reviewer reviews the producer task. Override it
        to depend on a producer without reviewing it."""
        return True

    @property
    def review_folder(self):
        """The folder of this reviewer: REVIEWS_DIR, then the identity of the
        workflow, then the identity key of the reviewer."""
        namespace = self.workflow_config.cache_namespace
        return ReviewFolder(Path(settings.REVIEWS_DIR) / namespace / self.identity_key)

    def get_fingerprints(self):
        """Return {producer key: fingerprint}. Read it when a review starts,
        and pass it to write_review."""
        return {task.identity_key: task._fingerprint() for task in self.reviewed_tasks}

    def write_review(self, failures, fingerprints, changes=None):
        """Write the next round and return its folder. failures maps a producer
        key to its failures; a producer that is left out passes. fingerprints
        is the result of get_fingerprints() when the review started. changes
        maps a producer key to the types of the change of its work that this
        reviewer made in the review, and an empty list declares a change with
        no type. The file of such a producer also holds the fingerprint after
        the change, read now."""
        keys = self._reviewed_keys()
        changes = changes or {}
        self._check_failure_keys(failures, keys)
        self._check_fingerprints(fingerprints, keys)
        self._check_changes(changes, keys)
        tasks = {task.identity_key: task for task in self.reviewed_tasks}
        # Only a key of changes writes after. The fingerprint now does not
        # show which party changed the work, and a wrong after passes work
        # that no reviewer read.
        data_by_key = {
            key: {
                "failures": self._checked_failures(key, failures.get(key, [])),
                "actioned": False,
                "fingerprint": fingerprints[key],
                **({"changes": list(changes[key])} if changes.get(key) else {}),
                **({"after": tasks[key]._fingerprint()} if key in changes else {}),
            }
            for key in keys
        }
        return self.review_folder.write_round(data_by_key)

    def review_states(self):
        """Return the Review of each producer that this reviewer reviews."""
        reads = _Reads()
        return [
            self._review_of(task, task._fingerprint(), reads)
            for task in self.reviewed_tasks
        ]

    def _evaluate_can_check(self):
        reads = _Reads()
        reviews = [
            review for task in self.reviewed_tasks for review in task._reviews(reads)
        ]
        at_limit = [
            review.producer
            for review in reviews
            if review.reviewer == self.identity_key
            and review.state is ReviewState.LIMIT
        ]
        self.block_if(at_limit, "the limit is reached", context={"tasks": at_limit})
        # A producer with open failures changes next, or a person decides on
        # it. Each of its reviewers waits.
        failed = list(dict.fromkeys(r.producer for r in reviews if r.failures))
        self.block_if(failed, "a producer has open failures", context={"tasks": failed})
        return super()._evaluate_can_check()

    def _evaluate_check(self):
        self._warn_on_stray_files()
        to_review = [
            review.producer
            for review in self.review_states()
            if review.state is ReviewState.REVIEW
        ]
        if to_review:
            _ask_for_work(
                self, "the work is not reviewed as it stands", {"tasks": to_review}
            )
        # A reviewer with no check and no success constraint has no condition
        # of its own.
        constraints = self._constraint_instances[ConstraintType.SUCCESS]
        return not (self._check_overridden or constraints) or super()._evaluate_check()

    def _review_of(self, task, fingerprint, reads):
        """Return the Review of the producer task with this reviewer. fingerprint
        is the fingerprint of the producer now. reads holds the reads of the
        evaluation (see _Reads)."""
        return self._file_and_review(task, fingerprint, reads)[1]

    def _file_and_review(self, task, fingerprint, reads):
        """Return the last file of this reviewer for the producer task, or
        None, and the Review that follows from it. A read that serves the file
        with its state takes both from here, so a round that arrives during
        the read cannot give the file of one round and the state of another."""
        file = self.review_folder.last_file(task.identity_key)
        # Only a passed file of another fingerprint needs the edges.
        needs_edges = file and not file.failures and file.fingerprint != fingerprint
        carried = (
            self._carried(reads.edges_of(task), file.fingerprint)
            if needs_edges
            else frozenset((file.fingerprint,) if file else ())
        )
        state, is_carried = review_state(
            file, fingerprint, functools.partial(self._at_limit, task, reads), carried
        )
        failures = open_failures(file, fingerprint)
        return file, Review(
            self.identity_key, task.identity_key, state, failures, is_carried
        )

    def _carried(self, edges, start):
        return carried_from(
            edges,
            self.identity_key,
            self.get_content_types(),
            start,
            self.get_reviews_own_changes(),
        )

    def _reviewed_keys(self):
        return tuple(task.identity_key for task in self.reviewed_tasks)

    def _at_limit(self, task, reads):
        return self._review_count(task, reads) >= self.get_max_reviews()

    def _review_count(self, task, reads=None):
        """Return the number of rounds that count toward the limit for the
        producer (see _counted_by_round)."""
        rounds = (reads or _Reads()).rounds_of(self)
        return sum(task.identity_key in keys for keys in rounds)

    def _counted_by_round(self, edges_of):
        """Return the keys of the producers that each round counts toward the
        limit, as a list of sets in round order. The limit stops a loop of
        failures and fixes, so a round counts a producer when its file has
        failures or records a change of this reviewer (see
        ReviewFile.records_change). A passed file of a changed producer does
        not count: the change came from outside the review.

        A file that does not repeat the file before it gives the round a reason
        (see ReviewFile.repeats). A file that holds a fingerprint that the file
        before it carries over to repeats it. A round in which every file
        repeats has no reason, and counts all its producers. A reviewer that
        writes rounds without a reason therefore reaches the limit. edges_of
        returns the edges of a producer (see _Reads)."""
        rounds = self.review_folder.rounds()
        tasks = {task.identity_key: task for task in self.reviewed_tasks}
        files = {key: self._files_of(key, rounds) for key in tasks}
        present = {key: {file.round for file in files[key]} for key in files}
        fresh = {
            key: {
                file.round
                for before, file in zip([None, *files[key]], files[key])
                if not self._repeats(
                    file, before, functools.partial(edges_of, tasks[key])
                )
            }
            for key in files
        }
        counted = {
            key: {
                file.round
                for file in files[key]
                if file.failures or file.records_change
            }
            for key in files
        }
        return [
            {key for key in files if number in counted[key]}
            if any(number in fresh[key] for key in files)
            else {key for key in files if number in present[key]}
            for number in sorted(rounds)
        ]

    def _files_of(self, key, rounds):
        """Return the files of the producer in all rounds. The file of the last
        round comes from last_file, which reads an edited file again."""
        files = self.review_folder.files(key, rounds)
        is_last = bool(files) and files[-1].round == max(rounds)
        last = [self.review_folder.last_file(key, rounds)] if is_last else []
        return files[: len(files) - len(last)] + last

    def _repeats(self, file, before, edges):
        """Return True when the file repeats the file before it. edges is a
        callable. Only two passed files with two fingerprints need the edges."""
        needs_edges = (
            before is not None
            and not before.failures
            and not file.failures
            and file.fingerprint != before.fingerprint
        )
        carried = (
            self._carried(edges(), before.fingerprint) if needs_edges else frozenset()
        )
        return file.repeats(before, carried)

    def _warn_on_stray_files(self):
        folder = self.review_folder
        for file in folder.stray_files(folder.last_round, self._reviewed_keys()):
            self.logger.warning(
                f"{self}: {file.path} has failures but names no producer of this "
                f"reviewer, so Winslow ignores it - a producer was renamed, or its "
                f"identity key changed."
            )

    def _check_failure_keys(self, failures, keys):
        unknown = sorted(set(failures) - set(keys))
        if unknown:
            raise ReviewCycleError(
                f"{self}: write_review names {unknown}, which this reviewer does not "
                f"review - use the keys of get_fingerprints(): {list(keys)}."
            )

    def _check_fingerprints(self, fingerprints, keys):
        if set(fingerprints) != set(keys) or not all(
            isinstance(value, str) for value in fingerprints.values()
        ):
            raise ReviewCycleError(
                f"{self}: write_review takes a fingerprint as text for each of "
                f"{list(keys)}, got {fingerprints!r} - pass the result of "
                f"get_fingerprints(), read when the review started."
            )

    def _checked_failures(self, key, failures):
        is_list = isinstance(failures, (list, tuple))
        if not is_list or not all(isinstance(failure, dict) for failure in failures):
            raise ReviewCycleError(
                f"{self}: write_review takes a list of mappings for {key}, for "
                f"example [{{'says': 'the reason'}}]."
            )
        try:
            return json_data(list(failures), f"failures[{key!r}]")
        except MisconfigurationError as exc:
            raise ReviewCycleError(f"{self}: {exc}") from None

    def _check_changes(self, changes, keys):
        unknown = sorted(set(changes) - set(keys))
        if unknown:
            raise ReviewCycleError(
                f"{self}: write_review names {unknown} in changes, which this "
                f"reviewer does not review - use the keys of get_fingerprints(): "
                f"{list(keys)}."
            )
        tasks = {task.identity_key: task for task in self.reviewed_tasks}
        for key, types in changes.items():
            declared = tasks[key].get_content_types()
            is_list = isinstance(types, (list, tuple)) and all(
                isinstance(name, str) for name in types
            )
            undeclared = sorted(set(types) - set(declared)) if is_list else None
            if not is_list or undeclared:
                raise ReviewCycleError(
                    f"{self}: write_review takes a list of content types for {key}, "
                    f"got {types!r} - use the types that "
                    f"{type(tasks[key]).__name__} declares in content_types: "
                    f"{sorted(declared)}, or an empty list for a change with no type."
                )


def _type_names(value):
    """Return the names of content_types as a frozenset. One name and a sequence
    of names both give a set, as get_groups does for groups."""
    return frozenset(to_tuple(value)) if value else frozenset()


def _ask_for_work(task, message, context):
    """Signal that the task must act. A task with no run asks for work outside
    Winslow, with ACTION_REQUIRED. A task with a run fails its check, so
    Winslow runs it."""
    signal = task.require_action if task.is_noop else task.fail
    signal(message, context=context)


# The states in which a person decides on the open failures of a producer, each
# with the message of the block.
_PERSON_DECIDES = {
    ReviewState.LIMIT: "a reviewer reached its limit",
    ReviewState.DECLINED: "actioned, but the work is the version that failed",
}


class Producer:
    """The mixin of a task that reviewers review. Declare it before Task:
    ``class WriteChapter(Producer, Task)``. A reviewer reviews it when it
    depends on it."""

    # The reviewers of this producer, in pipeline order. The graph sets it
    # after it sorts the tasks (see link_reviews).
    reviewers = ()
    # The types that a change of the work of this producer can have (see
    # Reviewer.content_types). An empty tuple makes each change untyped.
    content_types = ()

    @classmethod
    def get_content_types(cls):
        """Return the frozenset of the content types of the work of this
        producer. content_types takes one name or a sequence of names, like
        groups."""
        return _type_names(cls.content_types)

    def review_fingerprint(self):
        """Return a text that changes when the work of this producer changes.
        Each producer class defines it, for example with fingerprint(path). A
        reviewer whose last file holds another value reviews again."""
        raise NotImplementedError

    def accepts_change(self, types, before, after):
        """Return True when a change of these types, from fingerprint before to
        fingerprint after, may carry a review over. types is empty for a
        change with no type. The default returns True. Override it to compare
        the work at the two fingerprints, for example with a snapshot that
        review_fingerprint() keeps for each fingerprint."""
        return True

    def review_states(self):
        """Return the Review of this producer with each of its reviewers."""
        return self._reviews()

    def get_review_failures(self):
        """Return {reviewer key: failures} of each reviewer that failed the
        work of this producer as it stands."""
        return {r.reviewer: r.failures for r in self._reviews() if r.failures}

    def _evaluate_can_check(self):
        reviews = self._reviews()
        for state, message in _PERSON_DECIDES.items():
            failures = {
                review.reviewer: review.failures
                for review in reviews
                if review.state is state and review.failures
            }
            self.block_if(failures, message, context={"failures": failures})
        return super()._evaluate_can_check()

    def _evaluate_check(self):
        failures = self.get_review_failures()
        if failures:
            _ask_for_work(self, "the reviews have failures", {"failures": failures})
        return super()._evaluate_check()

    def _reviews(self, reads=None):
        """Return the Review of this producer with each of its reviewers.
        reads holds the reads of the evaluation (see _Reads)."""
        fingerprint = self._fingerprint()
        reads = reads or _Reads()
        return [
            reviewer._review_of(self, fingerprint, reads) for reviewer in self.reviewers
        ]

    def _edges(self):
        """Return the edges of this producer, from the folders of its reviewers
        (see producer_edges)."""
        return producer_edges(
            [reviewer.review_folder for reviewer in self.reviewers],
            self.identity_key,
            self._accepts,
            self.get_content_types(),
            self.logger,
        )

    def _accepts(self, types, before, after):
        """Return the cached answer of accepts_change. An exception counts as
        a refusal, so the change asks each reviewer."""
        namespace = self.workflow_config.cache_namespace
        key = (namespace, self.identity_key, types, before, after)
        if key in _ACCEPTED:
            return _ACCEPTED[key]
        with _ACCEPTED_LOCKS_LOCK:
            lock = _ACCEPTED_LOCKS.setdefault(key, threading.Lock())
        with lock:
            if key not in _ACCEPTED:
                _ACCEPTED[key] = self._ask_accepts(types, before, after)
            return _ACCEPTED[key]

    def _ask_accepts(self, types, before, after):
        try:
            return bool(self.accepts_change(types, before, after))
        except Exception:
            self.logger.exception(
                f"{self}: accepts_change raised for the change {sorted(types)} from "
                f"{before} to {after}, so Winslow refuses the change and every "
                f"reviewer reviews it - fix accepts_change."
            )
            return False

    def _fingerprint(self):
        """Return review_fingerprint(), and raise when it is not text."""
        value = self.review_fingerprint()
        if not isinstance(value, str):
            raise ReviewCycleError(
                f"{self}: review_fingerprint() returned {value!r}, which is not "
                f"text - return a str, for example fingerprint(path)."
            )
        return value
