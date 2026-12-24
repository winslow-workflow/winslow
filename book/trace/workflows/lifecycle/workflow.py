from pathlib import Path

from winslow import ConfigOption, Task, Workflow
from winslow.constants import Mode
from winslow.runner.store import TaskStore

REPORT = Path("report.txt")


class RecordingStore(TaskStore):
    """A task store that records every status write in write order (see
    ReactiveDict._apply). The bus does not keep that order."""

    def __init__(self, *args, **kwargs):
        self.writes = []
        super().__init__(*args, **kwargs)
        # The constructor seed does not go through _apply.
        self.writes = [*((key, status) for key, status in self.items()), *self.writes]

    def _apply(self, key, value):
        self.writes.append((key, value))
        super()._apply(key, value)


class Lifecycle(Workflow):
    store_classes = {Mode.HEADLESS: RecordingStore, Mode.TUI: RecordingStore}

    check_only = ConfigOption(
        action="store_true",
        default=False,
        help_text="Run the task that has only a check, in place of the task that also writes the report.",
    )


class CheckReport(Task):
    """A task with only a check. The default run makes no change."""

    def is_eligible(self):
        return self.workflow_config.check_only

    def check(self):
        return REPORT.exists()


class WriteReport(Task):
    def is_eligible(self):
        return not self.workflow_config.check_only

    def run(self):
        REPORT.write_text("sales: 42\n")

    def check(self):
        return REPORT.exists()
