"""The dashboard of `winslow hub connect`: every local serve process and every
published one (see HubReader), the live sessions and their latest tasks. Its one action stops a server (see stop_server)."""

import asyncio
import socket
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from operator import attrgetter

from rich.text import Text
from textual import on, work
from textual.app import App
from textual.binding import Binding
from textual.message import Message
from textual.reactive import reactive
from textual.widgets import DataTable, Footer, Header

from winslow.client.discovery import Server, find_servers, stop_server
from winslow.client.feed import SessionView
from winslow.client.monitor import ServerMonitor
from winslow.task.status import TaskStatus
from winslow.ui.formatting import format_elapsed, format_status_summary
from winslow.ui.icons import get_task_icon
from winslow.ui.modals.stop_servers import StopServersModal

SCAN_INTERVAL = 3
POLL_INTERVAL = 2
HUB_INTERVAL = 10
REFRESH_INTERVAL = 1
NOTE_LENGTH = 100
# A longer identifier moves the Status column off the screen.
IDENTIFIER_LENGTH = 60
# Fixed widths, so the columns stay in place while the text changes.
BATCH_WIDTH = 26
STATUS_WIDTH = 22
AGE_WIDTH = 9
# The row of a hub that does not answer.
HUB = Server(url="hub", label="hub")


@dataclass(frozen=True)
class Row:
    """One table row. session is None for a row that carries a note."""

    key: str
    cells: tuple
    session: SessionView | None = None
    # The page that Enter opens.
    link: str | None = None


def status_counts(session):
    """How many tasks run, then how many need a person, per status."""
    # The phases of a run change fast, so they count as one status.
    running = [(TaskStatus.RUNNING, len(session.running))] if session.running else []
    attention = Counter(task.status for task in session.attention)
    by_name = sorted(attention, key=attrgetter("name"))
    counts = running + [(status, attention[status]) for status in by_name]
    if not counts:
        return Text("idle", style="dim")
    return Text(
        "   ".join(
            f"{get_task_icon(status)} {count} {str(status).lower()}"
            for status, count in counts
        )
    )


def batch_text(batch, now):
    if batch is None:
        return Text("")
    if batch.completed_at is None:
        elapsed = format_elapsed(max(0, now - (batch.started_at or batch.created_at)))
        return Text(f"{batch.action} {batch.task_count} · {elapsed}")
    ago = format_elapsed(max(0, now - batch.completed_at))
    return Text(f"{batch.action} {batch.status} · {ago} ago", style="dim")


def shortened(text, length):
    return text if len(text) <= length else f"{text[:length]}…"


def session_text(session):
    """The name, the identifier and the start time, which tell two sessions of
    one workflow apart."""
    started = datetime.fromtimestamp(session.started_at).strftime("%d %b %H:%M")
    identifier = shortened(session.identifier, IDENTIFIER_LENGTH)
    parts = [(session.name, ""), (identifier, "bold"), (started, "dim")]
    return Text("  ").join(Text(text, style) for text, style in parts if text)


def silence_text(session, silent_for):
    """What a silent server left behind. Its last status is not current."""
    silence = f"silent for {format_elapsed(silent_for)}"
    if not session.is_busy:
        return Text(silence, style="dim")
    count = len(session.running)
    left = f"{count} running" if count else "in a batch"
    return Text(f"{silence}, {left} before", style="bold red")


def session_row(monitor, session, now):
    silent = monitor.silent_for
    return Row(
        key=f"{monitor.server.url} {session.session_id}",
        cells=(
            Text(monitor.server.label),
            session_text(session),
            Text.from_markup(format_status_summary(*session.summary)),
            Text("") if silent else batch_text(session.batch, now),
            silence_text(session, silent) if silent else status_counts(session),
        ),
        session=session,
        link=monitor.claude_url,
    )


