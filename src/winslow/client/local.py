"""The in-process transport of the session port. LocalAppClient and
LocalSessionClient pass the dataclasses the core builds through unchanged
(see winslow.model)."""

import getpass
import os
import time
from dataclasses import asdict
from functools import partial
from typing import NamedTuple

import psutil

from winslow.conf import settings
from winslow.review import Producer, Reviewer, ReviewState, review_files, review_states
from winslow.cache import declared_entries
from winslow.client.base import AppClient, SessionClient
from winslow.exceptions import RequestError
from winslow.logger import (
    interactive_formatter,
    InteractiveLogHandler,
    get_task_dispatcher,
)
from winslow.access.permissions import LOCAL
from winslow.state import belongs_to_env
from winslow.task.context import get_execution_context
from winslow.task.status import ACTIVE_STATUSES, TaskStatus, unsatisfied
from winslow.model import (
    CachesPayload,
    CacheUpdatedEvent,
    CacheValueView,
    Descriptors,
    BatchOutcome,
    DependencyStatus,
    Runnability,
    EnvInfo,
    HostStats,
    ManifestInfo,
    RecordDetail,
    SessionLogEvent,
    SessionParams,
    SessionInfo,
    SessionSnapshot,
    TaskLogEvent,
)
from winslow.runner.base import uncalled_gate_results
from winslow.session import AppActionHandler


# The read calls no gate of a task in one of these statuses. A batch works on
# the task, or no run reaches its gates.
_NO_GATE_STATUSES = ACTIVE_STATUSES | {TaskStatus.SKIPPED}


def _review_state_values(states):
    """Return the states of a review_states call as a frozenset, or None for
    no filter. An empty list is refused: it can mean each state or no state,
    and a caller that reads no pair from it would decide that nothing waits."""
    if states is None:
        return None
    known = [state.value for state in ReviewState]
    is_list = isinstance(states, (list, tuple)) and bool(states)
    unknown = [state for state in states if state not in known] if is_list else []
    if not is_list or unknown:
        raise RequestError(
            f"review_states takes states as a list of one or more of {known}, got "
            f"{states!r} - name the states to keep, for example ['declined', "
            f"'limit'], or omit states for every state."
        )
    return frozenset(states)


class _LiveStatuses(NamedTuple):
    """One task, its dependencies, and the status of each from one snapshot
    of the store (see LocalSessionClient._live_statuses)."""

    task: object
    dependencies: tuple
    statuses: dict


def _dependency_rows(dependencies, statuses):
    return tuple(
        DependencyStatus(
            key=dep.identity_key,
            label=str(dep),
            status=statuses[dep].name,
            active=statuses[dep] in ACTIVE_STATUSES,
        )
        for dep in dependencies
    )


class CacheUpdateListener:
    """Collapse the five CacheListener callbacks into one CacheUpdatedEvent
    per name, handed to handler. The bridge and the local client share it."""

    def __init__(self, handler):
        self.handler = handler

    def on_entry_computed(self, info, previous_state):
        self.handler(CacheUpdatedEvent(cache_name=info.cache_name))

    def on_entries_invalidated(self, scope, dropped, trigger):
        for name in dropped:
            self.handler(CacheUpdatedEvent(cache_name=name))

    def on_eager_population_started(self, scope, entries):
        for name in entries:
            self.handler(CacheUpdatedEvent(cache_name=name))

    def on_eager_population_finished(self, scope, entries):
        for name in entries:
            self.handler(CacheUpdatedEvent(cache_name=name))

    def on_entry_error(self, scope, cache_name, entry_name, error):
        self.handler(CacheUpdatedEvent(cache_name=cache_name))


def _emit_session_log(handler, line):
    handler(SessionLogEvent(line=line))


def _emit_task_log(handler, task_key, line):
    handler(TaskLogEvent(task_key=task_key, line=line))


def process_user():
    """The name of the account that runs the process. A container that runs
    under a uid without a passwd entry gets the uid number."""
    try:
        return getpass.getuser()
    # Python 3.12 raises KeyError. Python 3.13 and later raise OSError.
    except (KeyError, OSError):
        return str(os.getuid())


