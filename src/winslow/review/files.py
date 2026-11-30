"""The review files on disk: the folder of a reviewer, its rounds, and the file
of each producer in each round.

A round is a folder named ``review-<n>`` with one file for each producer::

      failures:          # a list of mappings, empty when the producer passed
        - says: "chapter 2 kills Mara, chapter 3 has her at the wedding"
      actioned: false    # the producer sets true after it changed its work
      seen: 2            # the actioned count of the producer at the review
"""

import errno
import os
import re
import shutil
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path

import yaml

from winslow.exceptions import MisconfigurationError, ReviewCycleError, json_data

FILE_FORM = (
    "a review file holds a mapping with a failures list of mappings, a boolean "
    "actioned and a whole number seen, for example 'failures: []', "
    "'actioned: false', 'seen: 0'"
)

# Only a folder with this name is a round. The number has no leading zero, so
# two names cannot give the same number.
ROUND_NAME = re.compile(r"review-([1-9][0-9]*)")


def is_count(value):
    """Return True for a whole number of 0 or more. A bool is not a count."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class ReviewLoader(yaml.SafeLoader):
    """The safe loader without the implicit timestamp type and without aliases.
    A date in a review stays text. An alias can expand a small file into a very
    large value, so the loader refuses it."""

    yaml_implicit_resolvers = {
        first: [r for r in resolvers if r[0] != "tag:yaml.org,2002:timestamp"]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            mark = self.peek_event().start_mark
            raise yaml.composer.ComposerError(
                None, None, "a review file holds no alias", mark
            )
        return super().compose_node(parent, index)


@dataclass(frozen=True)
class ReviewFile:
    """The file of one producer in one round, read and checked. data is the
    whole mapping, so a rewrite keeps the keys that Winslow does not use."""

    path: Path
    round: int
    failures: list
    actioned: bool
    seen: int
    data: dict

    @classmethod
    def read(cls, path, number):
        data = _load(path)
        return cls(
            path=Path(path),
            round=number,
            failures=data["failures"],
            actioned=data.get("actioned", False),
            seen=data["seen"],
            data=data,
        )

    @property
    def pending(self):
        """True when the file has failures that the producer did not action."""
        return bool(self.failures) and not self.actioned

    @property
    def counts_as_actioned(self):
        """True when the file adds to the actioned count of its producer."""
        return bool(self.failures) and self.actioned

    def mark_actioned(self):
        _write_atomic(self.path, {**self.data, "actioned": True})


@dataclass(frozen=True)
class ReviewFolder:
    """The folder of one reviewer, with a folder for each round."""

    path: Path

    def round_numbers(self):
        """Return the round numbers in ascending order. The result is empty when
        the folder does not exist."""
        if not self.path.exists():
            return ()
        if not self.path.is_dir():
            raise ReviewCycleError(
                f"The review folder {self.path} is a file - remove the file, so the "
                f"reviewer can use the folder."
            )
        try:
            names = [entry.name for entry in self.path.iterdir() if entry.is_dir()]
        except OSError as exc:
            raise ReviewCycleError(
                f"The review folder {self.path} is unreadable ({exc}) - give the "
                f"workflow read access to it."
            ) from exc
        matches = (ROUND_NAME.fullmatch(name) for name in names)
        return tuple(sorted(int(match[1]) for match in matches if match))

    @property
    def last_round(self):
        """The highest round number, 0 when there is no round."""
        return max(self.round_numbers(), default=0)

    def round_path(self, number):
        return self.path / f"review-{number}"

    def file(self, producer_key, number):
        """Return the file of the producer in the round, or None."""
        path = self.round_path(number) / f"{producer_key}.yaml"
        return ReviewFile.read(path, number) if path.exists() else None

    def files(self, producer_key):
        """Return the files of the producer in all rounds, in round order."""
        files = (self.file(producer_key, number) for number in self.round_numbers())
        return [file for file in files if file is not None]

    def last_file(self, producer_key):
        """Return the file of the producer in the last round, or None."""
        last_round = self.last_round
        return self.file(producer_key, last_round) if last_round else None

    def stray_files(self, number, producer_keys):
        """Return the readable files of the round that belong to no producer of
        producer_keys and have failures."""
        known = {f"{key}.yaml" for key in producer_keys}
        paths = sorted(self.round_path(number).glob("*.yaml"))
        files = (
            _read_or_none(path, number) for path in paths if path.name not in known
        )
        return [file for file in files if file is not None and file.failures]

    def write_round(self, data_by_key):
        """Write the next round, with a file for each producer key, and return
        its folder. The files go into a temporary folder first, which one rename
        moves into place, so a reader sees a whole round or no round. The
        temporary name does not match a round name."""
        number = self.last_round + 1
        temporary = self.path / f".review-{number}.{uuid.uuid4().hex}.tmp"
        try:
            temporary.mkdir(parents=True)
            for key, data in data_by_key.items():
                _dump(temporary / f"{key}.yaml", data)
            # The rename fails when a non-empty folder of that name exists, so of
            # two writers of one round only the first succeeds.
            os.rename(temporary, self.round_path(number))
        except OSError as exc:
            raise ReviewCycleError(_round_write_error(self.path, number, exc)) from exc
        finally:
            shutil.rmtree(temporary, ignore_errors=True)
        return self.round_path(number)


def _load(path):
    """Return the checked data of a review file, as JSON data."""
    try:
        data = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=ReviewLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ReviewCycleError(
            f"The review file {path} is unreadable ({exc}) - fix the file: {FILE_FORM}."
        ) from exc
    problem = _form_problem(data)
    if problem:
        raise ReviewCycleError(f"The review file {path} {problem} - {FILE_FORM}.")
    try:
        return json_data(data, "the file")
    except MisconfigurationError as exc:
        raise ReviewCycleError(
            f"The review file {path} holds a value that is not JSON data: {exc} "
            f'Quote the value in the file, for example claim: "040".'
        ) from None


def _form_problem(data):
    """Return the reason why the data is not a review file, or None."""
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
    if "seen" not in data:
        return (
            "has no seen - write the actioned count of the producer, from the "
            "review_files read or actioned_counts()"
        )
    if not is_count(data["seen"]):
        return f"has seen: {data['seen']!r}, which is not a whole number of 0 or more"
    return None


def _read_or_none(path, number):
    try:
        return ReviewFile.read(path, number)
    except ReviewCycleError:
        return None


def _dump(path, data):
    with open(path, "w", encoding="utf-8") as stream:
        yaml.safe_dump(data, stream, sort_keys=False, allow_unicode=True)


def _write_atomic(path, data):
    """Write the data to a temporary file beside the path, then move it into
    place, so a reader sees the old file or the new file. The rewrite keeps the
    mode of the file. It never makes a round folder again after a person
    removed it."""
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except FileNotFoundError:
        raise ReviewCycleError(
            f"The round folder {path.parent} was removed after it was read - read "
            f"the last round again."
        ) from None
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            yaml.safe_dump(data, stream, sort_keys=False, allow_unicode=True)
        if path.exists():
            os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _round_write_error(folder, number, exc):
    if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
        direction = (
            "another writer wrote it first. Read the last round and review again."
        )
    else:
        direction = (
            "give the workflow write access to the folder, and free space on its disk."
        )
    return f"Round {number} in {folder} was not written ({exc}) - {direction}"
