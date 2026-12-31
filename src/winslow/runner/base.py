from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from functools import partial
from itertools import zip_longest

from winslow.task import TaskStatus
from winslow._base import _Base
from winslow.logger import LOGGER
from winslow.review import Reviewer, is_review_task

from winslow.exceptions import (
    ConstraintRejection,
    TaskBlock,
    TaskFailure,
    TaskActionRequired,
    TaskSignal,
    IllegalTaskOutcomeError,
)

from winslow.task.status import (
    ACTIVE_STATUSES,
    PASSING_STATUSES,
    CHECKABLE_STATUSES,
    UNSATISFIED_STATUSES,
    unsatisfied,
)
from winslow.task.context import (
    TaskExecutionContext,
    scoped_execution_context,
    LogContext,
    scoped_log_context,
)

from winslow.events import Origin
from winslow.util import execute_in_threads
from winslow.cache import batch_cache, reset_phase_cache
from winslow.model import GateResult
from winslow.util import new_uuid
from winslow.exceptions import error_text, rejection_direction
from winslow.telemetry import emit_task_error, emit_unscoped_error

from .execution import (
    ExecutionAction,
    ExecutionBatch,
    ExecutionPhase,
    ExecutionStatus,
)


# A task with one of these statuses has no answer of a check: it was never
# checked in this session, its batch stopped, or its answer is not trusted.
_UNCHECKED_STATUSES = frozenset(
    (
        TaskStatus.INITIALIZED,
        TaskStatus.READY_TO_PROCESS,
        TaskStatus.STALE,
        TaskStatus.ABORTED,
    )
)


def _reason(signal):
    """Return the message and the context of a task signal as the keyword
    arguments of set_status. A signal class with its own constructor can lack
    the context attribute."""
    return {"message": str(signal), "context": getattr(signal, "context", None)}


def _illegal_signal(signal, phase):
    """Return the message for a task signal that is not legal in the phase.
    The message tells the author what to correct."""
    message = f"{type(signal).__name__} is not a legal signal during {phase}"
    if isinstance(signal, ConstraintRejection):
        return f"{message} - {rejection_direction('a constraint list')}"
    return message


def _gate_outcome(gate):
    """Call one gate and return its outcome as a value. The outcome is the
    bool of the result, or the exception that the gate raised.

    A sys.exit() in a gate is a BaseException. The thread that serves the read
    must not stop on it."""
    try:
        return bool(gate())
    except (SystemExit, Exception) as e:
        return e


def _until_held(outcomes):
    """Yield each outcome up to the first that is not a pass, and that one
    too. The runner stops at the same gate."""
    for outcome in outcomes:
        yield outcome
        if outcome is not True:
            return


def _gate_result(name, outcome):
    """Return the GateResult of one outcome of a gate. None is the outcome of
    a gate that the read did not call."""
    match outcome:
        case None:
            return GateResult(name)
        case bool():
            return GateResult(name, passed=outcome)
        case TaskBlock():
            return GateResult(name, passed=False, **_reason(outcome))
        case TaskSignal():
            return GateResult(
                name, error=_illegal_signal(outcome, ExecutionPhase.RUNNABILITY)
            )
        case _:
            return GateResult(
                name,
                error=error_text(outcome),
            )


def _gate_results(gates, outcomes):
    """Return the results of the runnability constraints, and the result of
    can_run. can_run is the last gate (see Task._runnability_gates). A gate
    with no outcome was not called."""
    *constraints, can_run = (
        _gate_result(name, outcome)
        for (name, _), outcome in zip_longest(gates, outcomes)
    )
    return tuple(constraints), can_run


def uncalled_gate_results(task):
    """Return the gate results of a task whose gates must not be called now
    (see BaseRunner.gate_results)."""
    return _gate_results(task._runnability_gates(), ())


def _is_defect(outcome):
    """A block is a legal answer of a gate. Each other exception is a defect
    of the gate."""
    return isinstance(outcome, BaseException) and not isinstance(outcome, TaskBlock)


