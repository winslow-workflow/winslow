"""The dashboard of `winslow hub connect`: the discovery of the serve processes, the
monitor of one server over a real socket, and the screen over fake monitors."""

import asyncio
import socket
import subprocess
import sys
import time
from dataclasses import replace
from operator import attrgetter
from types import SimpleNamespace

import psutil
import pytest
from textual.widgets import SelectionList

from winslow.access.backends import GivenCredential
from winslow.access.permissions import LOCAL
from winslow.client import discovery
from winslow.client.discovery import (
    Server,
    find_servers,
    is_serve_command,
    serve_port,
    stop_server,
)
from winslow.client.feed import LogLine, SessionState, SessionView
from winslow.client.monitor import ServerMonitor
from winslow.exceptions import MisconfigurationError
from winslow.hub.reader import PublishedServer
from winslow.hub.status import ServerStatus
from winslow.model import BatchInfo
from winslow.orchestrator import Command, Orchestrator, OrchestratorConfig
from winslow.session import SessionRegistry
from winslow.task.status import TaskStatus as S
from winslow.ui.hub import HubApp, line_text, session_text, status_counts

from harness import TOKEN, gated_workflow, start_gated_batch
from test_client_websocket import ServedProcess, wait_for


def batch(uuid, created_at, completed_at=None):
    return BatchInfo(
        uuid=uuid,
        action="RUN",
        status="FINISHED" if completed_at else "QUEUED",
        task_count=1,
        tasks={"a": "Alpha"},
        options=None,
        created_at=created_at,
        started_at=None,
        completed_at=completed_at,
    )


def view(name="etl", started_at=0.0, **statuses):
    return view_of(SessionState(statuses=statuses), name, started_at)


def view_of(state, name="etl", started_at=0.0, identifier=""):
    info = SimpleNamespace(
        session_id=name,
        display_name=name,
        started_at=started_at,
        identifier_suffix=identifier,
    )
    return SessionView.of(info, state)


class FakeMonitor:
    is_busy = is_stale = False
    last_used = silent_for = claude_url = None
    sees_all = True

    def __init__(self, server, sessions=(), note=None):
        self.server, self.sessions, self.note = server, tuple(sessions), note
        self.closed = False

    def poll(self):
        pass

    def close(self):
        self.closed = True


# --- discovery -------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmdline, expected",
    [
        (["python", "/x/.venv/bin/winslow", "serve", "--port", "9"], True),
        (["python", "manage.py", "winslow", "serve"], True),
        (["python", "-m", "winslow.cli", "serve"], True),
        (["python", "/x/bin/winslow", "connect", "ws://h"], False),
        (["vim", "winslow", "notes", "serve"], False),
        ([], False),
    ],
)
def test_a_serve_command_is_recognized_behind_any_launcher(cmdline, expected):
    assert is_serve_command(cmdline) is expected


