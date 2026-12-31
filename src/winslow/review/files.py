"""The review files on disk: the folder of a reviewer, its rounds, and the file
of each producer in each round.

A round is a folder named ``review-<n>`` with one file for each producer::

      failures:          # a list of mappings, empty when the producer passed
        - says: "chapter 2 kills Mara, chapter 3 has her at the wedding"
      actioned: false    # the producer sets true when it leaves the work
                         # as it is: a person then decides
      fingerprint: "9c2e41d0"    # of the producer when the review started
      after: "b81f30aa"          # optional: the fingerprint of the producer
                                 # after the change of the work that the
                                 # reviewer made in this round
      changes: [wording]         # optional, with after: the types of that
                                 # change

The reviewer writes each round one time. A producer changes only actioned. A
file with after makes an Edge (see producer_edges).
"""

import errno
import logging
import os
import re
import shutil
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

import yaml

from winslow.exceptions import MisconfigurationError, ReviewCycleError, json_data

from .state import Edge, ReviewState, carried_from, review_state

FILE_FORM = (
    "a review file holds a mapping with a failures list of mappings, a boolean "
    "actioned and a text fingerprint, for example 'failures: []', "
    "'actioned: false', 'fingerprint: \"9c2e41d0\"'. A reviewer that changed "
    "the work adds the text fingerprint after its change, for example "
    "'after: \"b81f30aa\"', and a list of the types of the change where it "
    "has types, for example 'changes: [wording]'"
)

# Only a folder with this name is a round. The number has no leading zero, so
# two names cannot give the same number.
ROUND_NAME = re.compile(r"review-([1-9][0-9]*)")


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
    """The file of one producer in one round, read and checked."""

    path: Path
    round: int
    failures: list
    actioned: bool
    fingerprint: str
    # The types of the change of the work in this round, as written in the
    # file, and the fingerprint after the change. Each is None when the file
    # does not hold it. producer_edges checks the types.
    changes: object = None
    after: str | None = None

    @classmethod
    def read(cls, path, number):
        data = _load(path)
        return cls(
            path=Path(path),
            round=number,
            failures=data["failures"],
            actioned=data.get("actioned", False),
            fingerprint=data["fingerprint"],
            changes=data.get("changes"),
            after=data.get("after"),
        )

    @property
    def records_change(self):
        """True when the file declares a change of the reviewer. The failures
        of the file then stand for the work after the change (see current_of)."""
        return self.after is not None and (
            self.changes is None or _is_type_list(self.changes)
        )

    def repeats(self, before, carried=frozenset()):
        """True when this file repeats the file before it of the same producer.
        Neither file has failures, and this file holds the fingerprint of the
        file before it, or a fingerprint of carried. carried is the result of
        carried_from for the file before it."""
        return (
            before is not None
            and not self.failures
            and not before.failures
            and (self.fingerprint == before.fingerprint or self.fingerprint in carried)
        )


@dataclass(frozen=True)
class Unreadable:
    """A file of the index that Winslow cannot read. Each access reads it
    again, so a person can repair it."""

    path: Path
    round: int

    def read(self):
        """Return the ReviewFile, or raise ReviewCycleError."""
        return ReviewFile.read(self.path, self.round)


@dataclass(frozen=True)
class IndexedRound:
    """One round in the index of a folder. stamp is the inode and the
    modification time of the round folder: a new file in the folder, or a
    later folder with the same name, gives another stamp. files maps a
    producer key to its ReviewFile, or to an Unreadable. file_stamps maps a
    producer key to the modification time and the size of its file."""

    stamp: tuple
    files: dict
    file_stamps: dict


# The index of each review folder, keyed by its absolute path: a mapping of
# round number to IndexedRound. The index parses a round again only when its
# stamp changes. A replacement of the mapping is the only change, under the
# lock. The parse runs outside the lock.
_INDEX = {}
_INDEX_LOCK = threading.Lock()