class HostStatsSampler:
    """A custom cpu percent over a window of `interval` seconds, shared by
    every client. psutil.cpu_percent keeps its previous counters in a module
    global, so several clients reading at once would need a lock."""

    def __init__(self, interval=1.0, user=None):
        self.interval = interval
        self.user = user
        # (stamp, cpu counters at the stamp, stats of the window that ended there)
        self.window = (time.monotonic(), psutil.cpu_times(), None)

    def read(self):
        stamp, counters, stats = self.window
        now = time.monotonic()
        if stats is not None and now - stamp < self.interval:
            return stats
        fresh = psutil.cpu_times()
        total = sum(fresh) - sum(counters)
        idle = fresh.idle - counters.idle
        cpu_percent = round(100 * (total - idle) / total, 1) if total else 0.0
        stats = HostStats.sample(cpu_percent, self.user)
        # One tuple swap: a racing read computes the same window and wins nothing.
        self.window = (now, fresh, stats)
        return stats


class LocalAppClient(AppClient):
    """The dashboard scope over a live SessionRegistry. orchestrator and
    state_store serve descriptors, manifests, create and restore.

    host_user is the user of the host stats. The local TUI sets it. A served
    process keeps None, because its account does not identify the viewer."""

    def __init__(self, registry, orchestrator, state_store, host_user=None):
        self.registry = registry
        self.orchestrator = orchestrator
        self.state_store = state_store
        self.actions = AppActionHandler(orchestrator, state_store, registry)
        self.host_sampler = HostStatsSampler(user=host_user)

    def sessions(self):
        return tuple(
            SessionInfo.from_session(session) for session in self.registry.sessions()
        )

    def descriptors(self):
        return Descriptors.from_orchestrator(self.orchestrator)

    def manifests(self):
        return tuple(
            ManifestInfo.from_manifest(
                manifest, self.actions.scope_of(manifest.workflow_class)
            )
            for manifest in self.state_store.list_open_manifests()
            if manifest.session_id not in self.registry
            and belongs_to_env(manifest, settings.ENV)
        )

    def host_stats(self):
        return self.host_sampler.read()

    def environment(self):
        return EnvInfo(
            service=settings.SERVICE_NAME, name=settings.ENV, color=settings.env_color()
        )

    def permissions(self):
        return LOCAL

    def submit(self, spec, *args, **kwargs):
        return self.actions.submit(spec(*args, **kwargs))

    def session(self, session_id):
        return LocalSessionClient(self.registry.resolve(session_id))

    def subscribe_connection(self, handler):
        # The in-process transport has no connection to lose.
        pass