def test_a_listening_process_is_found_with_its_port_and_directory(tmp_path):
    code = (
        "import socket, sys\n"
        "s = socket.create_server(('127.0.0.1', 0))\n"
        "print(s.getsockname()[1], flush=True)\n"
        "sys.stdin.read()\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code, "winslow", "serve"],
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        port = int(process.stdout.readline())
        expected = Server(f"ws://127.0.0.1:{port}", f"{tmp_path.name} :{port}")
        assert expected in find_servers()
    finally:
        process.communicate("")


@pytest.mark.parametrize(
    "flags, port",
    [([], 8866), (["--port", "9000"], 9000), (["--host", "::", "--port=9"], 9)],
)
def test_the_command_line_names_the_port(flags, port):
    assert serve_port(["python", "/x/winslow", "serve", *flags]) == port


def test_a_second_listener_does_not_hide_the_server():
    def listener(port, fd, ip="127.0.0.1"):
        laddr = SimpleNamespace(ip=ip, port=port)
        return SimpleNamespace(status=psutil.CONN_LISTEN, laddr=laddr, fd=fd)

    class Process:
        info = {"cmdline": ["winslow", "serve", "--port", "9000"]}
        pid = 1

        def net_connections(self, kind):
            return [listener(9100, 3), listener(9000, 7, "::")]

        def cwd(self):
            return "/x/book"

        def create_time(self):
            return 1.0

    assert discovery._server(Process()).url == "ws://[::1]:9000"


def test_a_forked_child_does_not_replace_its_server(monkeypatch):
    server = Server("ws://a", "a", pid=10, started_at=1.0)
    child = Server("ws://a", "a", pid=11, started_at=2.0)
    for order in ([server, child], [child, server]):
        listed = [
            SimpleNamespace(info={"cmdline": ["winslow", "serve"]}, s=s) for s in order
        ]

        def process_iter(attrs, listed=listed):
            return listed

        monkeypatch.setattr(psutil, "process_iter", process_iter)
        monkeypatch.setattr(discovery, "_server", attrgetter("s"))
        assert [found.pid for found in find_servers()] == [10]


def test_a_typed_url_equals_the_discovered_one():
    assert Server.from_url("ws://127.0.0.1:8866/ws").url == "ws://127.0.0.1:8866"
    with pytest.raises(MisconfigurationError, match="not a websocket URL"):
        Server.from_url("http://127.0.0.1:8866")


# --- the state ---------------------------------------------------------------------


def test_an_event_before_the_snapshot_wins_over_it():
    live = SessionState().with_status("a", S.RUNNING, now=5.0)
    snapshot = SimpleNamespace(
        tasks={"a": "READY_TO_PROCESS", "b": "COMPLETED"}, batches=()
    )
    state = live.seeded(snapshot, [SimpleNamespace(key="a", label="Alpha")])
    assert state.statuses == {"a": S.RUNNING, "b": S.COMPLETED}
    assert state.labels == {"a": "Alpha"}


def test_a_repeated_status_keeps_its_time():
    state = SessionState().with_status("a", S.FAILED, now=1.0)
    assert state.with_status("a", S.FAILED, now=9.0).changed == {"a": 1.0}


def test_the_state_keeps_the_open_batches_and_the_latest():
    state = SessionState()
    for info in (batch("old", 1, 2), batch("open", 3), batch("last", 4, 5)):
        state = state.with_batch(info)
    assert set(state.batches) == {"open", "last"}
    assert view_of(state).batch.uuid == "open"
    done = view_of(state.with_batch(batch("open", 3, 6)))
    assert done.batch.uuid == "last"
    assert not done.is_busy


def test_the_tasks_keep_the_order_of_the_workflow():
    roster = [SimpleNamespace(key=k, label=k.upper()) for k in ("a", "b", "c", "d")]
    # The store lists them in another order, and an event came first.
    tasks = {"c": "RUNNING", "d": "SKIPPED", "b": "FAILED", "a": "COMPLETED"}
    live = SessionState().with_status("c", S.RUNNING, now=1.0)
    state = live.seeded(SimpleNamespace(tasks=tasks, batches=()), roster)
    for status in (S.RUNNING, S.COMPLETED):
        session = view_of(state.with_status("b", status, now=2.0))
        assert [task.label for task in session.tasks] == ["A", "B", "C"]
    assert view(old=S.STALE).is_idle


def line_of(state):
    (task,) = view_of(state).tasks
    return task.log


def test_a_failure_keeps_its_line_and_a_new_batch_or_a_pass_clears_it():
    state = SessionState().with_batch(batch("one", 1))
    state = state.with_status("a", S.RUNNING, 2.0)
    state = state.with_line("a", LogLine.of("page 15 is missing", "one", 3.0))
    failed = state.with_status("a", S.FAILED, 4.0)
    assert line_of(failed) == "page 15 is missing"
    assert line_of(state.with_status("a", S.COMPLETED, 4.0)) == ""

    # The close of its own batch keeps the line, the next batch drops it.
    closed = failed.with_batch(batch("one", 1, 5))
    assert line_of(closed) == "page 15 is missing"
    again = closed.with_batch(batch("two", 6))
    assert line_of(again) == ""
    # A late line and a replay of the first batch change nothing.
    assert line_of(again.with_line("a", LogLine.of("late", "one", 7.0))) == ""
    live = again.with_line("a", LogLine.of("page 1", "two", 8.0))
    assert line_of(live.with_batch(batch("one", 1, 5))) == "page 1"


def test_the_history_fills_the_lines_that_no_event_brought():
    def outcome(uuid, created_at, last_log):
        tasks = {"a": SimpleNamespace(last_log=last_log)}
        return SimpleNamespace(uuid=uuid, created_at=created_at, tasks=tasks)

    snapshot = SimpleNamespace(
        tasks={"a": "FAILED"}, batches=(batch("one", 1, 2), batch("two", 3, 4))
    )
    stored = "2026-12-30 12:00:00 UTC - ERROR - no page 15\nTraceback"
    history = (outcome("one", 1, "old"), outcome("two", 3, stored))
    state = SessionState().seeded(snapshot, [], history)
    assert line_of(state) == "ERROR - no page 15"
    (task,) = view_of(state).tasks
    assert str(line_text(task, task.logged_at + 65)).split() == (
        ["1m", "05s", "ERROR", "-", "no", "page", "15"]
    )

    live = SessionState().with_line("a", LogLine.of("newer", "two", 9.0))
    assert line_of(live.seeded(snapshot, [], history)) == "newer"


def test_a_line_is_cut_to_one_short_line():
    assert LogLine.of("x" * 500, "one", 1.0).text == "x" * 200
    assert LogLine.of("", "one", 1.0).text == ""


def test_the_status_counts_the_running_tasks_and_each_kind_of_problem():
    session = view(
        a=S.RUNNING, b=S.RUNNING, c=S.FAILED, d=S.ACTION_REQUIRED, e=S.COMPLETED
    )
    words = str(status_counts(session)).split()
    assert [w for w in words if w.isascii()] == (
        ["2", "running", "1", "action", "required", "1", "failed"]
    )
    assert str(status_counts(view(a=S.COMPLETED))) == "idle"


# --- the monitor -------------------------------------------------------------------


def test_the_monitor_follows_a_batch_and_the_end_of_the_session(e2e_repo):
    workflow, tasks = gated_workflow(e2e_repo)
    registry = SessionRegistry()
    registry.register(workflow.session)
    process = ServedProcess(registry).start()
    monitor = ServerMonitor(Server.from_url(process.url), GivenCredential(TOKEN))
    gate = None
    try:
        monitor.poll()
        assert monitor.note is None
        (session,) = monitor.sessions
        assert not session.is_busy

        gate, running = start_gated_batch(workflow, tasks)
        label = str(tasks["Gated"])

        def is_running():
            return label in [t.label for t in monitor.sessions[0].running]

        def is_idle():
            return not monitor.sessions[0].is_busy

        def has_left():
            return monitor.poll() or not monitor.sessions

        wait_for(is_running, "the running task never arrived")
        assert monitor.sessions[0].batch.uuid == running.uuid

        gate.set()
        assert running.join(20)
        wait_for(is_idle, "the batch never closed")
        assert monitor.sessions[0].summary == workflow.session.task_status_summary

        workflow.session.end()
        wait_for(has_left, "the session never left")
    finally:
        if gate is not None:
            gate.set()
        monitor.close()
        process.stop()


def test_a_server_that_wants_a_credential_names_the_login_command(e2e_repo):
    process = ServedProcess(SessionRegistry()).start()
    server = Server.from_url(process.url)
    monitor = ServerMonitor(server, GivenCredential(None))
    try:
        monitor.poll()
        assert monitor.note == f"run winslow auth login {server.url}"
    finally:
        monitor.close()
        process.stop()


def test_a_narrow_credential_never_calls_a_server_stale():
    class Empty:
        scopes = frozenset()

        def sessions(self):
            return []

        def permissions(self):
            return replace(LOCAL, scopes=self.scopes)

    server = Server("ws://a", "a", pid=1, started_at=0.0)
    monitor = ServerMonitor(server, GivenCredential(None))
    monitor._client = Empty()
    monitor.poll()
    assert monitor.note is None and not monitor.is_stale
    monitor._client.scopes = LOCAL.scopes
    monitor.poll()
    assert monitor.is_stale


def test_a_reconnect_drops_a_batch_that_the_server_no_longer_knows(e2e_repo):
    workflow, _ = gated_workflow(e2e_repo)
    registry = SessionRegistry()
    registry.register(workflow.session)
    process = ServedProcess(registry).start()
    monitor = ServerMonitor(Server.from_url(process.url), GivenCredential(TOKEN))
    try:
        monitor.poll()
        ((_, feed),) = monitor._follower._feeds.values()
        feed.state = feed.state.with_batch(batch("lost", 1))
        assert monitor.is_busy
        monitor._on_connection(SimpleNamespace(connected=True))
        monitor.poll()
        assert monitor.note is None and len(monitor.sessions) == 1
        assert not monitor.is_busy
    finally:
        monitor.close()
        process.stop()


def test_a_session_that_does_not_answer_keeps_its_server_busy():
    class Silent:
        def sessions(self):
            return [
                SimpleNamespace(
                    session_id="s", status="RUNNING", started_at=0.0, elapsed=1.0
                )
            ]

        def session(self, session_id):
            raise ValueError("cannot decode")

        def permissions(self):
            return LOCAL

    monitor = ServerMonitor(Server("ws://a", "a"), GivenCredential(None))
    monitor._client = Silent()
    monitor.poll()
    assert monitor.is_busy and monitor.note is None
    monitor.poll()
    assert monitor.note == "1 sessions do not answer"


def test_an_unreachable_server_becomes_a_note():
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
    monitor = ServerMonitor(
        Server.from_url(f"ws://127.0.0.1:{port}"), GivenCredential(None)
    )
    monitor.poll()
    assert "cannot connect" in monitor.note
    assert monitor.sessions == ()


# --- the screen ----------------------------------------------------------------------


def keys_of(table):
    return [row.key.value for row in table.ordered_rows]


def on_screen(steps, *monitors, **kwargs):
    """Run the async steps over the app of the fake monitors."""
    by_url = {m.server.url: m for m in monitors}

    def discover():
        return tuple(m.server for m in monitors)

    def connect(server):
        return by_url[server.url]

    async def run():
        app = HubApp(discover=discover, connect=connect, **kwargs)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.2)
            await steps(app, pilot)

    asyncio.run(run())


