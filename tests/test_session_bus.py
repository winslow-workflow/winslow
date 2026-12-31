"""The session bus contract: isolation of a raising subscriber, the close
sweep, the origin filter of the persistence subscriber, and the session-ended
dispatch after the durable writes. Dispatch order is undefined by design: a
test that needs determinism publishes its events one by one."""

from functools import partial
import logging
import threading
import time
from types import SimpleNamespace

import pytest

from winslow.bus import SessionBus
from winslow.conf import settings
from winslow.constants import Mode
from winslow.events import (
    ExecutionStatusEvent,
    Origin,
    SessionEndedEvent,
    TaskStatusEvent,
)
from winslow.exceptions import RegistrationError
from winslow.orchestrator import Orchestrator
from winslow.session import Session
from winslow.state import SessionPersistenceSubscriber
from winslow.task.status import TaskStatus

from harness import build_workflow, by_name, ready, run_batch


def test_a_raising_subscriber_does_not_stop_the_dispatch():
    bus = SessionBus()
    seen = []

    def boom(event):
        raise RuntimeError("boom")

    bus.subscribe(SessionEndedEvent, boom)
    bus.subscribe(SessionEndedEvent, seen.append)

    bus.publish(SessionEndedEvent(session_id="s"))

    assert seen == [SessionEndedEvent(session_id="s")]


class _PluginEvent:
    pass


def test_an_undeclared_event_refuses_loudly():
    bus = SessionBus()

    with pytest.raises(RegistrationError, match="_PluginEvent"):

        def ignore(event):
            pass

        bus.subscribe(_PluginEvent, ignore)
    with pytest.raises(RegistrationError, match="_PluginEvent"):
        bus.publish(_PluginEvent())


def test_a_subclass_extends_the_event_vocabulary():
    class PluginBus(SessionBus):
        event_classes = SessionBus.event_classes + (_PluginEvent,)

    bus = PluginBus()
    seen = []
    bus.subscribe(_PluginEvent, seen.append)

    event = _PluginEvent()
    bus.publish(event)

    assert seen == [event]


def test_close_is_idempotent_and_final():
    bus = SessionBus()
    seen = []
    bus.subscribe(SessionEndedEvent, seen.append)

    bus.close()
    bus.close()
    bus.publish(SessionEndedEvent(session_id="s"))

    assert seen == []
    with pytest.raises(RegistrationError):
        bus.subscribe(SessionEndedEvent, seen.append)


def test_the_persistence_subscriber_acts_only_on_run_writes(state_store):
    adapter = SessionPersistenceSubscriber(state_store, "sess-origin")
    try:
        adapter.on_task_status(
            TaskStatusEvent(key="k", status=TaskStatus.COMPLETED, origin=Origin.SEED)
        )
        adapter.flush()
        assert state_store.load_status_snapshots("sess-origin") == {}

        adapter.on_task_status(TaskStatusEvent(key="k", status=TaskStatus.COMPLETED))
        adapter.flush()
        assert set(state_store.load_status_snapshots("sess-origin")) == {"k"}
    finally:
        adapter.close()


def test_a_subscription_during_a_batch_receives_that_batch(e2e_repo):
    # The listener copy of the old runner froze the audience at batch start.
    # One bus subscription covers the running batch from the moment it lands.
    workflow = ready(build_workflow(e2e_repo, "my-workflow", Mode.TUI))
    alpha = by_name(workflow)["Alpha"]
    first_seen, late = [], []

    def second(event):
        late.append(event.batch_uuid)

    def first(event):
        if not first_seen:
            workflow.bus.subscribe(ExecutionStatusEvent, second)
        first_seen.append(event.batch_uuid)

    workflow.bus.subscribe(ExecutionStatusEvent, first)
    run_batch(workflow, [alpha])

    assert late
    assert set(late) == set(first_seen)


def test_session_ended_reaches_a_subscriber_after_the_archive(
    e2e_repo, state_store, mode
):
    workflow = build_workflow(e2e_repo, "my-workflow", mode)
    session = Session(workflow)
    workflow.check_pipeline_eligibility()
    workflow.init_state(state_store, origin="test")
    ended = []

    def record(event):
        # The open-manifest list at dispatch time proves that the durable
        # writes landed before the event.
        ended.append((event.session_id, state_store.list_open_manifests()))

    workflow.bus.subscribe(SessionEndedEvent, record)
    session.end()

    assert ended == [(session.session_id, [])]