@dataclass(frozen=True)
class ReviewFolder:
    """The folder of one reviewer, with a folder for each round. The files
    come from the index of the folder (see _INDEX)."""

    path: Path

    def round_numbers(self):
        """Return the round numbers in ascending order. The result is empty when
        the folder does not exist."""
        return tuple(sorted(self.rounds()))

    def rounds(self):
        """Return {round number: IndexedRound} for each round on disk. One
        listing of the folder finds the rounds and their stamps. Only a round
        that is not in the index with the same stamp is parsed."""
        listed = self._listed_rounds()
        key = os.path.abspath(self.path)
        with _INDEX_LOCK:
            known = _INDEX.get(key, {})
        parsed = {
            number: _index_round(self.round_path(number), number, stamp)
            for number, stamp in listed.items()
            if number not in known or known[number].stamp != stamp
        }
        rounds = {
            number: parsed[number] if number in parsed else known[number]
            for number in listed
        }
        with _INDEX_LOCK:
            if rounds:
                _INDEX[key] = rounds
            else:
                # A folder with no round leaves the index.
                _INDEX.pop(key, None)
        return rounds

    def _listed_rounds(self):
        """Return {round number: (inode, modification time)} of the round
        folders on disk."""
        if not self.path.exists():
            return {}
        if not self.path.is_dir():
            raise ReviewCycleError(
                f"The review folder {self.path} is a file - remove the file, so the "
                f"reviewer can use the folder."
            )
        try:
            with os.scandir(self.path) as entries:
                folders = [
                    (entry.name, (entry.inode(), entry.stat().st_mtime_ns))
                    for entry in entries
                    if entry.is_dir()
                ]
        except OSError as exc:
            raise ReviewCycleError(
                f"The review folder {self.path} is unreadable ({exc}) - give the "
                f"workflow read access to it."
            ) from exc
        matches = ((ROUND_NAME.fullmatch(name), stamp) for name, stamp in folders)
        return {int(match[1]): stamp for match, stamp in matches if match}

    @property
    def last_round(self):
        """The highest round number, 0 when there is no round."""
        return max(self.rounds(), default=0)

    def round_path(self, number):
        return self.path / f"review-{number}"

    def file(self, producer_key, number):
        """Return the file of the producer in the round, or None."""
        entry = self.rounds().get(number)
        return _resolved(entry.files.get(producer_key)) if entry else None

    def entries(self, producer_key, rounds=None):
        """Return the index entries of the producer in all rounds, in round
        order: a ReviewFile, or an Unreadable for a file that Winslow cannot
        read. rounds is the result of rounds(), read once by the caller."""
        rounds = self.rounds() if rounds is None else rounds
        found = (rounds[number].files.get(producer_key) for number in sorted(rounds))
        return [entry for entry in found if entry is not None]

    def files(self, producer_key, rounds=None):
        """Return the files of the producer in all rounds, in round order."""
        return [_resolved(entry) for entry in self.entries(producer_key, rounds)]

    def last_file(self, producer_key, rounds=None):
        """Return the file of the producer in the last round, or None. The
        producer sets actioned in this file, and a person removes a wrong
        failure from it. So a file with failures, or a file that changed
        since the index read it, is read again from disk. rounds is the
        result of rounds(), read once by the caller."""
        rounds = self.rounds() if rounds is None else rounds
        if not rounds:
            return None
        last = rounds[max(rounds)]
        entry = _resolved(last.files.get(producer_key))
        if entry is None:
            return None
        is_changed = _file_stamp(entry.path) != last.file_stamps.get(producer_key)
        return (
            ReviewFile.read(entry.path, entry.round)
            if (entry.failures or is_changed)
            else entry
        )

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
    if "fingerprint" not in data:
        return (
            "has no fingerprint - write the fingerprint of the producer, from the "
            "review_files read or get_fingerprints(). A file of Winslow 0.9 has "
            'none: add fingerprint: "" to keep its round, or remove the folder of '
            "the reviewer"
        )
    if not isinstance(data["fingerprint"], str):
        return (
            f"has fingerprint: {data['fingerprint']!r}, which is not text - write "
            f"the value in quotes"
        )
    if "after" in data and not isinstance(data["after"], str):
        return (
            f"has after: {data['after']!r}, which is not text - write the value in "
            f"quotes"
        )
    return None


def _is_type_list(value):
    return isinstance(value, list) and all(
        isinstance(item, str) and item for item in value
    )


def _types(file):
    return frozenset(file.changes or ())


def _as_folder(folder):
    return folder if isinstance(folder, ReviewFolder) else ReviewFolder(Path(folder))


def producer_edges(folders, producer_key, accepts, content_types, logger=None):
    """Return the edges of the producer, as a tuple of Edge, from the files of
    all rounds in the folders of its reviewers. folders holds a ReviewFolder
    or a path for each reviewer. The name of each folder is the identity key
    of its reviewer. accepts is a callable (types, before, after) that returns
    True when the producer accepts the change. content_types holds the types
    that the producer declares.

    A file that records a change makes an edge, with no type when it holds no
    changes. A file that Winslow cannot read, or that holds wrong changes,
    makes no edge, and the logger gives one warning for its path. Two edges of
    two authors from one fingerprint are refused. The fingerprint after each
    of them can hold the change of the other, which is outside its types."""
    logger = logger or logging.getLogger(__name__)
    declared = frozenset(content_types)
    entries = [
        (folder.path.name, entry)
        for folder in map(_as_folder, folders)
        for entry in folder.entries(producer_key)
    ]
    files = [
        (author, file)
        for author, file in (
            (author, _readable(entry, logger)) for author, entry in entries
        )
        if file is not None and _makes_edge(file, declared, logger)
    ]
    authors_by_before = {
        before: {author for author, file in files if file.fingerprint == before}
        for before in {file.fingerprint for _, file in files}
    }
    return tuple(
        Edge(
            author=author,
            round=file.round,
            types=_types(file),
            before=file.fingerprint,
            after=file.after,
            accepted=len(authors_by_before[file.fingerprint]) == 1
            and accepts(_types(file), file.fingerprint, file.after),
        )
        for author, file in files
    )


