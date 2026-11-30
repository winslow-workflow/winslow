"""The two sides of a review: Reviewer and Producer.

A reviewer reviews its dependencies that are producers. The mixins read and
write the review files. They add no gate and no check: each task writes its own
can_check and check from these methods, so every status shows in its own code.
"""

from pathlib import Path

from winslow.conf import settings
from winslow.exceptions import MisconfigurationError, ReviewCycleError, json_data

from .files import ReviewFolder, is_count


class Reviewer:
    """The mixin of a reviewer task. Declare it before Task:
    ``class CheckFacts(Reviewer, Task)``."""

    max_reviews = 3
    # The producers that this reviewer reviews, in pipeline order. The graph
    # sets it after it sorts the tasks (see link_reviews).
    reviewed_tasks = ()

    def get_max_reviews(self):
        """Return the limit: the rounds in which this reviewer can find failures
        in one producer before a person resolves them."""
        return self.max_reviews

    def reviews(self, task):
        """Return True when this reviewer reviews the producer task. Override it
        to depend on a producer without reviewing it."""
        return True

    def get_reviewed_keys(self):
        return tuple(task.identity_key for task in self.reviewed_tasks)

    @property
    def review_folder(self):
        """The folder of this reviewer: REVIEWS_DIR, then the identity of the
        workflow, then the identity key of the reviewer."""
        namespace = self.workflow_config.cache_namespace
        return ReviewFolder(Path(settings.REVIEWS_DIR) / namespace / self.identity_key)

    def get_current_review_count(self):
        return self.review_folder.last_round

    def files_of(self, task):
        return self.review_folder.files(task.identity_key)

    def last_file_of(self, task):
        return self.review_folder.last_file(task.identity_key)

    def pending_file(self, task):
        """Return the last file of the producer when it is pending, else None."""
        file = self.last_file_of(task)
        return file if file is not None and file.pending else None

    def at_limit(self, task):
        """Return True when the rounds with failures for the producer reach the
        limit."""
        failing = [file for file in self.files_of(task) if file.failures]
        return len(failing) >= self.get_max_reviews()

    def pending_failures(self):
        """Return {producer key: failures} of each pending producer."""
        return {
            task.identity_key: file.failures for task, file in self._pending_files()
        }

    def limit_reached(self):
        """Return True when a pending producer is at the limit."""
        return any(self.at_limit(task) for task, _ in self._pending_files())

    def pending_elsewhere(self):
        """Return the keys of the producers that are pending with another
        reviewer, as a list."""
        return [
            task.identity_key
            for task in self.reviewed_tasks
            if self._pending_with_other_reviewers(task)
        ]

    def actioned_counts(self):
        """Return {producer key: actioned count}. Read it when a review starts,
        and pass it to write_review."""
        return {
            task.identity_key: task.actioned_count() for task in self.reviewed_tasks
        }

    def review_is_wanted(self):
        """Return True when no producer is pending, here or with another
        reviewer, and a new round is wanted: there is no round, a producer has
        no file in the last round, its actioned count differs from the seen
        value of its file, or its file was actioned."""
        if self.pending_failures() or self.pending_elsewhere():
            return False
        last_round = self.review_folder.last_round
        if not last_round:
            return True
        self._warn_on_stray_files(last_round)
        return any(self._is_out_of_date(task) for task in self.reviewed_tasks)

    def write_review(self, failures, seen):
        """Write the next round and return its folder. failures maps a producer
        key to its failures; a producer that is left out passes. seen is the
        result of actioned_counts() when the review started."""
        keys = self.get_reviewed_keys()
        self._check_failure_keys(failures, keys)
        self._check_seen(seen, keys)
        data_by_key = {
            key: {
                "failures": self._checked_failures(key, failures.get(key, [])),
                "actioned": False,
                "seen": seen[key],
            }
            for key in keys
        }
        return self.review_folder.write_round(data_by_key)

    def _pending_files(self):
        """Return (producer, file) for each pending producer."""
        files = [(task, self.pending_file(task)) for task in self.reviewed_tasks]
        return [(task, file) for task, file in files if file is not None]

    def _pending_with_other_reviewers(self, task):
        others = [reviewer for reviewer in task.reviewers if reviewer is not self]
        return any(other.pending_file(task) is not None for other in others)

    def _is_out_of_date(self, task):
        file = self.last_file_of(task)
        if file is None or file.counts_as_actioned:
            return True
        return task.actioned_count() != file.seen

    def _warn_on_stray_files(self, number):
        for file in self.review_folder.stray_files(number, self.get_reviewed_keys()):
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
                f"review - use the keys of get_reviewed_keys(): {list(keys)}."
            )

    def _check_seen(self, seen, keys):
        if set(seen) != set(keys) or not all(
            is_count(count) for count in seen.values()
        ):
            raise ReviewCycleError(
                f"{self}: write_review takes seen as a whole number of 0 or more for "
                f"each of {list(keys)}, got {seen!r} - pass the result of "
                f"actioned_counts(), read when the review started."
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


class Producer:
    """The mixin of a task that reviewers review. Declare it before Task:
    ``class WriteChapter(Producer, Task)``. A reviewer reviews it when it
    depends on it."""

    # The reviewers of this producer, in pipeline order. The graph sets it
    # after it sorts the tasks (see link_reviews).
    reviewers = ()

    def get_reviewer_keys(self):
        return tuple(reviewer.identity_key for reviewer in self.reviewers)

    def actioned_count(self):
        """Return the number of files of this producer that have failures and
        are actioned, in all rounds of all its reviewers."""
        files = [
            file for reviewer in self.reviewers for file in reviewer.files_of(self)
        ]
        return sum(file.counts_as_actioned for file in files)

    def review_failures(self):
        """Return {reviewer key: failures} of each reviewer that this producer
        is pending with."""
        pending = self._pending_files(self.reviewers)
        return {reviewer.identity_key: file.failures for reviewer, file in pending}

    def failures_at_limit(self):
        """Return the part of review_failures() at the limit of its reviewer."""
        pending = self._pending_files(self.reviewers)
        return {
            reviewer.identity_key: file.failures
            for reviewer, file in pending
            if reviewer.at_limit(self)
        }

    def mark_actioned(self, reviewer_key=None):
        """Set actioned in the pending files of this producer, after its work
        changed: in the file of the named reviewer, or in each pending file
        below the limit. Return the paths."""
        reviewers = self._reviewers_named(reviewer_key)
        pending = self._pending_files(reviewers)
        if not pending:
            names = [reviewer.identity_key for reviewer in reviewers]
            raise ReviewCycleError(
                f"{self}: mark_actioned found no pending file - the reviewers {names} "
                f"have no open failures for it."
            )
        actionable = [file for reviewer, file in pending if not reviewer.at_limit(self)]
        if not actionable:
            paths = [str(file.path) for _, file in pending]
            raise ReviewCycleError(
                f"{self}: the failures in {paths} reached the limit of their "
                f"reviewer - a person resolves them outside the workflow."
            )
        for file in actionable:
            file.mark_actioned()
        return [file.path for file in actionable]

    def _pending_files(self, reviewers):
        """Return (reviewer, file) for each reviewer this producer is pending
        with."""
        files = [(reviewer, reviewer.pending_file(self)) for reviewer in reviewers]
        return [(reviewer, file) for reviewer, file in files if file is not None]

    def _reviewers_named(self, reviewer_key):
        if reviewer_key is None:
            return self.reviewers
        named = [r for r in self.reviewers if r.identity_key == reviewer_key]
        if not named:
            raise ReviewCycleError(
                f"{self}: {reviewer_key!r} is not a reviewer of this task - use one "
                f"of get_reviewer_keys(): {list(self.get_reviewer_keys())}."
            )
        return named