def test_the_rows_keep_their_place_and_fold_the_idle_sessions():
    a = FakeMonitor(
        Server("ws://a", "a"),
        [view("idle", x=S.COMPLETED), view("fails", 1.0, x=S.FAILED)],
    )
    b = FakeMonitor(Server("ws://b", "b"), [view("busy", x=S.RUNNING)])
    c = FakeMonitor(Server("ws://c", "c"))

    async def steps(app, pilot):
        table = app.query_one("#sessions")
        before = ["ws://a fails", "ws://b busy", "ws://a", "ws://c"]
        assert keys_of(table) == before
        # The statuses swap, and a session that turns idle keeps its row.
        a.sessions = (view("idle", x=S.COMPLETED), view("fails", 1.0, x=S.RUNNING))
        b.sessions = (view("busy", x=S.COMPLETED),)
        app.refresh_tables()
        assert keys_of(table) == before
        await pilot.press("i")
        assert keys_of(table) == ["ws://a idle", *before[:2], "ws://c"]

    on_screen(steps, a, b, c)
    assert a.closed


def test_only_a_person_selects_a_row():
    monitor = FakeMonitor(Server("ws://b", "b"), note="connecting")

    async def steps(app, pilot):
        sessions, tasks = app.query_one("#sessions"), app.query_one("#tasks")

        async def update(*views):
            monitor.note, monitor.sessions = None, views
            app.refresh_tables()
            await pilot.pause()

        one, two = view("one", 1.0, x=S.FAILED), view("two", 0.0, y=S.RUNNING)
        await update(one)
        assert sessions.selected_key is None
        assert tasks.row_count == 0

        await pilot.press("down")
        assert sessions.selected_key == "ws://b one"
        assert tasks.row_count == 1

        # A new row above moves the selected one, and the selection follows.
        await update(one, two)
        assert keys_of(sessions) == ["ws://b two", "ws://b one"]
        assert sessions.selected_key == "ws://b one"

        # The selected session leaves: no other row takes its place.
        await update(two)
        assert sessions.selected_key is None
        assert tasks.row_count == 0

        await pilot.click("#sessions", offset=(5, 2))
        assert sessions.selected_key == "ws://b two"
        await pilot.press("escape")
        assert sessions.selected_key is None

    on_screen(steps, monitor)


