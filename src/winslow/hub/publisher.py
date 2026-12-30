"""The writer of the hub: one thread of a serve process keeps the object of
that process current."""

import hashlib
import threading
import time
from dataclasses import replace

from winslow.client.feed import SessionFollower
from winslow.constants import SHUTDOWN_GRACE
from winslow.hub.bucket import BucketError, BucketRefused
from winslow.logger import LOGGER

INTERVAL = 10
# An unchanged status is written again after this, as a sign of life.
HEARTBEAT = 60


class StatusPublisher:
    """Publishes the live sessions of an AppClient. A failure stays in here:
    the sessions and their tasks run on."""

    def __init__(self, bucket, client, identity, log_lines=True, interval=INTERVAL):
        """identity is the ServerStatus of the process, without sessions."""
        self._bucket = bucket
        self._client = client
        self._identity = identity
        self._log_lines = log_lines
        self._interval = interval
        self._follower = SessionFollower()
        # The hash of the stored object: None before the first write, and an
        # empty string while no object is stored.
        self._stored = None
        self._stored_at = 0.0
        self._failing = False
        self._closing = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="winslow-hub", daemon=True
        )

    def start(self):
        LOGGER.info(f"hub: publishing the status to {self._bucket.url}")
        self._thread.start()
        return self

    def close(self):
        """Remove the object of this process and stop, inside SHUTDOWN_GRACE."""
        self._closing.set()
        self._thread.join(SHUTDOWN_GRACE)

    def _run(self):
        # The wait comes first: a process that cannot bind its port exits
        # before it touches the object of the process that holds the port.
        while not self._closing.wait(self._interval):
            if not self._attempt(self.publish):
                self._follower.close()
                return
        self._follower.close()
        if self._stored:
            self._attempt(self._remove)

    def _attempt(self, step):
        """Run one step. False when the bucket refuses this key for good."""
        try:
            step()
        except BucketRefused as e:
            LOGGER.warning(f"hub: publishing is off for this run: {e}")
            return False
        except Exception as e:
            # One line per outage, not one per attempt. Only a bucket failure
            # is expected, so another one keeps its traceback.
            if not self._failing:
                LOGGER.warning(
                    f"hub: the status did not publish, the next attempt follows: {e}",
                    exc_info=not isinstance(e, BucketError),
                )
            self._failing = True
        else:
            if self._failing:
                LOGGER.info("hub: publishing works again")
            self._failing = False
        return True

    def publish(self):
        """Write the status when it changed, or when the heartbeat is due."""
        self._follower.follow(self._client, self._client.sessions())
        status = replace(self._identity, sessions=self._follower.sessions)
        if not status.sessions:
            # A server without sessions has nothing to show, and a silent
            # object would look like a dead server.
            if self._stored != "":
                self._remove()
            return
        body = (status if self._log_lines else status.without_logs()).encode()
        digest = hashlib.sha256(body).hexdigest()
        # The wall clock also counts the pause of a machine.
        fresh = 0 <= time.time() - self._stored_at < HEARTBEAT
        if digest == self._stored and fresh:
            return
        self._bucket.put(status.key, body)
        self._stored, self._stored_at = digest, time.time()

    def _remove(self):
        self._bucket.delete(self._identity.key)
        self._stored = ""
