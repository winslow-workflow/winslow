"""The serve processes of this machine, read from the process list. This
module needs psutil, which the connect extra installs."""

import argparse
import signal
from dataclasses import dataclass, field
from operator import attrgetter
from pathlib import Path

import psutil

from winslow.access.credentials import credential_key
from winslow.client.websocket import normalize_url
from winslow.constants import DEFAULT_PORT, SHUTDOWN_GRACE

# A stopping server closes its connections, removes its hub object, drains its
# batches and lands its state writes, each inside SHUTDOWN_GRACE (see Orchestrator._handle_serve).
STOP_TIMEOUT = 5 * SHUTDOWN_GRACE
KILL_TIMEOUT = 5


@dataclass(frozen=True)
class Server:
    """One serve process: its websocket URL and the label a person reads."""

    url: str
    label: str
    # The process of a discovered server, None for a typed URL. The start time
    # tells it from a later process with the same pid (see stop_server).
    pid: int | None = field(default=None, compare=False)
    started_at: float | None = field(default=None, compare=False)

    @classmethod
    def from_url(cls, url):
        """The server of a URL that a person typed."""
        # The check of the scheme lives in normalize_url. The key spelling
        # makes a typed URL equal to a discovered one.
        normalize_url(url)
        key = credential_key(url)
        return cls(url=key, label=key)

    @classmethod
    def from_process(cls, process, address):
        """The server of a process that listens on the address."""
        # A server on :: takes IPv6 connections alone.
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(address.ip, address.ip)
        netloc = f"[{host}]" if ":" in host else host
        return cls(
            url=f"ws://{netloc}:{address.port}",
            label=f"{Path(process.cwd()).name} :{address.port}",
            pid=process.pid,
            started_at=process.create_time(),
        )


def is_serve_command(cmdline):
    """Whether the command line holds `winslow serve`, behind any launcher."""
    return any(
        Path(program).stem == "winslow" and command == "serve"
        for program, command in zip(cmdline, cmdline[1:])
    )


def serve_port(cmdline):
    """The port that the command line of a serve process asks for."""
    flags = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    flags.add_argument("--port", type=int, default=DEFAULT_PORT)
    try:
        return flags.parse_known_args(cmdline)[0].port
    except argparse.ArgumentError:
        return DEFAULT_PORT


def _server(process):
    """The Server of one process, or None. A launcher such as `uv run` holds
    the same words in its command line and has no listener."""
    try:
        listeners = [
            connection
            for connection in process.net_connections("tcp")
            if connection.status == psutil.CONN_LISTEN
        ]
        if not listeners:
            return None
        # A telemetry backend or a workflow can listen too, and before the server
        # does. The command line names the port, and an embedding program can
        # leave it out.
        port = serve_port(process.info["cmdline"])

        def by_port(connection):
            return connection.laddr.port != port, connection.fd

        found = min(listeners, key=by_port)
        return Server.from_process(process, found.laddr)
    except psutil.Error:
        # The process stopped during the scan, or it belongs to another user.
        return None


def find_servers():
    """Return a Server per serve process of the current user."""
    found = (
        _server(process)
        for process in psutil.process_iter(["cmdline"])
        if is_serve_command(process.info["cmdline"] or ())
    )
    # A forked child holds the command line and the listener of its server. The
    # server started first, so its entry overwrites the ones of its children.
    latest_first = sorted(
        (server for server in found if server is not None),
        key=attrgetter("started_at", "pid"),
        reverse=True,
    )
    return tuple({server.url: server for server in latest_first}.values())


def stop_server(server, force=False, timeout=STOP_TIMEOUT):
    """Stop the process of a discovered server and return whether it is gone.
    force kills a process that does not stop inside the timeout."""
    try:
        process = psutil.Process(server.pid)
        if process.create_time() != server.started_at:
            return True
        # The signal of Ctrl+C. uvicorn raises a SIGTERM again after its own
        # shutdown, and the process dies before the state writes land.
        process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout)
        except psutil.TimeoutExpired:
            if not force:
                return False
            process.kill()
            process.wait(KILL_TIMEOUT)
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False
    return True