def test_the_hub_adds_the_servers_of_other_machines():
    here = socket.gethostname()
    local = FakeMonitor(Server("ws://a", "a", pid=7), [view("mine", x=S.RUNNING)])

    def published(key, sessions, age=1.0, **fields):
        status = ServerStatus("book", port=8866, sessions=tuple(sessions), **fields)
        return PublishedServer(key, "etag", age, status)

    def poll():
        pass

    hub = SimpleNamespace(
        poll=poll,
        note="cannot reach the bucket",
        servers=(
            published("same", [view("mine", x=S.RUNNING)], host=here, pid=7),
            published(
                "cloud",
                [view("far", x=S.RUNNING, y=S.SKIPPED)],
                host="vm",
                pid=7,
                claude_id="cse_1",
            ),
            published("dead", [view("gone", x=S.RUNNING)], 1200, host="vm", pid=8),
        ),
    )
    opened = []

    async def steps(app, pilot):
        app.open_url = opened.append
        table = app.query_one("#sessions")
        assert keys_of(table) == ["ws://a mine", "cloud far", "dead gone", "hub"]
        cells = [str(table.get_row(key)[-1]) for key in keys_of(table)]
        assert cells[2] == "silent for 20m 00s, 1 running before"
        assert cells[3] == "cannot reach the bucket"
        assert table.border_subtitle.endswith("2 running")
        assert str(table.get_row("cloud far")[2]) == "0 / 0 / 1"

        await pilot.press("enter")
        assert opened == []
        await pilot.click("#sessions", offset=(5, 3))
        await pilot.click("#sessions", offset=(5, 3))
        assert table.selected_key == "cloud far"
        assert opened == []
        await pilot.press("enter")
        assert opened == ["https://claude.ai/code/session_1"]
        await pilot.press("up", "enter")
        assert len(opened) == 1

    on_screen(steps, local, hub=hub)