def note_row(server, note):
    cells = (server.label, "", "", "", shortened(note, NOTE_LENGTH))
    return Row(key=server.url, cells=tuple(Text(c, style="dim") for c in cells))


def server_note(monitor, hidden):
    """The note of a server, or None when its rows say everything."""
    if monitor.note:
        return monitor.note
    if hidden:
        silent = monitor.silent_for
        seen = f", silent for {format_elapsed(silent)}" if silent else ""
        return f"{hidden} idle session{'s' if hidden > 1 else ''}{seen}"
    return None if monitor.sessions else "no active sessions"


def session_rows(monitors, is_shown, now):
    """The sessions that is_shown keeps, then one note per server that has
    something left to say. The order holds while the statuses change."""
    ordered = sorted(monitors, key=attrgetter("server.label"))
    keyed = [
        (m, [(session_row(m, s, now), is_shown(m, s)) for s in _by_age(m)])
        for m in ordered
    ]
    notes = (
        (m.server, server_note(m, sum(not shown for _, shown in rows)))
        for m, rows in keyed
    )
    return [row for _, rows in keyed for row, shown in rows if shown] + [
        note_row(server, note) for server, note in notes if note
    ]


def _by_age(monitor):
    return sorted(monitor.sessions, key=attrgetter("started_at", "session_id"))


def line_text(task, now):
    """The age of the latest log line, then the line."""
    if not task.log:
        return Text("")
    age = "" if task.logged_at is None else format_elapsed(max(0, now - task.logged_at))
    return Text.assemble((f"{age:<{AGE_WIDTH}}", "dim"), task.log)


def task_rows(session, now):
    return [
        Row(
            key=str(index),
            cells=(
                Text(get_task_icon(task.status)),
                Text(task.label),
                Text(str(task.status)),
                Text(
                    format_elapsed(max(0, now - task.changed_at))
                    if task.changed_at
                    else "",
                    style="dim",
                ),
                line_text(task, now),
            ),
        )
        for index, task in enumerate(session.tasks)
    ]


class SyncedTable(DataTable):
    """A table that takes its whole content on each refresh and repaints only
    the cells that changed. Only a person selects a row: the cursor is hidden
    until a key or a click, and then it follows that one row."""

    BINDINGS = [
        Binding("escape", "clear_selection", "Clear selection", show=False),
        Binding("enter", "select_cursor", "Open in Claude"),
    ]

    def __init__(self, *columns, **kwargs):
        """columns are (label, width) pairs. A width of None fits the content."""
        super().__init__(**kwargs)
        self.show_cursor = False
        self._labels = tuple(label for label, _ in columns)
        self._widths = tuple(width for _, width in columns)

    def on_mount(self):
        for label, width in zip(self._labels, self._widths):
            self.add_column(label, key=label, width=width)

    @property
    def selected_key(self):
        if not self.show_cursor or not self.is_valid_row_index(self.cursor_row):
            return None
        return self.ordered_rows[self.cursor_row].key.value

    def action_cursor_down(self):
        if not self._reveal():
            super().action_cursor_down()

    def action_cursor_up(self):
        if not self._reveal():
            super().action_cursor_up()

    def on_mouse_down(self):
        self._reveal()

    def _reveal(self):
        """Show the cursor of a row table. True when it was hidden."""
        if self.show_cursor or self.cursor_type != "row" or not self.row_count:
            return False
        self.show_cursor = True
        self.post_message(self.SelectionChanged())
        return True

    def action_clear_selection(self):
        self.show_cursor = False
        self.post_message(self.SelectionChanged())

    def action_select_cursor(self):
        # Enter alone opens a row. DataTable also posts RowSelected for a click
        # on the selected row.
        if self.selected_key is not None:
            self.post_message(self.Opened(self.selected_key))

    class Opened(Message):
        """A person pressed Enter on the selected row."""

        def __init__(self, key):
            self.key = key
            super().__init__()

    class SelectionChanged(Message):
        """The cursor of the table appeared or disappeared."""

    def show(self, rows):
        if [row.key for row in rows] != [row.key.value for row in self.ordered_rows]:
            self._rebuild(rows)
            return
        for row in rows:
            for label, width, cell in zip(self._labels, self._widths, row.cells):
                if self.get_cell(row.key, label) != cell:
                    self.update_cell(row.key, label, cell, update_width=width is None)

    def _rebuild(self, rows):
        selected, offset = self.selected_key, self.scroll_offset
        keys = [row.key for row in rows]
        self.clear()
        for row in rows:
            self.add_row(*row.cells, key=row.key)
        if selected in keys:
            self.move_cursor(row=keys.index(selected), scroll=False)
        else:
            self.show_cursor = False
        self.scroll_to(offset.x, offset.y, animate=False)