# The warnings that producer_edges gave, as (path, problem). Each is given one
# time in a process, because each check of a review task reads the edges.
_WARNED = set()
_WARNED_LOCK = threading.Lock()


def _warn_once(logger, path, problem, message):
    key = (str(path), problem)
    with _WARNED_LOCK:
        is_new = key not in _WARNED
        _WARNED.add(key)
    if is_new:
        logger.warning(message)


def _readable(entry, logger):
    """Return the ReviewFile of an index entry, or None when Winslow cannot
    read it."""
    try:
        return _resolved(entry)
    except ReviewCycleError as exc:
        _warn_once(
            logger,
            entry.path,
            str(exc),
            f"{exc} Winslow reads no change from this file until it is fixed.",
        )
        return None


def _makes_edge(file, declared, logger):
    """Return True when the file makes an edge. Give one warning for a file
    that names a change in a form that is not correct."""
    problem = _change_problem(file, declared)
    if problem:
        _warn_once(
            logger,
            file.path,
            problem,
            f"{file.path} {problem}, so Winslow reads no change from it and every "
            f"reviewer reviews the change - write after, the fingerprint of the "
            f"work after the change, {_changes_direction(declared)}",
        )
        return False
    return file.after is not None and file.after != file.fingerprint


def _changes_direction(declared):
    if not declared:
        return (
            "and leave changes out or write an empty list: the producer declares "
            "no content type."
        )
    return (
        f"and write changes as a list of the declared types {sorted(declared)}. "
        f"Leave changes out for a change with no type."
    )


def _change_problem(file, declared):
    if file.changes is None:
        return None
    if file.after is None:
        return "has changes but no after"
    if not _is_type_list(file.changes):
        return f"has changes: {file.changes!r}, which is not a list of types"
    undeclared = sorted(set(file.changes) - declared)
    if undeclared:
        return (
            f"has changes of the types {undeclared}, which the producer does not "
            f"declare"
        )
    return None


def _no_limit():
    """The at_limit of a read that asks only for a pass (see review_state)."""
    return False


def review_passed(
    folder, producer_key, fingerprint, edges, content_types, reviews_own_changes=False
):
    """Return True when the last file in the folder of a reviewer passes the
    work of the producer with this fingerprint, directly or through edges
    (see carried_from). folder is a ReviewFolder or a path, and its name is
    the identity key of the reviewer. edges is the result of producer_edges.
    content_types is None or the types that the reviewer reviews.
    reviews_own_changes is the value of get_reviews_own_changes() of the
    reviewer."""
    folder = _as_folder(folder)
    file = folder.last_file(producer_key)
    types = None if content_types is None else frozenset(content_types)
    carried = (
        frozenset()
        if file is None
        else carried_from(
            edges, folder.path.name, types, file.fingerprint, reviews_own_changes
        )
    )
    state, _ = review_state(file, fingerprint, _no_limit, carried)
    return state is ReviewState.PASSED


def _index_round(path, number, stamp):
    """Return the IndexedRound of the round folder, with each of its files."""
    paths = sorted(path.glob("*.yaml"))
    return IndexedRound(
        stamp=stamp,
        # The stamps come before the reads, so a file that changes during
        # the read gives another stamp on the next check.
        file_stamps={file_path.stem: _file_stamp(file_path) for file_path in paths},
        files={
            file_path.stem: _read_or_unreadable(file_path, number)
            for file_path in paths
        },
    )


def _file_stamp(path):
    """Return the modification time and the size of the file, or None."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _read_or_unreadable(path, number):
    try:
        return ReviewFile.read(path, number)
    except ReviewCycleError:
        return Unreadable(path=path, round=number)


def _resolved(entry):
    """Return the ReviewFile of an index entry. An Unreadable is read again,
    and raises when it is still not correct."""
    return entry.read() if isinstance(entry, Unreadable) else entry


def _read_or_none(path, number):
    try:
        return ReviewFile.read(path, number)
    except ReviewCycleError:
        return None


def _dump(path, data):
    with open(path, "w", encoding="utf-8") as stream:
        yaml.safe_dump(data, stream, sort_keys=False, allow_unicode=True)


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