# --- the stop ------------------------------------------------------------------------


def stoppable(name, **fields):
    monitor = FakeMonitor(Server(f"ws://{name}", name, pid=1, started_at=0.0))
    for key, value in fields.items():
        setattr(monitor, key, value)
    return monitor


def test_the_modal_ticks_the_stale_servers_alone_and_stops_them():
    stale, fresh = stoppable("stale", is_stale=True), stoppable("fresh")
    remote = FakeMonitor(Server("ws://remote", "remote"))
    stopped = []

    def stop(server, force):
        stopped.append((server.url, force))
        return True

    async def steps(app, pilot):
        await pilot.press("x")
        choices = app.screen.query_one(SelectionList)
        assert choices.option_count == 2
        assert choices.selected == ["ws://stale"]
        await pilot.press("escape")
        assert stopped == []

        await pilot.press("x")
        await pilot.click("#stop-confirm")
        await pilot.pause(0.2)
        assert stopped == [("ws://stale", True)]

    on_screen(steps, stale, fresh, remote, stop=stop)


def test_a_server_of_unknown_state_is_stopped_without_force():
    monitor = stoppable("locked", note="run winslow auth login ws://locked")
    forced = []

    async def steps(app, pilot):
        await pilot.press("x")
        await pilot.press("space")
        await pilot.click("#stop-confirm")
        await pilot.pause(0.2)

    def stop(server, force):
        forced.append(force)

    on_screen(steps, monitor, stop=stop)
    assert forced == [False]


