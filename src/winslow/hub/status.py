"""The JSON object that one serve process keeps in the hub bucket."""

import json
import os
import re
import socket
from dataclasses import asdict, dataclass, fields, replace
from operator import attrgetter
from pathlib import Path

from winslow.client.feed import BatchView, SessionView, TaskView
from winslow.task.status import TaskStatus

FORMAT_VERSION = 1
PREFIX = "servers/"

CLAUDE_VARIABLE = "CLAUDE_CODE_REMOTE_SESSION_ID"
_CLAUDE_ID = re.compile(r"cse_([A-Za-z0-9]+)")


def _known(cls, values):
    """The values that name a field. A later writer can add more."""
    return {f.name: values[f.name] for f in fields(cls) if f.name in values}


def _session(values):
    tasks = tuple(
        TaskView(**{**_known(TaskView, task), "status": TaskStatus[task["status"]]})
        for task in values["tasks"]
    )
    batch = values["batch"] and BatchView(**_known(BatchView, values["batch"]))
    return SessionView(
        **{**_known(SessionView, values), "tasks": tasks, "batch": batch}
    )


@dataclass(frozen=True)
class ServerStatus:
    """The identity of one serve process, and its live sessions."""

    project: str
    host: str
    pid: int
    port: int
    # The id of the Claude cloud session that holds the process, or None.
    claude_id: str | None = None
    sessions: tuple[SessionView, ...] = ()

    @classmethod
    def of_process(cls, directory, port):
        return cls(
            project=Path(directory).name,
            host=socket.gethostname(),
            pid=os.getpid(),
            port=port,
            claude_id=os.environ.get(CLAUDE_VARIABLE) or None,
        )

    @property
    def key(self):
        """The object key. A Claude session keeps its id on a new machine, so
        the next process replaces the object of the last one."""
        owner = self.claude_id or f"{self.host}-{self.project}"
        return f"{PREFIX}{re.sub(r'[^A-Za-z0-9._-]', '-', owner)}-{self.port}.json"

    @property
    def claude_url(self):
        """The page of the Claude session, or None. The id comes from the
        bucket, so only a well-formed one becomes a link."""
        match = _CLAUDE_ID.fullmatch(self.claude_id or "")
        return f"https://claude.ai/code/session_{match[1]}" if match else None

    def without_logs(self):
        return replace(
            self,
            sessions=tuple(
                replace(
                    session,
                    tasks=tuple(
                        replace(task, log="", logged_at=None) for task in session.tasks
                    ),
                )
                for session in self.sessions
            ),
        )

    def encode(self):
        """The same status always gives the same bytes, so a hash of them tells
        whether a new write is due (see StatusPublisher). A log line can hold a
        file name that is not UTF-8: its odd bytes become question marks."""
        return json.dumps(
            {"version": FORMAT_VERSION, **asdict(self)},
            default=attrgetter("name"),
            sort_keys=True,
            ensure_ascii=False,
        ).encode(errors="replace")

    @classmethod
    def decode(cls, body):
        """Raises ValueError for an object this version cannot read."""
        try:
            values = json.loads(body)
            if values["version"] != FORMAT_VERSION:
                raise ValueError(f"format {values['version']}")
            sessions = tuple(map(_session, values["sessions"]))
            return cls(**{**_known(cls, values), "sessions": sessions})
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            raise ValueError(
                "published by another winslow version - upgrade the older side"
            ) from e
