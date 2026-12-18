from textual.reactive import reactive
from textual.widget import Widget

from winslow.task import TaskStatus
from winslow.ui.css import package_css
from winslow.ui.icons import get_task_icon

from .logs import InlineLog


class TaskStatusWidget(Widget):
    # The status arrives by identity key (see TaskStatusChanged).
    status = reactive(TaskStatus.INITIALIZED)


class TaskStatusIcon(TaskStatusWidget):
    def render(self):
        return get_task_icon(self.status)


class TaskStatusLabel(TaskStatusWidget):
    def render(self):
        return f"{self.status}"

    def watch_status(self, status):
        self.set_class(status is TaskStatus.STALE, "stale")


class TaskRowBase(Widget):
    """The shared shell of a task row, in the live task list and in the execution
    history. It is a horizontal strip of .row-content columns with the actions at
    the end, and task_row.tcss holds its style. It is also the row contract that
    filtering.py uses: the .w_task attribute with add_class and remove_class. A
    subclass fills the columns and controls the meaning of its statuses."""

    DEFAULT_CSS = package_css(__package__, "task_row.tcss")

    log_line = reactive("", layout=False)

    def __init__(self, task, *args, **kwargs):
        # The name is w_task, to prevent a clash with the task names of Textual
        # and of asyncio.
        self.w_task = task
        super().__init__(*args, **kwargs)

    @property
    def search_key(self):
        # The value that the filter helpers match against (see filtering.py).
        # The live task list overrides it with the identity key.
        return self.w_task

    def watch_log_line(self, line):
        # The watcher fires at the mount too. A row that mounts while the
        # app exits has no children yet.
        for log in self.query(InlineLog).results():
            log.content = line
