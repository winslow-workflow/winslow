"""The choice of the serve processes to stop (see HubApp.action_stop_servers)."""

from rich.text import Text
from textual import on
from textual.containers import Horizontal
from textual.widgets import Button, Label, SelectionList
from textual.widgets.selection_list import Selection

from winslow.ui.formatting import format_elapsed

from .common import BaseModal

DAY = 86400


def usage(monitor, now):
    """The reason to keep or to stop one server."""
    if monitor.note:
        return "state unknown"
    if monitor.is_busy:
        return "RUNNING A BATCH"
    if not monitor.sees_all:
        return "the login does not show every session"
    if count := len(monitor.sessions):
        return f"{count} open session{'s' if count > 1 else ''}"
    if monitor.last_used is None:
        return "no sessions"
    unused = max(0, now - monitor.last_used)
    age = f"{int(unused // DAY)}d" if unused >= DAY else format_elapsed(unused)
    return f"unused for {age}"


def _stale_first(monitor):
    return not monitor.is_stale, monitor.server.label


class StopServersModal(BaseModal):
    """Every local server, with the stale ones ticked. It dismisses with the
    URLs of the ticked servers, or None."""

    def __init__(self, monitors, now, *args, **kwargs):
        self._monitors = sorted(monitors, key=_stale_first)
        self._now = now
        super().__init__(*args, **kwargs)

    @property
    def modal_title(self):
        return "Stop servers - the stale ones are ticked"

    def compose_content(self):
        yield SelectionList(
            *(
                Selection(
                    Text.assemble(m.server.label, (f"  {usage(m, self._now)}", "dim")),
                    m.server.url,
                    m.is_stale,
                )
                for m in self._monitors
            )
        )
        yield Label("Open sessions come back when the server starts again.")
        with Horizontal(classes="actions"):
            yield Button("Cancel", id="stop-cancel")
            yield Button.error("Stop", id="stop-confirm")

    def on_mount(self):
        self.query_one(SelectionList).focus()

    @on(SelectionList.SelectedChanged)
    def _count(self, event):
        count = len(event.selection_list.selected)
        confirm = self.query_one("#stop-confirm", Button)
        confirm.label = f"Stop {count}"
        confirm.disabled = not count

    @on(Button.Pressed, "#stop-confirm")
    def _confirm(self):
        self.dismiss(tuple(self.query_one(SelectionList).selected))

    @on(Button.Pressed, "#stop-cancel")
    def _cancel(self):
        self.dismiss()
