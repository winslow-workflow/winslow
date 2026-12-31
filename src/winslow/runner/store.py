from functools import partial

from winslow.conf import settings
from winslow.events import ExecutionStatusEvent, LogLineEvent, Origin, TaskStatusEvent
from winslow.store import BaseStore
from winslow.logger import LOGGER

from winslow.task.task import Task
from winslow.model import TaskInfo
from winslow.task.status import TaskStatus

from .execution import ExecutionRecord, PhaseSpan, StatusNote, StoredRecord, nothing


def log_task_status(event: TaskStatusEvent):
    """Log one task status transition. A headless workflow subscribes this
    callback (see Workflow.__init__). The TUI shows each change in its
    widgets instead."""
    quiet = event.status is TaskStatus.INITIALIZED or event.origin is Origin.SEED
    func = LOGGER.debug if quiet else LOGGER.info
    func(f"Task {event.key} updated to {event.status}")


class TaskStore(BaseStore):
    item_class = Task
    status_class = TaskStatus


class ExecutionRecordStore(TaskStore):
    """Store of the task execution records for one batch. Its status writes are a
    copy of the main store. It thus publishes them as execution events, which are
    scoped to the batch, and not as live task status. The store outlives the
    batch as history, so it keys by the identity key and holds TaskInfo values,
    never a task (see release_tasks). It publishes on the session bus, so one
    subscription covers every batch, past and future."""

    item_class = str

    def __init__(self, bus, batch_uuid, items, root_dir=None):
        super().__init__(bus, items)
        self.batch_uuid = batch_uuid
        # The project root, so the sweep labels a source the same way as the
        # live detail view (see TaskInfo.from_task).
        self.root_dir = root_dir
        self._records: dict[str, ExecutionRecord] = {}

    def register(self, task):
        self._records[task.identity_key] = ExecutionRecord(
            info=TaskInfo.from_task(task),
            store=self,
            code_version=settings.CODE_VERSION,
        )
        self[task.identity_key] = TaskStatus.READY_TO_PROCESS

    def capture(self, task):
        """Replace the stub of the task with a full capture. The sweep calls
        this outside every store write, which runs under the store lock."""
        record = self._records.get(task.identity_key)
        if record is not None:
            record.info = TaskInfo.from_task(task, full=True, root_dir=self.root_dir)

    def seed(self, batch_record, tasks, load_log, load_detail):
        """Fill the store from the outcomes of one BatchRecord. tasks holds the
        live tasks by identity key: a task that the workflow no longer has
        keeps its stored label alone. load_log(key) and load_detail(key) read
        the stored log lines and the stored detail of one task."""
        # A lazy import: the capture code imports the task package.
        from winslow.task.info import labeled_source_tree

        labels = batch_record.tasks or {}
        for index, (key, outcome) in enumerate((batch_record.outcomes or {}).items()):
            status = TaskStatus.__members__.get(outcome["status"])
            if status is None:
                continue
            self._records[key] = StoredRecord(
                info=TaskInfo.from_stored(
                    key,
                    labels.get(key, key),
                    index,
                    task=tasks.get(key),
                    parameters=outcome.get("parameters"),
                ),
                store=self,
                phases=tuple(PhaseSpan.from_stored(span) for span in outcome["phases"]),
                note=StatusNote(
                    status, outcome["signal_message"], outcome["signal_context"]
                ),
                # A batch from an older winslow has no version.
                code_version=outcome.get("code_version"),
                stored_last_log=outcome["last_log"],
                load_log=partial(load_log, key),
                load_detail=partial(load_detail, key),
                # The class alone: a record must not keep a task alive.
                load_source=(
                    partial(labeled_source_tree, type(tasks[key]), self.root_dir)
                    if key in tasks
                    else nothing
                ),
            )
            self.set(key, status, origin=Origin.SEED)

    def settle(self, task_key, status, message="", context=None):
        """Write the status of one record with the message and the context of
        its task signal (see ExecutionRecord.annotate). The note is bound
        before the status, so a reader that sees the status also finds them."""
        self._records[task_key].annotate(status, message, context)
        self[task_key] = status

    def get_record(self, task_key) -> ExecutionRecord:
        return self._records[task_key]

    @property
    def records(self):
        return tuple(self._records.values())

    def _publish(self, task_key, status, origin):
        self.bus.publish(
            ExecutionStatusEvent(
                task_key=task_key,
                status=status,
                batch_uuid=self.batch_uuid,
                origin=origin,
            )
        )

    def emit_log_appended(self, task_key, line):
        self.bus.publish(
            LogLineEvent(task_key=task_key, batch_uuid=self.batch_uuid, line=line)
        )
