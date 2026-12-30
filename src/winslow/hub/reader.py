"""The reader of the hub: the published servers, for `winslow hub connect`."""

import time
from dataclasses import dataclass, replace

from winslow.client.discovery import Server
from winslow.hub.bucket import BucketError, BucketRefused, ObjectMissing
from winslow.hub.status import PREFIX, ServerStatus

# Three missed heartbeats (see StatusPublisher).
SILENT_AFTER = 180
# A machine that disappears leaves its object behind.
FORGET_AFTER = 7 * 86400


@dataclass(frozen=True)
class PublishedServer:
    """One object of the bucket, with the surface of ServerMonitor that the
    dashboard shows."""

    key: str
    etag: str
    age: float
    status: ServerStatus | None = None
    note: str | None = None

    # The process list finds the stale servers of this machine alone.
    is_stale = False
    last_used = None

    @property
    def server(self):
        if self.status is None:
            return Server(url=self.key, label=self.key.removeprefix(PREFIX))
        place = "(cloud)" if self.status.claude_id else f"@{self.status.host}"
        return Server(url=self.key, label=f"{self.status.project} {place}")

    @property
    def sessions(self):
        return self.status.sessions if self.status else ()

    @property
    def claude_url(self):
        return self.status.claude_url if self.status else None

    @property
    def silent_for(self):
        """The seconds since the last sign of life, or None while they come."""
        return self.age if self.age > SILENT_AFTER else None

    @property
    def is_busy(self):
        return self.silent_for is None and any(s.is_busy for s in self.sessions)

    def runs_in(self, host, pids):
        """Whether this is one of the processes of the host."""
        return (
            self.status is not None
            and self.status.host == host
            and self.status.pid in pids
        )


class HubReader:
    """poll blocks, so the dashboard calls it off the UI thread. servers and
    note are safe to read at any time."""

    def __init__(self, bucket):
        self._bucket = bucket
        self.servers = ()
        self.note = None
        self._read_at = time.monotonic()

    def poll(self):
        """List the bucket and read the objects that changed. A failure becomes
        the note. The last known servers stay and age, because nobody knows
        whether they still run."""
        now = time.monotonic()
        elapsed, self._read_at = now - self._read_at, now
        known = {server.key: server for server in self.servers}
        try:
            self.servers = tuple(
                server
                for stored in self._bucket.list(PREFIX)
                if stored.age < FORGET_AFTER
                and (server := self._read(stored, known.get(stored.key)))
            )
            self.note = None
        except BucketError as e:
            self.note = str(e)
            self.servers = tuple(
                replace(server, age=server.age + elapsed) for server in self.servers
            )

    def _read(self, stored, known):
        if known is not None and known.etag == stored.etag:
            return replace(known, age=stored.age)
        try:
            status = ServerStatus.decode(self._bucket.get(stored.key))
        except ObjectMissing:
            # The server removed its object after the list.
            return None
        except (BucketRefused, ValueError) as e:
            return PublishedServer(stored.key, stored.etag, stored.age, note=str(e))
        return PublishedServer(stored.key, stored.etag, stored.age, status)
