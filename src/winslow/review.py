"""The review cycle: a producer task makes work, and a reviewer task reviews it.

The reviewer depends on the producer. The cycle lives in review files, so the
graph stays acyclic. A piece of work has one review folder. The folder holds
``review-1.yaml``, ``review-2.yaml`` and so on::

      failures:            # a list of mappings, empty when the review passed
        - claim: "040.7"
          says: "The quote gives the date, not who commanded."
      actioned: true       # the producer sets it after it changed the work

The reviewer writes each file. The producer only sets ``actioned`` on the last
file. Each task reads the files in its own gate and check, so each status stays
the answer of the check of that task. The mixin adds no gate and no check.
"""

import os
import re
import stat
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import yaml

from winslow.exceptions import (
    MisconfigurationError,
    ReviewCycleError,
    signal_context,
)


class ReviewRole(Enum):
    PRODUCER = "producer"
    REVIEWER = "reviewer"


# Only a file with this name is a review. The number has no leading zero, so
# two names cannot give the same number.
_REVIEW_NAME = re.compile(r"review-([1-9][0-9]*)\.yaml")
_TIMESTAMP_TAG = "tag:yaml.org,2002:timestamp"


class _ReviewLoader(yaml.SafeLoader):
    """The safe loader without the implicit timestamp type and without aliases.
    A date in a review stays text. An alias can expand a small file into a very
    large value, so the loader refuses it."""

    yaml_implicit_resolvers = {
        first: [resolver for resolver in resolvers if resolver[0] != _TIMESTAMP_TAG]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise yaml.composer.ComposerError(
                None, None, "a review file holds no alias", self.peek_event().start_mark
            )
        return super().compose_node(parent, index)


@dataclass(frozen=True)
class Review:
    """One review file, read and checked. data is the whole mapping of the
    file, so a rewrite keeps the keys that the cycle does not use."""

    path: Path
    number: int
    failures: list
    actioned: bool
    data: dict


def review_numbers(folder):
    """Return the numbers of the review files in the folder, in ascending order.
    The result is empty when the folder does not exist."""
    folder = Path(folder)
    if not folder.exists():
        return ()
    if not folder.is_dir():
        raise ReviewCycleError(
            f"The review folder {folder} is a file - point review_path at a folder, "
            f"or remove the file."
        )
    try:
        names = [entry.name for entry in folder.iterdir() if entry.is_file()]
    except OSError as exc:
        raise ReviewCycleError(
            f"The review folder {folder} is unreadable ({exc}) - give the workflow "
            f"read access to it."
        ) from exc
    return tuple(
        sorted(
            int(match.group(1))
            for name in names
            if (match := _REVIEW_NAME.fullmatch(name))
        )
    )


def _review_file(folder, number):
    return Path(folder) / f"review-{number}.yaml"


def read_review(path, number):
    """Read one review file and check its form."""
    try:
        data = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=_ReviewLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ReviewCycleError(
            f"The review file {path} is unreadable ({exc}) - fix the file or "
            f"remove it. A review holds a mapping with a failures list, for "
            f"example 'failures: []'."
        ) from exc
    problem = _form_problem(data)
    if problem:
        raise ReviewCycleError(
            f"The review file {path} {problem} - a review holds a mapping with a "
            f"failures list of mappings and an optional boolean actioned, for "
            f"example 'failures: []'."
        )
    return Review(
        path=Path(path),
        number=number,
        failures=_json_failures(path, data["failures"]),
        actioned=data.get("actioned", False),
        data=data,
    )


def _json_failures(path, failures):
    """Return a JSON copy of the failures. A gate passes them on as the
    context of a task signal, so the file holds JSON data only (see
    signal_context)."""
    try:
        return signal_context({"failures": failures})["failures"]
    except MisconfigurationError as exc:
        raise ReviewCycleError(
            f"The review file {path} holds a failure that is not JSON data: {exc} "
            f'Quote the value in the file, for example claim: "040".'
        ) from None


def _form_problem(data):
    """Return the reason why the data is not a review, or None."""
    if data is None:
        return "is empty"
    if not isinstance(data, dict):
        return f"holds a {type(data).__name__}, not a mapping"
    if not isinstance(data.get("failures"), list):
        return "has no failures list"
    if not all(isinstance(failure, dict) for failure in data["failures"]):
        return "has a failure that is not a mapping"
    if not isinstance(data.get("actioned", False), bool):
        return f"has actioned: {data['actioned']!r}, which is not true or false"
    return None


def _write_atomic(path, data):
    """Write the data to a temporary file in the folder, then move it into
    place. A reader thus sees the old file or the new file, and never a part
    of one. The temporary name does not match a review name.

    A new file gets the mode that the umask gives, and a rewrite keeps the
    mode of the file it replaces."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            yaml.safe_dump(data, stream, sort_keys=False, allow_unicode=True)
        if path.exists():
            os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


class ReviewCycle:
    """The mixin of a producer task and of a reviewer task. Declare it before
    Task: ``class WriteClaims(ReviewCycle, Task)``.

    The mixin reads and writes the review files. The tasks write their own
    gates and checks. Winslow treats a review cycle task in three ways: a batch
    that names a reviewer also takes its producers, a run batch always checks a
    review cycle task, and a review cycle task has no check TTL."""

    review_role = None
    # The review folder, relative to the project root of the workflow.
    review_path = None
    max_reviews = 3

    def get_review_path(self):
        """Return the review folder. Override this in a task with parameters,
        so each instance has its own folder."""
        return self.review_path

    def get_max_reviews(self):
        return self.max_reviews

    def review_folder(self):
        """Return the review folder as a path. A relative folder starts at the
        project root of the workflow, or at the current directory when the
        task has no root."""
        root = getattr(self, "root_dir", None)
        path = Path(self.get_review_path())
        return Path(root) / path if root is not None else path

    def get_current_review_count(self):
        """Return the highest number of a review file, or 0 when there is none.
        A gap in the numbers changes nothing."""
        return max(review_numbers(self.review_folder()), default=0)

    def last_review(self):
        """Return the last review file, or None when there is none."""
        count = self.get_current_review_count()
        if not count:
            return None
        return read_review(_review_file(self.review_folder(), count), count)

    def get_failures(self):
        """Return the failures of the last review. The result is empty when there
        is no review or the producer actioned the last one."""
        review = self.last_review()
        if review is None or review.actioned:
            return []
        return review.failures

    def review_is_wanted(self):
        """For the reviewer: true when there is no review, or the producer
        actioned the last one."""
        review = self.last_review()
        return review is None or review.actioned

    def write_review(self, failures):
        """For the reviewer: write the next review file with the failures. An
        empty list is a review that passed. Return the path of the file."""
        self._require_role(ReviewRole.REVIEWER, "write_review")
        failures = list(failures)
        if not all(isinstance(failure, dict) for failure in failures):
            raise ReviewCycleError(
                f"{self}: write_review takes a list of mappings, for example "
                f"[{{'claim': '040.7', 'says': 'the reason'}}]."
            )
        path = _review_file(self.review_folder(), self.get_current_review_count() + 1)
        _write_atomic(path, {"failures": failures, "actioned": False})
        return path

    def mark_actioned(self):
        """For the producer: set actioned on the last review, after the work
        changed. Return the path of the file."""
        self._require_role(ReviewRole.PRODUCER, "mark_actioned")
        review = self.last_review()
        if review is None:
            raise ReviewCycleError(
                f"{self}: mark_actioned found no review in {self.review_folder()} "
                f"- the reviewer writes the first review."
            )
        if not review.failures:
            raise ReviewCycleError(
                f"{self}: the last review {review.path} has no failures, so there "
                f"is nothing to action."
            )
        if review.number >= self.get_max_reviews():
            raise ReviewCycleError(
                f"{self}: review {review.number} reached the limit of "
                f"{self.get_max_reviews()} reviews - a person resolves the "
                f"failures in {review.path} outside the workflow."
            )
        _write_atomic(review.path, {**review.data, "actioned": True})
        return review.path

    def _require_role(self, role, method):
        if self.review_role is not role:
            raise ReviewCycleError(
                f"{self}: {method} is for the {role.value} of a review cycle, and "
                f"this task has review_role {self.review_role}."
            )


def is_review_cycle(task):
    return isinstance(task, ReviewCycle)


def producers_of(task):
    """Return the producers of a reviewer: each dependency of the task with the
    producer role. The result is empty for a task that is not a reviewer."""
    if not is_review_cycle(task) or task.review_role is not ReviewRole.REVIEWER:
        return ()
    return tuple(
        dep
        for dep in task.dependent_tasks
        if is_review_cycle(dep) and dep.review_role is ReviewRole.PRODUCER
    )


def check_review_cycles(tasks):
    """Raise MisconfigurationError when a review cycle task is declared wrong.
    The graph calls this after it resolves the dependencies. Each task is
    checked alone first, so the check of a pair reads two valid folders."""
    cycle_tasks = [task for task in tasks if is_review_cycle(task)]
    for task in cycle_tasks:
        _check_declaration(task)
    for task in cycle_tasks:
        _check_producer_folders(task)


def _check_declaration(task):
    name = type(task).__name__
    if not isinstance(task.review_role, ReviewRole):
        raise MisconfigurationError(
            f"{name} is a ReviewCycle task with review_role "
            f"{task.review_role!r} - set review_role = ReviewRole.PRODUCER or "
            f"ReviewRole.REVIEWER."
        )
    if type(task).check_ttl is not None:
        raise MisconfigurationError(
            f"{name} is a ReviewCycle task and sets check_ttl = "
            f"{type(task).check_ttl} - remove it. A review cycle task answers "
            f"from its review files on each check, so it has no check TTL."
        )
    if task.get_review_path() is None:
        raise MisconfigurationError(
            f"{name} is a ReviewCycle task with no review folder - set "
            f"review_path, or override get_review_path."
        )


def _check_producer_folders(task):
    folder = task.review_folder().resolve()
    for producer in producers_of(task):
        producer_folder = producer.review_folder().resolve()
        if producer_folder != folder:
            raise MisconfigurationError(
                f"{type(task).__name__}: the reviewer {task} reads the reviews in "
                f"{folder}, and its producer {producer} reads them in "
                f"{producer_folder} - give both tasks the same review folder in "
                f"get_review_path."
            )