class HubApp(App):
    """One worker finds the servers, and one worker per server polls its
    monitor. A timer paints the current state, so a burst of events costs
    one repaint."""

    TITLE = "winslow"
    SUB_TITLE = "hub"
    CSS_PATH = "styles/hub.tcss"
    BINDINGS = [
        ("i", "toggle_idle", "Idle sessions"),
        ("x", "stop_servers", "Stop servers"),
        ("q", "quit", "Quit"),
    ]

    show_idle = reactive(False, init=False)

    def __init__(
        self,
        servers=(),
        hub=None,
        discover=find_servers,
        connect=ServerMonitor,
        stop=stop_server,
    ):
        """servers are the ones a person named, and discover finds the rest of
        this machine. hub is the HubReader of the published ones, or None."""
        super().__init__()
        self._hub = hub
        self._named = tuple(servers)
        self._discover = discover
        self._connect = connect
        self._stop = stop
        # {url: ServerMonitor}
        self._monitors = {}
        self._rows = {}
        # The sessions that had work or needed attention. Each one keeps its
        # row, so a row does not come and go with the status.
        self._pinned = frozenset()

    def compose(self):
        yield Header()
        yield SyncedTable(
            ("Server", None),
            ("Session", None),
            ("Done / Bad / All", None),
            ("Batch", BATCH_WIDTH),
            ("Status", None),
            id="sessions",
            cursor_type="row",
        )
        yield SyncedTable(
            ("", 2),
            ("Task", None),
            ("Status", STATUS_WIDTH),
            ("Since", AGE_WIDTH),
            ("Latest log", None),
            id="tasks",
            cursor_type="none",
        )
        yield Footer()

    def on_mount(self):
        sessions = self.query_one("#sessions")
        sessions.border_title = "Sessions"
        sessions.loading = True
        self.query_one("#tasks").border_title = "Tasks"
        self.scan()
        if self._hub is not None:
            self.watch_hub()
        self.set_interval(REFRESH_INTERVAL, self.refresh_tables)

    async def on_unmount(self):
        await asyncio.gather(
            *(asyncio.to_thread(m.close) for m in self._monitors.values())
        )

    @work
    async def scan(self):
        while True:
            found = await asyncio.to_thread(self._discover)
            # A discovered server knows its project, so its label wins.
            servers = {server.url: server for server in (*self._named, *found)}
            gone = [m for url, m in self._monitors.items() if url not in servers]
            new = [
                self._connect(server)
                for url, server in servers.items()
                if url not in self._monitors
            ]
            self._monitors = {
                url: monitor
                for url, monitor in self._monitors.items()
                if url in servers
            } | {monitor.server.url: monitor for monitor in new}
            # A restart on the same port keeps the URL and changes the pid.
            for url, monitor in self._monitors.items():
                monitor.server = servers[url]
            for monitor in new:
                self.watch_server(monitor)
            await asyncio.gather(*(asyncio.to_thread(m.close) for m in gone))
            self.query_one("#sessions").loading = False
            self.refresh_tables()
            await asyncio.sleep(SCAN_INTERVAL)

    @work
    async def watch_server(self, monitor):
        while self._monitors.get(monitor.server.url) is monitor:
            await asyncio.to_thread(monitor.poll)
            await asyncio.sleep(POLL_INTERVAL)

    @work
    async def watch_hub(self):
        while True:
            await asyncio.to_thread(self._hub.poll)
            await asyncio.sleep(HUB_INTERVAL)

    def _published(self):
        """The servers of the hub, without the ones the process list found."""
        if self._hub is None:
            return ()
        pids = {m.server.pid for m in self._monitors.values()}
        host = socket.gethostname()
        return tuple(s for s in self._hub.servers if not s.runs_in(host, pids))

    def refresh_tables(self):
        monitors = (*self._monitors.values(), *self._published())
        self._pinned |= {
            s.session_id for m in monitors for s in m.sessions if not s.is_idle
        }
        rows = session_rows(monitors, self._is_shown, time.time())
        if self._hub is not None and self._hub.note:
            rows.append(note_row(HUB, self._hub.note))
        self._rows = {row.key: row for row in rows}
        table = self.query_one("#sessions")
        table.show(rows)
        busy = sum(s.is_busy for m in monitors if not m.silent_for for s in m.sessions)
        table.border_subtitle = f"{len(monitors)} servers · {busy} running"
        self.refresh_tasks()

    def _is_shown(self, monitor, session):
        return self.show_idle or session.session_id in self._pinned

    @on(DataTable.RowHighlighted, "#sessions")
    @on(SyncedTable.SelectionChanged)
    def refresh_tasks(self):
        """Show the tasks of the session under the cursor."""
        row = self._rows.get(self.query_one("#sessions").selected_key)
        session = row.session if row else None
        table = self.query_one("#tasks")
        table.border_subtitle = session.session_id if session else "select a session"
        table.show(task_rows(session, time.time()) if session else [])

    @on(SyncedTable.Opened)
    def open_session(self, event):
        row = self._rows.get(event.key)
        if row and row.link:
            self.open_url(row.link)
        else:
            self.notify("Only a session of Claude cloud has a page to open.")

    def watch_show_idle(self):
        self.refresh_tables()

    def action_toggle_idle(self):
        self.show_idle = not self.show_idle

    def action_stop_servers(self):
        """Ask which of the discovered servers to stop."""
        local = {
            url: monitor
            for url, monitor in self._monitors.items()
            if monitor.server.pid is not None
        }
        # A person who ticks a busy server accepts that. A server that gets
        # busy behind the modal is left alone (see _stop_chosen).
        busy = frozenset(url for url, monitor in local.items() if monitor.is_busy)

        def stop(urls):
            return self._stop_chosen(urls or (), busy)

        self.push_screen(StopServersModal(tuple(local.values()), time.time()), stop)

    @work
    async def _stop_chosen(self, urls, busy):
        chosen = [self._monitors[url] for url in urls if url in self._monitors]
        spared = [m for m in chosen if m.is_busy and m.server.url not in busy]
        stopping = [m for m in chosen if m not in spared]
        if stopping:
            self.notify(f"Stopping {len(stopping)} servers.")
        # Only a server known to be idle is killed when it does not stop by
        # itself. A note means that its state is unknown.
        results = await asyncio.gather(
            *(
                asyncio.to_thread(
                    self._stop,
                    m.server,
                    force=m.note is None and m.sees_all and not m.is_busy,
                )
                for m in stopping
            )
        )
        if any(results):
            self.notify(f"Stopped {sum(results)} servers.")
        for monitor, stopped in zip(stopping, results):
            if not stopped:
                self.notify(
                    f"{monitor.server.label} still runs - its task ends first.",
                    severity="warning",
                )
        for monitor in spared:
            self.notify(
                f"{monitor.server.label} started a batch, so it was not stopped.",
                severity="warning",
            )
