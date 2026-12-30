"""The read-only watch of one serve process: its live sessions, each with
the current task statuses. The dashboard of `winslow hub connect` holds one
ServerMonitor per server (see winslow.ui.hub)."""

import threading
import time

from winslow.access.backends import StoredCredential
from winslow.access.credentials import CredentialFile
from winslow.access.permissions import ANY, Permission
from winslow.client.feed import FEED_FAILURES, SessionFollower
from winslow.client.websocket import RemoteAppClient
from winslow.exceptions import LoginRequiredError

# The wait after a refused connection. A retry on every poll fills the log
# of the server.
RETRY_DELAY = 15.0

# The seconds without a live session after which a server looks stale.
STALE_AFTER = 3600


class ServerMonitor:
    """One connection to one server. poll blocks, so the dashboard calls it
    off the UI thread. sessions and note are safe to read at any time."""

    def __init__(self, server, credential=None):
        self.server = server
        self.note = "connecting"
        # A connection reports its own loss, so only a published server ages
        # (see PublishedServer).
        self.silent_for = None
        self.claude_url = None
        # The end of the last session, or the current time while one lives.
        self.last_used = None
        self._credential = credential or StoredCredential(CredentialFile(), server.url)
        self._client = None
        self._follower = SessionFollower()
        # Whether the credential covers every session. The list of the server
        # leaves out the others.
        self.sees_all = False
        self._reconnected = threading.Event()
        self._retry_at = 0.0
        self._closing = threading.Event()

    @property
    def sessions(self):
        return self._follower.sessions

    @property
    def is_busy(self):
        # The state of an unread session is unknown, so it counts as busy: a
        # stop must not kill it (see HubApp._stop_chosen).
        return bool(self._follower.unread) or any(
            session.is_busy for session in self.sessions
        )

    @property
    def is_stale(self):
        """Whether the server answers and nobody used it for STALE_AFTER."""
        return (
            self.note is None
            and self.sees_all
            and self.last_used is not None
            and time.time() - self.last_used > STALE_AFTER
        )

    def poll(self):
        """Read the session list and follow each live session. A failure
        becomes the note, so one server cannot stop the dashboard."""
        if self._closing.is_set() or time.monotonic() < self._retry_at:
            return
        try:
            self._connect()
            infos = self._client.sessions()
            before = self._follower.unread
            reopen = self._reconnected.is_set()
            self._reconnected.clear()
            self._follower.follow(self._client, infos, reopen)
            self.sees_all = self._client.permissions().allows(ANY, Permission.VIEW_TASK)
            # A session that ended during the poll is absent from the next list.
            unread = len(self._follower.unread & before)
            # The elapsed time of an ended session is frozen.
            self.last_used = max(
                (info.started_at + info.elapsed for info in infos),
                default=self.server.started_at,
            )
            self.note = f"{unread} sessions do not answer" if unread else None
        except LoginRequiredError:
            self.note = f"run winslow auth login {self.server.url}"
        except FEED_FAILURES as exc:
            self.note = str(exc)

    def close(self):
        self._closing.set()
        if self._client is not None:
            self._client.close()

    def _on_connection(self, event):
        if event.connected:
            self._reconnected.set()

    def _connect(self):
        if self._client is not None:
            return
        # A failed connect keeps this time, a good one clears it.
        self._retry_at = time.monotonic() + RETRY_DELAY
        client = RemoteAppClient(self.server.url, credential=self._credential).connect()
        client.subscribe_connection(self._on_connection)
        self._client = client
        self._retry_at = 0.0
        if self._closing.is_set():
            # The close came during the connect and saw no client.
            client.close()
