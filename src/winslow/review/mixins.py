"""The two sides of a review: Reviewer and Producer.

A reviewer reviews its dependencies that are producers. Each producer has one
state with each of its reviewers (see ReviewState). The mixins read the states
in the gate and in the check of the task, and set its status from them. A task
adds its own can_check and check as usual.
"""

from pathlib import Path

from winslow.conf import settings
from winslow.constraints import ConstraintType
from winslow.exceptions import MisconfigurationError, ReviewCycleError, json_data

from .files import ReviewFolder
from .state import Review, ReviewState, open_failures, review_state


class Reviewer:
    """The mixin of a reviewer task. Declare it before Task:
    ``class CheckFacts(Reviewer, Task)``."""

    max_reviews = 5
    # The producers that this reviewer reviews, in pipeline order. The graph
    # sets it after it sorts the tasks (see link_reviews).
    reviewed_tasks = ()

    def get_max_reviews(self):
        """Return the limit: the reviews of one producer by this reviewer before
        a person decides (see _review_count)."""
        return self.max_reviews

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

    def write_review(self, failures, fingerprints):
        """Write the next round and return its folder. failures maps a producer
        key to its failures; a producer that is left out passes. fingerprints
        is the result of get_fingerprints() when the review started."""
        keys = self._reviewed_keys()
        self._check_failure_keys(failures, keys)
        self._check_fingerprints(fingerprints, keys)
        data_by_key = {
            key: {
                "failures": self._checked_failures(key, failures.get(key, [])),
                "actioned": False,
                "fingerprint": fingerprints[key],
            }
            for key in keys
        }
        return self.review_folder.write_round(data_by_key)

    def _evaluate_can_check(self):
        reviews = [review for task in self.reviewed_tasks for review in task._reviews()]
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
            task.identity_key
            for task in self.reviewed_tasks
            if self._review_of(task, task._fingerprint()).state is ReviewState.REVIEW
        ]
        if to_review:
            _ask_for_work(
                self, "the work is not reviewed as it stands", {"tasks": to_review}
            )
        # A reviewer with no check and no success constraint has no condition
        # of its own.
        constraints = self._constraint_instances[ConstraintType.SUCCESS]
        return not (self._check_overridden or constraints) or super()._evaluate_check()

    def _review_of(self, task, fingerprint):
        """Return the Review of the producer task with this reviewer. fingerprint
        is the fingerprint of the producer now."""
        file = self.review_folder.last_file(task.identity_key)
        state = review_state(file, fingerprint, lambda: self._at_limit(task))
        failures = open_failures(file, fingerprint)
        return Review(self.identity_key, task.identity_key, state, failures)

    def _reviewed_keys(self):
        return tuple(task.identity_key for task in self.reviewed_tasks)

    def _at_limit(self, task):
        return self._review_count(task) >= self.get_max_reviews()

    def _review_count(self, task):
        """Return the number of rounds that reviewed the producer (see
        _reviewed_by_round)."""
        return sum(task.identity_key in keys for keys in self._reviewed_by_round())

    def _reviewed_by_round(self):
        """Return the keys of the producers that each round reviewed, as a list
        of sets in round order. A round reviewed the producers whose file does
        not repeat the file before it (see ReviewFile.repeats). A round in
        which every file repeats reviewed all its producers. A reviewer that
        writes rounds without a reason therefore reaches the limit."""
        files = {key: self.review_folder.files(key) for key in self._reviewed_keys()}
        present = {key: {file.round for file in files[key]} for key in files}
        fresh = {
            key: {
                file.round
                for before, file in zip([None, *files[key]], files[key])
                if not file.repeats(before)
            }
            for key in files
        }
        return [
            {key for key in files if number in fresh[key]}
            or {key for key in files if number in present[key]}
            for number in self.review_folder.round_numbers()
        ]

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

    def review_fingerprint(self):
        """Return a text that changes when the work of this producer changes.
        Each producer class defines it, for example with fingerprint(path). A
        reviewer whose last file holds another value reviews again."""
        raise NotImplementedError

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

    def _reviews(self):
        """Return the Review of this producer with each of its reviewers."""
        fingerprint = self._fingerprint()
        return [reviewer._review_of(self, fingerprint) for reviewer in self.reviewers]

    def _fingerprint(self):
        """Return review_fingerprint(), and raise when it is not text."""
        value = self.review_fingerprint()
        if not isinstance(value, str):
            raise ReviewCycleError(
                f"{self}: review_fingerprint() returned {value!r}, which is not "
                f"text - return a str, for example fingerprint(path)."
            )
        return value