def test_a_server_that_gets_busy_behind_the_modal_is_not_stopped():
    monitor = stoppable("stale", is_stale=True)
    stopped = []

    async def steps(app, pilot):
        await pilot.press("x")
        monitor.is_busy = True
        await pilot.click("#stop-confirm")
        await pilot.pause(0.2)

    def stop(server, force):
        stopped.append(server)

    on_screen(steps, monitor, stop=stop)
    assert stopped == []


def test_a_server_is_stale_an_hour_after_its_last_session():
    monitor = ServerMonitor(Server("ws://a", "a"), GivenCredential(None))
    assert not monitor.is_stale
    monitor.sees_all = True
    monitor.note, monitor.last_used = None, time.time() - 3500
    assert not monitor.is_stale
    monitor.last_used -= 200
    assert monitor.is_stale
    monitor.note = "cannot connect"
    assert not monitor.is_stale


def listening(body, cwd):
    """A process that looks like a serve process and runs the body."""
    code = (
        "import signal, socket, sys, time\n"
        "s = socket.create_server(('127.0.0.1', 0))\n"
        f"{body}\n"
        "print(s.getsockname()[1], flush=True)\n"
        "time.sleep(60)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code, "winslow", "serve"],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    port = int(process.stdout.readline())
    (server,) = (s for s in find_servers() if s.url.endswith(f":{port}"))
    return process, server


def test_the_stop_kills_a_deaf_process_with_force_alone(tmp_path):
    process, server = listening(
        "signal.signal(signal.SIGINT, signal.SIG_IGN)", tmp_path
    )
    try:
        assert stop_server(server, timeout=0.3) is False
        # Another start time is another process under a reused pid.
        assert stop_server(replace(server, started_at=1.0), force=True) is True
        assert process.poll() is None
        assert stop_server(server, force=True, timeout=0.3) is True
        assert not psutil.pid_exists(server.pid)
    finally:
        process.kill()


def test_a_real_serve_process_stops_as_with_ctrl_c(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
    log = tmp_path / "serve.log"
    work = tmp_path / "project"
    work.mkdir()
    with log.open("w") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "winslow.cli", "serve", "--port", str(port)],
            cwd=work,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    url = f"ws://127.0.0.1:{port}"

    def is_served():
        return any(s.url == url for s in find_servers())

    try:
        wait_for(is_served, "never served", 20)
        (server,) = (s for s in find_servers() if s.url == url)
        monitor = ServerMonitor(server, GivenCredential(None))
        monitor.poll()
        assert monitor.note is None and monitor.last_used == server.started_at
        assert stop_server(server) is True
        monitor.close()
        assert "Application shutdown complete" in log.read_text()
    finally:
        process.kill()


def test_the_cli_takes_any_number_of_urls():
    parser = Orchestrator.get_base_parser()
    config = parser.parse_args(["hub", "connect"], namespace=OrchestratorConfig())
    assert config.action is Command.HUB and config.urls == []
    config = parser.parse_args(
        ["hub", "connect", "ws://a", "ws://b"], OrchestratorConfig()
    )
    assert config.urls == ["ws://a", "ws://b"]


def test_the_identifier_tells_two_sessions_of_one_workflow_apart():
    session = view_of(SessionState(), "build", identifier="story=genpei-war")
    sent = ServerStatus("history", "vm", 1, 8866, sessions=(session,))
    (published,) = ServerStatus.decode(sent.encode()).sessions
    for shown in (session, published):
        assert session_text(shown).plain.startswith("build  story=genpei-war  ")


def test_a_long_identifier_is_cut():
    session = view_of(SessionState(), "build", identifier="kinds=" + "x" * 500)
    assert len(session_text(session).plain) < 100


def test_a_status_without_an_identifier_is_readable():
    body = ServerStatus("history", "vm", 1, 8866, sessions=(view("build"),)).encode()
    older = body.replace(b'"identifier": "", ', b"")
    assert older != body
    (session,) = ServerStatus.decode(older).sessions
    assert session.identifier == ""
