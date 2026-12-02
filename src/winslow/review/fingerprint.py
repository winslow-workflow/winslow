"""The fingerprint helper: one digest for the content at some paths.

A producer returns the digest from review_fingerprint (see Producer). The
digest covers one record for each path, in the given order::

      a file         the tag "file", then the bytes of the file
      a directory    the tag "directory", the number of its files, then the
                     relative path and the bytes of each file
      not there      the tag "missing"
"""

import hashlib
import os
from pathlib import Path

from winslow.exceptions import ReviewCycleError


def fingerprint(*paths):
    """Return the SHA-256 hex digest of the content at the paths.

    The names of the given paths take no part, so a moved project keeps its
    fingerprints. The order of the paths is part of the result.
    """
    if not paths:
        raise ReviewCycleError(
            "fingerprint() got no path - pass the files or the directories that "
            "hold the work of the producer, for example fingerprint('chapter-1.md')."
        )
    digest = hashlib.sha256()
    for path in paths:
        for part in _readable_record(path):
            digest.update(_framed(part))
    return digest.hexdigest()


def _readable_record(path):
    try:
        return _record(Path(path))
    except OSError as exc:
        raise ReviewCycleError(
            f"fingerprint() cannot read {path} ({exc}) - give the workflow read "
            f"access to it, and pass only files and directories."
        ) from exc


def _record(path):
    """Return the parts of the record of one path, as a list of bytes."""
    if path.is_dir():
        files = sorted(
            (file.relative_to(path).as_posix(), file) for file in _files_below(path)
        )
        content = [
            part
            for name, file in files
            for part in (os.fsencode(name), file.read_bytes())
        ]
        # The number of files closes the record. Without it, a file in the
        # directory and the record of the next path give the same parts.
        return [b"directory", str(len(files)).encode(), *content]
    if path.is_file():
        return [b"file", path.read_bytes()]
    if path.exists():
        raise OSError(f"{path} is not a file and not a directory")
    return [b"missing"]


def _files_below(directory):
    """Return the files below the directory, at any depth. The walk follows a
    link to a directory, and raises for a directory that it cannot list."""
    walk = os.walk(directory, followlinks=True, onerror=_raise)
    return [Path(root) / name for root, _, names in walk for name in names]


def _raise(error):
    raise error


def _framed(part):
    """Return the part with its length before it. Two different lists of parts
    then give two different byte sequences."""
    return str(len(part)).encode() + b":" + part