class BaseRunner(_Base):
    # A stop request sets an event on the batch and writes no status, so a
    # wait cannot end on its own. Each wait ends after this many seconds and
    # the loop reads the event between the slices (see ExecutionBatch.request_stop).
    TASK_DEPENDENCY_STOP_POLL_SECONDS = 0.5

    def __init__(
        self,
        orchestrator_config,
        workflow,
        store,
        workflow_config,
        batch_options,
        logger=LOGGER,
    ):
        super().__init__(orchestrator_config)
        self.workflow = workflow
        self.store = store
        self.logger = logger
        self.workflow_config = workflow_config
        # The session baseline, seeded from the CLI. A submit can carry its
        # own options; a batch without them snapshots this (see BatchOptions).
        self.batch_options = batch_options
        # On the base class, so both runners share it. Callers look up a batch
        # through get_batch and batches.
        self._execution_batches_map = {}
        # Identity keys of the tasks that ran in this workflow. Used for marking
        # tasks as COMPLETED_PREVIOUSLY vs COMPLETED (see _check_task_success).
        self._run_attempted = set()

    def _new_execution_context(self, batch_uuid, options=None):
        """Snapshot the options of this batch: the submit's own, or the
        session baseline. History shows the options that the batch used."""
        o = options or self.batch_options
        return TaskExecutionContext(
            batch_uuid=batch_uuid,
            dry_run=o.dry_run,
            force_run=o.force_run,
            force_success=o.force_success,
            disable_concurrency=o.disable_concurrency,
        )

    def gate_results(self, task):
        """Call the gates of a run of the task, in the order of the run. Return
        the results of the runnability constraints, and the result of can_run.
        This method writes no status."""
        gates = task._runnability_gates()
        outcomes = self._gate_outcomes(gates)
        for defect in filter(_is_defect, outcomes):
            self._report_gate_defect(task, defect)
        return _gate_results(gates, outcomes)

    def _gate_outcomes(self, gates):
        """Call the gates outside a batch, up to the first that does not pass.

        The gates get an execution context with the session baseline and a uuid
        of their own. A transient value of a gate thus stays out of the cache
        of each batch, and the exit of the block drops it."""
        probe = new_uuid()
        with (
            batch_cache(probe),
            scoped_execution_context(self._new_execution_context(probe)),
        ):
            return tuple(_until_held(_gate_outcome(gate) for _, gate in gates))

    def _report_gate_defect(self, task, defect):
        task.logger.error(
            f"A runnability gate of {task} raised outside a batch", exc_info=defect
        )
        emit_unscoped_error(
            defect,
            workflow_name=self.workflow.instance_name,
            session_id=self.workflow.session_id,
            workflow_instance=str(self.workflow),
            workflow_class=type(self.workflow).__name__,
        )

    def _execution_context_for(self, batch_uuid):
        return self._execution_batches_map[batch_uuid].execution_context

    def has_run(self, task):
        return task.identity_key in self._run_attempted

    def get_batch(self, batch_uuid):
        """Return the batch with this uuid, or None when the runner holds no
        batch under it."""
        return self._execution_batches_map.get(batch_uuid)

    @property
    def batches(self):
        # A copy, so iteration survives a map update from another thread.
        return list(self._execution_batches_map.values())

    def record_store(self, batch_uuid):
        """Return the execution record store of this batch, or None when the
        runner keeps no records."""
        return None

    def record_stores(self):
        """Return the execution record stores, in batch creation order."""
        return []

    @property
    def active_batches(self):
        return [b for b in self.batches if b.completed_at is None]

    def release_batch_errors(self):
        """Replace the error of each retained batch with a value-only copy, so
        nothing on it keeps a task alive (see ExecutionBatch.release_error)."""
        for batch in self.batches:
            batch.release_error()

    def _log_context(self, task, batch_uuid):
        return LogContext(
            session_id=self.workflow.session_id,
            workflow_name=self.workflow.instance_name,
            workflow_instance=str(self.workflow),
            task_name=task.instance_name,
            task_instance=str(task),
            batch_uuid=batch_uuid,
            task_key=task.log_key,
        )

    @contextmanager
    def task_log_scope(self, task, batch_uuid):
        """In this scope the log records of the task carry the full context
        stamps. A subclass can extend the scope, for example to copy the records
        into the execution record of the batch."""
        with scoped_log_context(self._log_context(task, batch_uuid)):
            yield

    @contextmanager
    def task_scope(self, task, batch_uuid, phase):
        """Each step of a task runs in this wrapper.

        The scopes, from the outside in:

            task_log_scope                 # stamps the log records, so the
                                           # tracebacks below reach the
                                           # execution record of the batch
              scoped_execution_context     # resolves the flags and the
                                           # transient properties
                reset_phase_cache          # only when the phase is a
                                           # checkability gate
                  yield                    # the step body

        Cache lifecycle: each checkability gate opens a logical pass, and
        the phases after the gate inherit its cache. A value that the gate
        materialized is reused downstream, never calculated again, because
        a second calculation can disagree with the decision. The post-run
        gate opens a new pass: completion is verified against the state
        after the run (see TransientProperty for a full trace).

        The handlers below convert the escapes of the step body into ERROR:
        sys.exit, an illegal task signal, and any other exception. They also
        report the error to the telemetry hook, even when reraise_errors is
        set. The paths upstream must not report the exception again (see
        telemetry.py).
        """
        with self.task_log_scope(task, batch_uuid):
            try:
                with scoped_execution_context(
                    self._execution_context_for(batch_uuid)
                ) as ctx:
                    if phase.resets_cache:
                        reset_phase_cache(task, batch_uuid)
                    yield ctx
            except SystemExit as e:
                # A sys.exit() in task code escapes as a BaseException. It aborts
                # the batch and leaves the task in RUNNING. This handler prevents
                # that. KeyboardInterrupt is not caught here, because Ctrl-C must
                # still abort the batch.
                task.logger.error(
                    f"task called sys.exit({e.code}); treating as error", exc_info=True
                )
                self.set_status(task, TaskStatus.ERROR, batch_uuid)
                self.logger.error(f"{task} called sys.exit({e.code}) - marked errored")
                emit_task_error(self.workflow, task, e, batch_uuid, phase)

                if self.orchestrator_config.reraise_errors:
                    raise
            except TaskSignal as e:
                # A signal that arrives here escaped every handler in the body of
                # the step. The hook raised a signal that is not legal for this
                # step, for example skip outside eligibility. The outcome is
                # ERROR, as for any defect, but the message tells the author what
                # to correct.
                msg = _illegal_signal(e, phase)
                task.logger.error(msg, exc_info=True)
                self.set_status(task, TaskStatus.ERROR, batch_uuid)
                self.logger.error(f"{task}: {msg} - marked errored")
                emit_task_error(self.workflow, task, e, batch_uuid, phase)

                if self.orchestrator_config.reraise_errors:
                    # Do not raise the signal again. A handler upstream would
                    # accept it as legal flow control.
                    raise IllegalTaskOutcomeError(msg) from e
            except Exception as e:
                task.logger.error(e, exc_info=True)
                self.set_status(task, TaskStatus.ERROR, batch_uuid)
                self.logger.error(
                    f"{task} errored: {e} (full traceback visible in task logs)"
                )
                emit_task_error(self.workflow, task, e, batch_uuid, phase)

                if self.orchestrator_config.reraise_errors:
                    raise

    def set_status(
        self, task, status, batch_uuid, origin=Origin.RUN, message="", context=None
    ):
        """Write the status of the task. message says why: the text of a task
        signal, or the reason of the runner for a block. context is the
        structured data of the task signal. The interactive runner keeps both
        on the execution record (see TaskOutcome)."""
        # The current runners abort on ERROR, but a custom runner may
        # introduce retry logic in a batch. An errored task can then run
        # again in the same batch, and the RUNNING write must reset the flag.
        batch = self._execution_batches_map.get(batch_uuid)
        if batch is not None:
            if status is TaskStatus.RUNNING:
                batch.errored.discard(task.identity_key)
            elif status is TaskStatus.ERROR:
                batch.errored.add(task.identity_key)
        # A seed write stamps SEED: a fresh stamp would move checked_at
        # without a probe (see SessionPersistenceSubscriber).
        self.store.set(task, status, origin=origin)

    def seed_batches(self, records):
        """Fill the history from the stored records (see Workflow.seed_from_state).
        A record that a dead process left open becomes INTERRUPTED. The close
        stamp keeps that status for the next restore."""
        for record in records:
            closed = (
                record
                if record.closed_status is not None
                else replace(
                    record,
                    closed_status=ExecutionStatus.INTERRUPTED.name,
                    # The death time of the process is not known, so the batch
                    # closes on its open stamp. completed_at must not stay None:
                    # that marks a batch as active (see active_batches).
                    completed_at=record.created_at,
                )
            )
            batch = self._stored_batch(closed)
            self._execution_batches_map[batch.uuid] = batch
            self._register_seeded_batch(batch, closed)
            if closed is record:
                continue
            try:
                self.workflow.persistence_listener.save_batch(closed)
            except Exception:
                # A lost close stamp only re-seeds the batch on the next
                # restore. A raise here ends the restore itself.
                self.logger.error(
                    f"Could not close the seeded record of batch "
                    f"{record.batch_uuid[:8]}",
                    exc_info=True,
                )

    @classmethod
    def _stored_batch(cls, record):
        """The ExecutionBatch of one closed record."""
        options = record.execution_options
        batch = ExecutionBatch(
            uuid=record.batch_uuid,
            action=ExecutionAction[record.action],
            created_at=datetime.fromtimestamp(record.created_at),
            task_count=record.task_count,
            status=ExecutionStatus[record.closed_status],
            user=record.user,
            credential=record.credential,
            credential_id=record.credential_id,
            # The stored snapshot restores the flag pills of the history
            # card, which reads the context fields.
            execution_context=(
                TaskExecutionContext(batch_uuid=record.batch_uuid, **options)
                if options is not None
                else None
            ),
            completed_at=datetime.fromtimestamp(record.completed_at),
        )
        if record.error is not None:
            batch.record_error(RuntimeError(record.error))
        return batch

    def _register_seeded_batch(self, batch, record):
        """The interactive runner adds the record store of the batch, which
        the history pane reads. The headless runner keeps no record stores."""

    def _mirror_batch_status(self, task, status, batch_uuid):
        """Copy the status from the task store to the batch store when the task
        was not processed, for example when it was already completed."""

    def _stop_requested(self, batch_uuid):
        return False

    def _check_task_runnability(self, task, batch_uuid):
        self.logger.debug(f"Checking runnability: {task}")
        self.set_status(task, TaskStatus.CHECKING_RUNNABILITY, batch_uuid)

        with self.task_scope(task, batch_uuid, ExecutionPhase.RUNNABILITY):
            try:
                result = task._evaluate_can_run()
                status = TaskStatus.READY_TO_RUN if result else TaskStatus.BLOCKED
                self.set_status(task, status, batch_uuid)
            except TaskBlock as e:
                task.logger.error(e)
                self.set_status(task, TaskStatus.BLOCKED, batch_uuid, **_reason(e))

    def _check_task_eligibility(self, task, _):  # The signature matches _batch_call
        # This does not run in task_scope. An eligibility check that fails must
        # abort the workflow init (see Task._check_eligibility) and must not
        # become a silent ERROR.
        self.set_status(task, TaskStatus.CHECKING_ELIGIBILITY, None)
        result = task._check_eligibility(logger=self.logger)
        self.set_status(
            task,
            TaskStatus.READY_TO_PROCESS if result else TaskStatus.SKIPPED,
            None,
        )

    def _refuse_ineligible(self, task):
        if self.store[task] is TaskStatus.SKIPPED:
            self.logger.debug(f"{task} is SKIPPED (ineligible) - not touching it.")
            return True
        return False

    def _force_success(self, task, ctx, batch_uuid):
        """If force_success is set, mark a checkable task FORCE_SUCCESS and do
        not run its checks. Return True if this method handled the task."""
        if not ctx.force_success:
            return False
        if self.store[task] in CHECKABLE_STATUSES:
            self.set_status(task, TaskStatus.FORCE_SUCCESS, batch_uuid)
        return True

    def _check_task_success(self, task, batch_uuid, phase=ExecutionPhase.CHECK):
        if self._refuse_ineligible(task):
            return

        if self._force_success(
            task, self._execution_context_for(batch_uuid), batch_uuid
        ):
            return

        if self._blocked_on_producers(task, batch_uuid):
            return

        self.logger.debug(f"Checking success: {task}")

        self.set_status(task, TaskStatus.CHECKING_COMPLETION, batch_uuid)

        with self.task_scope(task, batch_uuid, phase.checkability):
            # The gate can only block. fail, skip and action_required defeat its
            # purpose, which is to prevent a false FAILED. This handler accepts
            # only block. Each other signal goes to the illegal-signal handler in
            # task_scope.
            try:
                if not task._evaluate_can_check():
                    self.set_status(task, TaskStatus.BLOCKED, batch_uuid)
                    return
            except TaskBlock as e:
                task.logger.error(e)
                self.set_status(task, TaskStatus.BLOCKED, batch_uuid, **_reason(e))
                return

        # A gate that errored must stay ERROR. A check after it could pass and
        # show the task as completed, although the gate did not answer.
        if self.store[task] is TaskStatus.ERROR:
            return

        with self.task_scope(task, batch_uuid, phase):
            try:
                result = task._evaluate_check()

                if result:
                    # A check that passes does not remove a defect. A task that
                    # errored after its last run attempt stays flagged.
                    batch = self._execution_batches_map.get(batch_uuid)
                    flagged = batch is not None and task.identity_key in batch.errored
                    if flagged:
                        stat = TaskStatus.COMPLETED_WITH_ERROR
                    elif task.is_noop or self.has_run(task):
                        stat = TaskStatus.COMPLETED
                    else:
                        stat = TaskStatus.COMPLETED_PREVIOUSLY
                else:
                    stat = TaskStatus.FAILED
                self.set_status(task, stat, batch_uuid)
            except TaskBlock as e:
                task.logger.error(e)
                self.set_status(task, TaskStatus.BLOCKED, batch_uuid, **_reason(e))
            except TaskActionRequired as e:
                task.logger.info(str(e))
                self.set_status(
                    task, TaskStatus.ACTION_REQUIRED, batch_uuid, **_reason(e)
                )
            except TaskFailure as e:
                task.logger.error(e)
                self.set_status(task, TaskStatus.FAILED, batch_uuid, **_reason(e))

    def _settle(self, tasks, batch_uuid):
        """Give each task the answer of a check. Check each task that has none,
        then wait for the tasks that another thread processes. The wait is in
        short slices, so a stop request is noticed."""
        unchecked = [task for task in tasks if self.store[task] in _UNCHECKED_STATUSES]
        self._check_tasks(unchecked, batch_uuid)
        is_settled = partial(self._are_settled, tasks)
        while not self._stop_requested(batch_uuid) and not self.store.wait_for_state(
            is_settled, timeout=self.TASK_DEPENDENCY_STOP_POLL_SECONDS
        ):
            pass

    def _are_settled(self, tasks):
        return not any(self.store[task] in ACTIVE_STATUSES for task in tasks)

    def _blocked_on_producers(self, task, batch_uuid):
        """Block a reviewer when a producer that it reviews is not complete, and
        return True. A reviewer reviews only work that is done. The producers
        are settled first, as the dependencies of a run are: a producer with
        that no check answered yet is checked, and an active producer is
        waited for."""
        if not isinstance(task, Reviewer):
            return False
        self._settle(task.reviewed_tasks, batch_uuid)
        statuses = [
            (producer, self.store[producer]) for producer in task.reviewed_tasks
        ]
        waiting = [
            (p, status) for p, status in statuses if status in UNSATISFIED_STATUSES
        ]
        if not waiting:
            return False
        names = ", ".join(f"{producer} ({status})" for producer, status in waiting)
        message = f"waiting for producers: {names}"
        with self.task_log_scope(task, batch_uuid):
            task.logger.info(message)
        self.set_status(
            task,
            TaskStatus.BLOCKED,
            batch_uuid,
            message=message,
            context={"tasks": [producer.identity_key for producer, _ in waiting]},
        )
        return True

    def _run_task(self, task, batch_uuid):
        with self.task_scope(task, batch_uuid, ExecutionPhase.RUN) as ctx:
            self.set_status(task, TaskStatus.RUNNING, batch_uuid)

            if ctx.dry_run:
                self.logger.info(f"Dry-running: {task}")
                task.dry_run()
            else:
                self.logger.info(f"Running {task}")
                # Before run(), so a run that raises still counts as an attempt.
                self._run_attempted.add(task.identity_key)
                task.run()
            self.set_status(task, TaskStatus.RUN_FINISHED, batch_uuid)

    def _batch_call(self, method, tasks, batch_uuid, *args):
        if self._concurrency_disabled(batch_uuid):
            for task in tasks:
                method(task, batch_uuid, *args)
        else:
            execute_in_threads(method, [(t, batch_uuid, *args) for t in tasks])

    def _concurrency_disabled(self, batch_uuid):
        # Eligibility runs before the batch (batch_uuid is None) and has no
        # snapshot, so read the live options. In a batch, read the snapshot of
        # the batch to stay consistent.
        if batch_uuid is None:
            return self.batch_options.disable_concurrency
        return self._execution_context_for(batch_uuid).disable_concurrency

    def _check_tasks(self, tasks, batch_uuid):
        parallel = [t for t in tasks if t.can_check_parallel]
        serial = [t for t in tasks if not t.can_check_parallel]
        if parallel:
            self.logger.debug(f"Checking in parallel: {parallel}")
            self._batch_call(self._check_task_success, parallel, batch_uuid)
        if serial:
            self.logger.debug(f"Checking serially: {serial}")
            for task in serial:
                self._check_task_success(task, batch_uuid)

    def check_eligibility(self, tasks):
        self._batch_call(
            self._check_task_eligibility,
            tasks,
            None,
        )

    def _any_settled(self, deps):
        return any(self.store[dep] not in ACTIVE_STATUSES for dep in deps)

    def check_dependencies(self, task, batch_uuid=None, checked_deps=frozenset()):
        self.set_status(task, TaskStatus.CHECKING_DEPENDENCIES, batch_uuid)
        self._resolve_dependencies(task.dependent_tasks, batch_uuid, checked_deps)

    def _resolve_dependencies(self, deps, batch_uuid, checked_deps=frozenset()):
        # checked_deps holds the dependencies the group pre-pass probed, which
        # the store does not show. An active dependency belongs to another
        # thread: the loop waits for it in short slices, so a stop request is noticed.

        # TODO: raise a timeout here

        candidates = [dep for dep in deps if self.store[dep] in UNSATISFIED_STATUSES]

        wait_for, good_to_check = [], []

        for dep in candidates:
            stat = self.store[dep]

            if stat in ACTIVE_STATUSES:
                wait_for.append(dep)
            elif dep not in checked_deps:
                good_to_check.append(dep)

        while wait_for or good_to_check:
            if good_to_check:
                self.logger.debug(f"Processing ready tasks: {good_to_check}")
                self._check_tasks(good_to_check, batch_uuid)
                good_to_check = []

            if wait_for:
                self.logger.debug(f"Waiting for active tasks: {wait_for}")
                if self._stop_requested(batch_uuid):
                    break
                self.store.wait_for_state(
                    partial(self._any_settled, wait_for),
                    timeout=self.TASK_DEPENDENCY_STOP_POLL_SECONDS,
                )

                still_waiting = []
                for dep in wait_for:
                    stat = self.store[dep]
                    if stat in ACTIVE_STATUSES:
                        still_waiting.append(dep)
                    elif stat in UNSATISFIED_STATUSES and dep not in checked_deps:
                        good_to_check.append(dep)

                wait_for = still_waiting

    def process_task(self, task, batch_uuid, checked_deps=frozenset()):
        """
        The steps of a task, in order:

        - If force_success is set and force_run is not, mark the task
          FORCE_SUCCESS and stop. No check, dependency, runnability or run step
          occurs. This applies where a check would run, which is a checkable
          status. An ineligible (skipped) task is thus not touched. If force_run
          is also set, force_run has priority: the task runs and the final check
          applies force_success.
        - The initial success check. It is omitted if force_run is set.
        - The runnability check.
        - The dependency check.
        - The run or the dry run.
        - The success check again.
        """
        if self._refuse_ineligible(task):
            return

        ctx = self._execution_context_for(batch_uuid)

        # force_run has priority: run the task. The final check after the run
        # applies force_success.
        if not ctx.force_run and self._force_success(task, ctx, batch_uuid):
            return

        dependencies = task.dependent_tasks

        if ctx.force_run:
            self.logger.info(f"FORCE RUN: Skipping initial completion check for {task}")
        # STALE is not a passing status, so an untrusted success falls
        # through to the completion check and re-probes. A review task
        # always checks again, because its review files can change.
        elif (status := self.store[task]) in PASSING_STATUSES and not is_review_task(
            task
        ):
            self.logger.debug(f"{task} is already marked as {status}")
            self._mirror_batch_status(task, status, batch_uuid)
            return
        else:
            self._check_task_success(task, batch_uuid, ExecutionPhase.PRE_RUN_CHECK)
            # Run only after a verified "not complete", which is FAILED. This is
            # an allowlist and not a blocklist. BLOCKED, ERROR and
            # ACTION_REQUIRED do not confirm that a run is safe. A run without
            # that confirmation can break idempotency.
            if self.store[task] is not TaskStatus.FAILED:
                return

        self.check_dependencies(task, batch_uuid, checked_deps)

        failed_deps = unsatisfied(dependencies, self.store)

        if failed_deps:
            names = ", ".join(f"{dep} ({self.store[dep]})" for dep in failed_deps)
            msg = (
                f"Cannot run {task} - {len(failed_deps)} dependencies are "
                f"failing: {names}."
            )
            self.set_status(task, TaskStatus.BLOCKED, batch_uuid, message=msg)
            raise TaskBlock(msg)

        # This runs after the dependency check, because the runnability check can
        # depend on the effects of the completed dependencies.
        self._check_task_runnability(task, batch_uuid)

        # A runnability check that errored must stay ERROR. The TaskBlock
        # handlers upstream must not change it to BLOCKED.
        if self.store[task] is TaskStatus.ERROR:
            return

        if self.store[task] is not TaskStatus.READY_TO_RUN:
            raise TaskBlock(
                f"{task} is not marked as {TaskStatus.READY_TO_RUN} - aborting."
            )

        self._run_task(task, batch_uuid)

        if self.store[task] is TaskStatus.ERROR:
            return

        self._check_task_success(task, batch_uuid, ExecutionPhase.POST_RUN_CHECK)