def test_a_failed_state_write_runs_again(state_store, monkeypatch):
    monkeypatch.setattr(settings, "STATE_WRITE_RETRY_DELAYS", (0, 0))
    save = state_store.save_status_snapshot
    attempts = []

    def flaky(session_id, entry):
        attempts.append(entry.key)
        if len(attempts) < 3:
            raise OSError("store is away")
        save(session_id, entry)

    monkeypatch.setattr(state_store, "save_status_snapshot", flaky)
    adapter = SessionPersistenceSubscriber(state_store, "sess-retry")
    try:
        adapter.on_task_status(TaskStatusEvent(key="k", status=TaskStatus.COMPLETED))
        assert adapter.flush(timeout=5) is True
        assert attempts == ["k", "k", "k"]
        assert set(state_store.load_status_snapshots("sess-retry")) == {"k"}
    finally:
        adapter.close()


def _completed(key):
    return TaskStatusEvent(key=key, status=TaskStatus.COMPLETED)


def test_one_outage_waits_one_time_and_the_next_success_ends_it(
    state_store, monkeypatch
):
    monkeypatch.setattr(settings, "STATE_WRITE_RETRY_DELAYS", (0, 0))
    attempts, away = [], threading.Event()
    away.set()

    def store(session_id, entry):
        attempts.append(entry.key)
        if away.is_set():
            raise OSError("store is away")

    monkeypatch.setattr(state_store, "save_status_snapshot", store)
    adapter = SessionPersistenceSubscriber(state_store, "sess-outage")
    for key in ("a", "b", "c"):
        adapter.on_task_status(_completed(key))
    assert adapter.flush(timeout=5) is True
    assert attempts == ["a", "a", "a", "b", "c"]
    away.clear()
    adapter.on_task_status(_completed("d"))
    assert adapter.flush(timeout=5) is True
    away.set()
    attempts.clear()
    adapter.on_task_status(_completed("e"))
    adapter.close()
    assert attempts == ["e", "e", "e"]


def test_a_flush_ends_the_wait_of_a_retry(state_store, monkeypatch):
    monkeypatch.setattr(settings, "STATE_WRITE_RETRY_DELAYS", (60,))
    failed = threading.Event()

    def store(session_id, entry):
        if not failed.is_set():
            failed.set()
            raise OSError("store is away")

    monkeypatch.setattr(state_store, "save_status_snapshot", store)
    adapter = SessionPersistenceSubscriber(state_store, "sess-hurry")
    adapter.on_task_status(_completed("k"))
    assert failed.wait(5)
    assert adapter.flush(timeout=5) is True
    adapter.close()


def test_a_flush_gives_up_at_its_timeout(state_store, monkeypatch):
    release = threading.Event()

    def blocked_save(*args):
        release.wait(5)

    monkeypatch.setattr(state_store, "save_status_snapshot", blocked_save)
    adapter = SessionPersistenceSubscriber(state_store, "sess-slow")
    try:
        adapter.on_task_status(TaskStatusEvent(key="k", status=TaskStatus.COMPLETED))
        assert adapter.flush(timeout=0.05) is False
        release.set()
        assert adapter.flush(timeout=5) is True
    finally:
        adapter.close()


def test_the_shutdown_lands_the_queued_writes_of_every_session(
    state_store, monkeypatch
):
    save = state_store.save_status_snapshot

    def slow(session_id, entry):
        time.sleep(0.05)
        save(session_id, entry)

    monkeypatch.setattr(state_store, "save_status_snapshot", slow)
    adapters = {
        session_id: SessionPersistenceSubscriber(state_store, session_id)
        for session_id in ("sess-a", "sess-b")
    }
    sessions = [
        SimpleNamespace(
            session_id=session_id,
            workflow=SimpleNamespace(persistence_listener=adapter),
        )
        for session_id, adapter in adapters.items()
    ]
    try:
        for adapter in adapters.values():
            for key in ("k1", "k2"):
                adapter.on_task_status(
                    TaskStatusEvent(key=key, status=TaskStatus.COMPLETED)
                )
        Orchestrator._flush_state(
            SimpleNamespace(logger=logging.getLogger(__name__)),
            SimpleNamespace(sessions=partial(tuple, sessions)),
        )
        assert {
            session_id: set(state_store.load_status_snapshots(session_id))
            for session_id in adapters
        } == {"sess-a": {"k1", "k2"}, "sess-b": {"k1", "k2"}}
    finally:
        for adapter in adapters.values():
            adapter.close()
