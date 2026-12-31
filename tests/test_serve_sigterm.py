"""A SIGTERM on a real serve process: the running batch stops, and its close
record is on disk when the process exits (see HttpServer.run)."""

import json
import signal
import socket
import subprocess
import sys
import time
from functools import partial

from winslow.client.websocket import RemoteAppClient

WORKFLOW = """
import time
from pathlib import Path

from winslow import Task, Workflow


class Slow(Workflow):
    pass


class First(Task):
    def run(self):
        Path("first").touch()
        time.sleep(1)

    def check(self):
        return Path("first").exists()


class Second(Task):
    dependencies = First

    def run(self):
        Path("second").touch()

    def check(self):
        return Path("second").exists()
"""


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_until(predicate, message, timeout=20.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, message
        time.sleep(0.02)


def accepts_connections(port):
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


def test_a_sigterm_lands_the_close_record_of_the_running_batch(tmp_path):
    (tmp_path / "slow").mkdir()
    (tmp_path / "slow" / "workflow.py").write_text(WORKFLOW)
    port = free_port()
    server = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from winslow.cli import main; main()",
            "serve",
            "--port",
            str(port),
        ],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_until(partial(accepts_connections, port), "the server did not start")
        client = RemoteAppClient(f"ws://127.0.0.1:{port}").connect()
        try:
            created = client.create_session(workflow="slow")
            assert created.accepted, created.reason
            session = client.session(created.session.session_id)
            keys = tuple(task.key for task in session.roster())
            ack = session.run_tasks(keys=keys)
            assert ack.accepted, ack.reason
            wait_until((tmp_path / "first").exists, "the batch did not start")
            server.send_signal(signal.SIGTERM)
            exit_code = server.wait(timeout=20)
        finally:
            client.close()
    finally:
        server.kill()
        server.wait()

    (path,) = tmp_path.glob(".winslow/local/state/open/*/batches/*/record.json")
    record = json.loads(path.read_text())
    assert record["closed_status"] == "STOPPED"
    assert set(record["outcomes"]) == set(keys)
    assert exit_code == 128 + signal.SIGTERM
    assert not (tmp_path / "second").exists()