class LocalSessionClient(SessionClient):
    """One live session, in-process. The reads build the same dataclasses
    the serve handlers serialize. A subscription handler runs on the thread
    that publishes, like a bus subscriber."""

    def __init__(self, session):
        self.session = session
        # One teardown callable per active subscription. close() drains it.
        self._teardowns = {}

    @property
    def session_id(self):
        return self.session.session_id

    @property
    def _workflow(self):
        return self.session.workflow

    @property
    def permission_scope(self):
        return self.session.permission_scope

    # --- reads ---------------------------------------------------------------

    def snapshot(self):
        return SessionSnapshot.from_session(self.session)

    def _require_live(self):
        """The live task reads refuse once the session has ended, with the
        reason the serve edge serves (see Connection.handle_subscribe_task_log)."""
        if self.session.has_ended:
            raise RequestError(
                f"{self.session_id} has ended - its live task and cache "
                f"state is released."
            )

    def roster(self):
        self._require_live()
        workflow = self._workflow
        return tuple(workflow.task_info(task) for task in workflow.roster_tasks())

    def task_detail(self, task_key):
        self._require_live()
        task = self._resolve_task(task_key)
        return self._workflow.task_info(
            task, full=True, evaluate=True, root_dir=self._workflow.root_dir
        )

    def dependency_statuses(self, task_key):
        live = self._live_statuses(task_key)
        return _dependency_rows(
            [
                dep
                for dep in live.dependencies
                if live.statuses[dep] is not TaskStatus.SKIPPED
            ],
            live.statuses,
        )

    def runnability(self, task_key):
        # A step of a task already holds the execution context of its batch.
        if get_execution_context() is not None:
            raise RequestError(
                "runnability calls the gates of a task, and a step of a "
                "batch runs on this thread - call it outside the task code."
            )
        live = self._live_statuses(task_key)
        status = live.statuses[live.task]
        held = unsatisfied(live.dependencies, live.statuses)
        constraints, can_run = (
            uncalled_gate_results(live.task)
            if held or status in _NO_GATE_STATUSES
            else self._workflow.runner.gate_results(live.task)
        )
        return Runnability(
            key=live.task.identity_key,
            status=status.name,
            dependencies=_dependency_rows(held, live.statuses),
            constraints=constraints,
            can_run=can_run,
        )

    def _live_statuses(self, task_key):
        """Return one task, its dependencies in pipeline order, and the status
        of each of these tasks. One snapshot of the store gives each status. A
        batch that writes during the read thus does not mix two moments."""
        self._require_live()
        task = self._resolve_task(task_key)
        current = self._workflow.store.current
        dependencies = tuple(sorted(task.dependent_tasks, key=lambda dep: dep._index))
        return _LiveStatuses(
            task,
            dependencies,
            {each: current[each.identity_key] for each in (task, *dependencies)},
        )

    def review_files(self, task_key):
        self._require_live()
        return review_files(self._resolve_task(task_key))

    def review_states(self, states=None, producer=None, reviewer=None):
        self._require_live()
        return review_states(
            self._workflow.tasks,
            states=_review_state_values(states),
            producer=self._resolve_review_task(producer, Producer),
            reviewer=self._resolve_review_task(reviewer, Reviewer),
        )

    def _resolve_review_task(self, task_key, mixin):
        """Return the task of the key, or None for no key. A key of a task of
        another kind is refused. An empty answer to it would say that no pair
        waits, which a caller with a wrong key must not read."""
        if task_key is None:
            return None
        task = self._resolve_task(task_key)
        if not isinstance(task, mixin):
            kind = mixin.__name__
            raise RequestError(
                f"review_states takes the key of a {kind} as {kind.lower()}, and "
                f"{task_key!r} is {task}, which is no {kind} - pass the key of a "
                f"{kind} task, or omit {kind.lower()} for the pairs of every {kind}."
            )
        return task

    def _resolve_task(self, task_key):
        try:
            return self._workflow.task_index.resolve(task_key)
        except KeyError as exc:
            raise RequestError(exc.args[0]) from None

    def record_detail(self, batch_uuid, task_key):
        return RecordDetail.from_record(self._record(batch_uuid, task_key))

    def history(self, limit=None, before=None):
        # None arrives from an omitted wire field. The default lives here.
        limit = settings.HISTORY_PAGE_SIZE if limit is None else limit
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise RequestError(
                f"history takes an int limit of 1 or more, got {limit!r} - omit it for "
                f"the default page of {settings.HISTORY_PAGE_SIZE} batches."
            )
        batches = self._workflow.runner.batches
        if before is not None:
            uuids = [batch.uuid for batch in batches]
            if before not in uuids:
                raise RequestError(
                    f"batch {before!r} is not in the history of {self.session_id} "
                    f"- pass the uuid of a row that history returned."
                )
            batches = batches[: uuids.index(before)]
        return tuple(self._outcome(batch) for batch in batches[-limit:])

    def _outcome(self, batch):
        store = self._workflow.runner.record_store(batch.uuid)
        return BatchOutcome.from_batch(batch, store)

    def batch(self, batch_uuid=None):
        return self._outcome(self._batch(batch_uuid))

    def batch_completed(self, batch_uuid):
        return self._batch(batch_uuid).completed_at is not None

    def _batch(self, batch_uuid):
        runner = self._workflow.runner
        # None arrives from an omitted wire field. It names the latest batch.
        if batch_uuid is None:
            batches = runner.batches
            if not batches:
                raise RequestError(
                    f"{self.session_id} has no batch yet - submit run_tasks or "
                    f"check_tasks, then read the batch again."
                )
            return batches[-1]
        batch = runner.get_batch(batch_uuid)
        if batch is None:
            raise RequestError(
                f"batch {batch_uuid!r} is not in the history of "
                f"{self.session_id} - read history for the batch uuids."
            )
        return batch

    def log_tail(self, batch_uuid, task_key, limit=None):
        # None arrives from an omitted wire field. The default lives here.
        return self._record(batch_uuid, task_key).log_tail(
            200 if limit is None else limit
        )

    def _record(self, batch_uuid, task_key):
        store = self._workflow.runner.record_store(batch_uuid)
        if store is None:
            raise RequestError(
                f"batch {batch_uuid!r} keeps no records in this session."
            )
        try:
            return store.get_record(task_key)
        except KeyError:
            raise RequestError(
                f"task {task_key!r} is not in the roster of batch {batch_uuid!r}."
            ) from None

    def caches(self):
        # Workflow.caches raises for an ended session. Its message becomes
        # the refusal reason.
        try:
            return CachesPayload.from_workflow(self._workflow).caches
        except ValueError as exc:
            raise RequestError(str(exc)) from None

    def cache_value(self, cache_name, entry_name):
        try:
            cache = self._workflow.get_cache(cache_name)
        except ValueError as exc:
            raise RequestError(str(exc)) from None
        if cache is None:
            raise RequestError(f"{cache_name!r} names no cache of this session.")
        if entry_name not in declared_entries(type(cache)):
            raise RequestError(f"{cache} has no entry {entry_name!r}.")
        return CacheValueView.from_entry(cache, entry_name)

    def apply_filter(self, query, scope="tasks"):
        try:
            return self._workflow.filter_keys(query, scope=scope)
        except ValueError as exc:
            raise RequestError(str(exc)) from None

    def batch_options(self):
        return asdict(self._workflow.batch_options)

    def session_params(self):
        return SessionParams.from_workflow(self._workflow)

    # --- subscriptions ---------------------------------------------------------

    def subscribe(self, topic, handler):
        key = (topic, handler)
        if key in self._teardowns:
            return
        workflow = self._workflow
        if topic is CacheUpdatedEvent:
            listener = CacheUpdateListener(handler)
            workflow.add_cache_listener(listener)
            teardown = partial(workflow.remove_cache_listener, listener)
        elif topic is SessionLogEvent:
            # The default formatter is INTERACTIVE: a full log view carries
            # timestamps. Only an inline cell uses the short form.
            log_handler = InteractiveLogHandler(partial(_emit_session_log, handler))
            workflow.logger.addHandler(log_handler)
            teardown = partial(workflow.logger.removeHandler, log_handler)
        else:
            workflow.subscribe(topic, handler)
            teardown = partial(workflow.unsubscribe, topic, handler)
        self._teardowns[key] = teardown

    def unsubscribe(self, topic, handler):
        teardown = self._teardowns.pop((topic, handler), None)
        if teardown is not None:
            teardown()

    def subscribe_task_log(self, task_key, handler):
        key = (TaskLogEvent, task_key, handler)
        if key in self._teardowns:
            return self._backlog(task_key)
        task = self._resolve_task(task_key)
        log_handler = InteractiveLogHandler(partial(_emit_task_log, handler, task_key))
        dispatcher = get_task_dispatcher()
        # The listener attaches before the backlog read, so a line in that
        # window duplicates rather than disappears.
        dispatcher.add_listener(task.log_key, log_handler)
        self._teardowns[key] = partial(
            dispatcher.remove_listener, task.log_key, log_handler
        )
        return self._backlog(task_key)

    def _backlog(self, task_key):
        task = self._resolve_task(task_key)
        backlog = get_task_dispatcher().buffered(task.log_key)
        formatter = interactive_formatter()
        return tuple(formatter.format(record) for record in backlog)

    def unsubscribe_task_log(self, task_key, handler):
        teardown = self._teardowns.pop((TaskLogEvent, task_key, handler), None)
        if teardown is not None:
            teardown()

    def close(self):
        """Disconnect every subscription of this client (see EventBridge.detach)."""
        while self._teardowns:
            _, teardown = self._teardowns.popitem()
            teardown()

    # --- actions ----------------------------------------------------------------

    def submit(self, spec, *args, **kwargs):
        # The unguarded submit keeps the traceback of an in-process bug
        # (see ActionHandler.submit_guarded).
        return self.session.actions.submit(spec(*args, **kwargs))
