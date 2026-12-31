"""The session port, slice four: the wire transport, black-box against a
served process. RemoteAppClient and RemoteSessionClient answer the same
DTOs the local adapter hands through, the subscriptions relay the protocol
frames as model events, and a dropped connection reconnects, resubscribes
and heals its subscribers from the recovery snapshot."""

import threading
import time
from functools import partial

import pytest
import uvicorn

from winslow.conf import settings
from winslow.actions import BatchAck
from winslow.client.local import LocalSessionClient
from winslow.client.websocket import (
    LaneState,
    RemoteAppClient,
    RemoteSessionClient,
    Wire,
    normalize_url,
)
from winslow.protocol.codec import ValidationError
from winslow.protocol.frames import SnapshotFrame, SubscribeFrame, decode_frame
from winslow.constants import Mode
from winslow.events import (
    BatchCompletedEvent,
    BatchCreatedEvent,
    LogLineEvent,
    SessionEndedEvent,
    TaskStatusEvent,
)
from winslow.exceptions import MisconfigurationError, RequestError
from winslow.access.backends import GivenCredential
from winslow.access.permissions import CredentialKind, Permission
from winslow.model import (
    EnvInfo,
    BatchInfo,
    CacheInfo,
    CacheUpdatedEvent,
    SessionLogEvent,
    SourceNode,
    TaskLogEvent,
    TaskOutcome,
)
from winslow.orchestrator import Command, Orchestrator, OrchestratorConfig
from winslow.serve import create_app
from winslow.session import Session, SessionRegistry
from winslow.task.status import TaskStatus
from winslow.protocol.lanes import TaskStatusLane

from harness import TOKEN, serve_authenticator
from harness import (
    started,
    bare_orchestrator,
    build_workflow,
    by_name,
    gated_workflow,
    scratch_state_store,
    start_gated_batch,
    wait_for_status,
)

from test_serve_actions import serve_orchestrator


class ServedProcess:
    """One uvicorn process in a thread, the way `winslow serve` runs it,
    with a stop and a same-port restart for the reconnect tests."""

    def __init__(
        self, registry, orchestrator=None, state_store=None, authenticator=None
    ):
        self.app = create_app(
            registry,
            authenticator or serve_authenticator(),
            hello_timeout=2.0,
            orchestrator=orchestrator or bare_orchestrator(),
            state_store=state_store or scratch_state_store(),
        )
        self.server = None
        self.thread = None
        self.port = 0

    def start(self):
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="warning"
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline or not self.thread.is_alive():
                raise AssertionError("the serve process never started")
            time.sleep(0.01)
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        return self

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.port}"


def registered(e2e_repo, name="my-workflow", mode=Mode.TUI):
    workflow = build_workflow(e2e_repo, name, mode)
    session = Session(workflow)
    workflow.check_pipeline_eligibility()
    registry = SessionRegistry()
    registry.register(session)
    return workflow, session, registry


@pytest.fixture
def served(e2e_repo):
    """A served session and a connected wire client, torn down afterwards."""
    workflow, session, registry = registered(e2e_repo)
    process = ServedProcess(registry).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    try:
        yield workflow, session, client
    finally:
        client.close()
        process.stop()


def test_the_environment_comes_from_the_hello(served):
    _, _, client = served
    environment = client.environment()
    assert environment == EnvInfo(
        service=settings.SERVICE_NAME, name=settings.ENV, color=settings.env_color()
    )


def wait_for(predicate, message, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


def run_to_completion(workflow, client, task):
    ack = client.run_tasks(keys=(task.identity_key,))
    assert ack.accepted, ack.reason
    workflow.runner.get_batch(ack.batch_uuid).wait()
    return ack


# --- the reads: the wire answers the DTOs of the local adapter -----------------


def test_the_wire_reads_match_the_local_adapter(served):
    workflow, session, client = served
    remote = client.session(session.session_id)
    local = LocalSessionClient(session)
    alpha = by_name(workflow)["Alpha"]
    run_to_completion(workflow, remote, alpha)

    assert remote.snapshot() == local.snapshot()
    assert remote.roster() == local.roster()
    assert remote.history() == local.history()
    assert remote.batch_options() == local.batch_options()
    assert remote.session_params() == local.session_params()
    batch_uuid = remote.history()[0].uuid
    key = alpha.identity_key
    assert remote.record_detail(batch_uuid, key) == local.record_detail(batch_uuid, key)
    assert remote.log_tail(batch_uuid, key) == local.log_tail(batch_uuid, key)
    assert remote.apply_filter("alpha") == local.apply_filter("alpha")


def test_task_detail_decodes_the_full_capture(served):
    workflow, session, client = served
    remote = client.session(session.session_id)
    alpha = by_name(workflow)["Alpha"]
    info = remote.task_detail(alpha.identity_key)
    assert info.key == alpha.identity_key
    assert isinstance(info.source, SourceNode)
    assert info.source.source
    titles = [section[0] for section in info.attributes]
    assert "Class Attributes" in titles
    assert info.docs is not None


def test_batch_completed_turns_true_at_the_end_of_the_batch_over_the_wire(e2e_repo):
    workflow, tasks = gated_workflow(e2e_repo)
    registry = SessionRegistry()
    registry.register(workflow.session)
    process = ServedProcess(registry).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    gate, batch = start_gated_batch(workflow, tasks)
    try:
        remote = client.session(workflow.session.session_id)
        local = LocalSessionClient(workflow.session)
        assert remote.batch_completed(batch.uuid) is False
        assert local.batch_completed(batch.uuid) is False
        gate.set()
        assert batch.join(20)
        assert remote.batch_completed(batch.uuid) is True
        assert local.batch_completed(batch.uuid) is True
        with pytest.raises(RequestError, match="not in the history"):
            remote.batch_completed("nope")
    finally:
        gate.set()
        client.close()
        process.stop()


def test_history_rows_carry_task_outcome_instances(served):
    workflow, session, client = served
    remote = client.session(session.session_id)
    run_to_completion(workflow, remote, by_name(workflow)["Alpha"])
    (row,) = remote.history()
    (outcome,) = row.tasks.values()
    assert isinstance(outcome, TaskOutcome)
    assert outcome.status == "COMPLETED"


def test_a_run_streams_the_model_events(served):
    workflow, session, client = served
    remote = client.session(session.session_id)
    alpha = by_name(workflow)["Alpha"]

    statuses, created, completed, lines = [], [], [], []
    done = threading.Event()
    remote.subscribe(TaskStatusEvent, statuses.append)
    remote.subscribe(BatchCreatedEvent, created.append)
    remote.subscribe(LogLineEvent, lines.append)

    def on_completed(e):
        completed.append(e)
        done.set()

    remote.subscribe(BatchCompletedEvent, on_completed)

    ack = remote.run_tasks(keys=(alpha.identity_key,))
    assert isinstance(ack, BatchAck) and ack.accepted
    assert done.wait(10), "no batch_completed event over the wire"

    assert isinstance(created[0].info, BatchInfo)
    assert created[0].info.uuid == ack.batch_uuid
    assert completed[0].info.status == "FINISHED"
    assert {e.key for e in statuses} == {alpha.identity_key}
    assert all(isinstance(e.status, TaskStatus) for e in statuses)
    assert statuses[-1].status is TaskStatus.COMPLETED
    assert all(isinstance(e, LogLineEvent) for e in lines)


def test_unsubscribe_stops_a_handler(served):
    workflow, session, client = served
    remote = client.session(session.session_id)
    statuses = []
    remote.subscribe(TaskStatusEvent, statuses.append)
    remote.unsubscribe(TaskStatusEvent, statuses.append)
    run_to_completion(workflow, remote, by_name(workflow)["Alpha"])
    time.sleep(0.3)
    assert statuses == []


def test_the_session_log_lane_streams(served):
    workflow, session, client = served
    remote = client.session(session.session_id)
    lines = []
    remote.subscribe(SessionLogEvent, lines.append)
    time.sleep(0.3)
    workflow.logger.warning("hello over the wire")

    def session_line_arrived():
        return any("hello over the wire" in e.line for e in lines)

    wait_for(
        session_line_arrived,
        "the session log line never arrived",
    )


def test_task_log_backlog_then_live_lines(served, monkeypatch):
    workflow, session, client = served
    remote = client.session(session.session_id)
    alpha = by_name(workflow)["Alpha"]
    original = type(alpha).run

    def run(self):
        self.logger.warning("alpha task-log hello")
        original(self)

    monkeypatch.setattr(type(alpha), "run", run)

    lines = []
    backlog = remote.subscribe_task_log(alpha.identity_key, lines.append)
    assert backlog == ()
    run_to_completion(workflow, remote, alpha)

    def task_line_arrived():
        return any("alpha task-log hello" in e.line for e in lines)

    wait_for(
        task_line_arrived,
        "the live task log line never arrived",
    )
    assert all(isinstance(e, TaskLogEvent) for e in lines)

    remote.unsubscribe_task_log(alpha.identity_key, lines.append)
    seen = len(lines)
    run_to_completion(workflow, remote, alpha)
    time.sleep(0.3)
    assert len(lines) == seen


def test_subscribe_task_log_refuses_an_unknown_task(served):
    workflow, session, client = served
    remote = client.session(session.session_id)
    with pytest.raises(RequestError):

        def ignore(e):
            pass

        remote.subscribe_task_log("no-such-task", ignore)


def test_cache_reads_actions_and_the_update_lane(e2e_repo):
    workflow, session, registry = registered(e2e_repo, "my-cache")
    process = ServedProcess(registry).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    try:
        remote = client.session(session.session_id)
        updates = []
        remote.subscribe(CacheUpdatedEvent, updates.append)

        cards = remote.caches()
        assert all(isinstance(card, CacheInfo) for card in cards)
        (weather,) = [card for card in cards if card.name == "weather"]
        assert set(weather.entries) == {
            "cities",
            "city_index",
            "forecast",
        }

        assert remote.cache_value("weather", "forecast").state == "cold"
        ack = remote.load_cache_entries(entries=(("weather", "forecast"),))
        assert ack.accepted, ack.reason

        def forecast_is_warm():
            return remote.cache_value("weather", "forecast").state == "warm"

        wait_for(
            forecast_is_warm,
            "the load never warmed the entry",
        )
        assert "ATHENS" in remote.cache_value("weather", "forecast").rendered

        def weather_was_updated():
            return any(e.cache_name == "weather" for e in updates)

        wait_for(
            weather_was_updated,
            "no cache_updated event over the wire",
        )
    finally:
        client.close()
        process.stop()


# --- the actions ----------------------------------------------------------------


def test_a_refused_action_answers_a_refused_ack(served):
    workflow, session, client = served
    remote = client.session(session.session_id)
    ack = remote.stop_batch(batch_uuid="no-such-batch")
    assert ack.accepted is False
    assert "no-such-batch" in ack.reason


def test_end_session_emits_the_event_and_keeps_the_ended_reads(served):
    workflow, session, client = served
    remote = client.session(session.session_id)
    ended = threading.Event()

    def on_ended(e):
        ended.set()

    remote.subscribe(SessionEndedEvent, on_ended)
    time.sleep(0.3)

    ack = remote.end_session()
    assert ack.accepted
    assert ended.wait(10), "no session_ended event over the wire"

    def session_has_ended():
        return remote.snapshot().status == "ENDED"

    wait_for(session_has_ended, "the session never ENDED")
    # A live-guarded read refuses with direction once the session ended.
    with pytest.raises(RequestError, match="has ended"):
        remote.roster()


# --- the app scope over the wire --------------------------------------------------


def test_create_session_over_the_wire(e2e_repo, state_store):
    orchestrator = serve_orchestrator(e2e_repo)
    registry = SessionRegistry()
    process = ServedProcess(
        registry, orchestrator=orchestrator, state_store=state_store
    ).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    try:
        descriptors = client.descriptors()
        assert "my-workflow" in {d.workflow for d in descriptors.workflows}

        row = started(client.create_session("my-workflow"))
        assert row.status == "ACTIVE"
        assert row.session_id in registry

        alpha_key = next(key for key in client.session(row.session_id).snapshot().tasks)
        assert alpha_key

        # A dead process leaves an open manifest; restore rebuilds the session.
        registry.remove(row.session_id)
        (manifest,) = [m for m in client.manifests() if m.session_id == row.session_id]
        restored = started(client.restore_session(manifest.session_id))
        assert restored.session_id == row.session_id
        assert row.session_id in registry
    finally:
        client.close()
        process.stop()


def test_create_session_error_carries_the_server_traceback(e2e_repo, state_store):
    orchestrator = serve_orchestrator(e2e_repo)
    registry = SessionRegistry()
    process = ServedProcess(
        registry, orchestrator=orchestrator, state_store=state_store
    ).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    try:
        refused = client.create_session("no-such-workflow")
        assert refused.accepted is False
        assert "Traceback" in refused.detail
    finally:
        client.close()
        process.stop()


# --- the connection: handshake, reconnect, gap recovery ---------------------------


def test_a_bad_token_refuses_the_connect(e2e_repo):
    workflow, session, registry = registered(e2e_repo)
    process = ServedProcess(registry).start()
    try:
        with pytest.raises(MisconfigurationError, match="bad bearer token"):
            RemoteAppClient(process.url, token="wrong").connect()
    finally:
        process.stop()


def test_an_unreachable_server_refuses_the_connect():
    with pytest.raises(MisconfigurationError, match="cannot connect"):
        RemoteAppClient("ws://127.0.0.1:1", open_timeout=1.0).connect()


def test_normalize_url_appends_the_ws_route():
    assert normalize_url("ws://host:8866") == "ws://host:8866/ws"
    assert normalize_url("ws://host:8866/") == "ws://host:8866/ws"
    assert normalize_url("wss://host:8866/custom") == "wss://host:8866/custom"
    with pytest.raises(MisconfigurationError, match="not a websocket URL"):
        normalize_url("http://host:8866")


def test_the_connect_subcommand_parses_the_url():
    config, _ = Orchestrator.get_base_parser().parse_known_args(
        ["connect", "ws://somehost:8866"], namespace=OrchestratorConfig()
    )
    assert config.action is Command.CONNECT
    assert config.url == "ws://somehost:8866"


def test_a_reconnect_resubscribes_and_heals_the_subscribers(e2e_repo):
    workflow, session, registry = registered(e2e_repo)
    process = ServedProcess(registry).start()
    client = RemoteAppClient(process.url, token=TOKEN)
    # Deny by default: no scope before the hello (see AppClient.permissions).
    assert client.permissions().scopes == frozenset()
    assert client.permissions().credential is None
    client.connect()
    try:
        assert client.permissions().allows("my-workflow", Permission.RUN_TASK)
        assert client.permissions().credential == "ticket"
        remote = client.session(session.session_id)
        statuses = []
        connection_events = []
        done = threading.Event()
        remote.subscribe(TaskStatusEvent, statuses.append)

        def on_completed(e):
            done.set()

        remote.subscribe(BatchCompletedEvent, on_completed)
        client.subscribe_connection(connection_events.append)
        time.sleep(0.3)

        process.stop()
        wait_for(
            partial(_read_refused, remote),
            "a read during the outage never refused",
        )

        def connection_dropped():
            return any(not event.connected for event in connection_events)

        wait_for(
            connection_dropped,
            "the drop never emitted a ConnectionEvent",
        )
        # The outage drops every scope until the next hello.
        assert client.permissions().scopes == frozenset()

        # The same port again: the client reconnects on its own and the
        # recovery snapshot replays the task statuses.
        process.start()

        def statuses_arrived():
            return statuses

        wait_for(statuses_arrived, "no healing events after the reconnect")
        assert {e.key for e in statuses} == set(remote.snapshot().tasks)

        def connection_recovered():
            return connection_events and connection_events[-1].connected

        wait_for(
            connection_recovered,
            "the recovery never emitted a ConnectionEvent",
        )
        assert client.permissions().allows("my-workflow", Permission.RUN_TASK)

        # The lane is live again: a run streams to completion.
        alpha = by_name(workflow)["Alpha"]
        ack = remote.run_tasks(keys=(alpha.identity_key,))
        assert ack.accepted, ack.reason
        assert done.wait(10), "no batch_completed after the reconnect"
        wait_for_status(workflow, alpha, TaskStatus.COMPLETED)
    finally:
        client.close()
        process.stop()


def _read_refused(remote):
    try:
        remote.snapshot()
        return False
    except (ConnectionError, ValueError, TimeoutError):
        return True


class RecordingWire:
    """The send side of a lane under test: the gap recovery is a client
    rule, so the test drives on_frame directly and reads what the lane
    sends back."""

    def __init__(self):
        self.sent = []

    def send(self, frame):
        self.sent.append(frame)

    def next_id(self):
        return "c-test"

    def subscribe_session(self, lane):
        request_id = self.next_id()
        self.send(SubscribeFrame(session_id=lane.session_id, request_id=request_id))
        return request_id

    def settle_subscribe(self, request_id):
        pass


def _snapshot_frame(seq, tasks, status="ACTIVE", batches=()):
    return decode_frame(
        {
            "type": SnapshotFrame.type,
            "seq": seq,
            "session_id": "s-1",
            "snapshot": {
                "session_id": "s-1",
                "workflow": "w",
                "status": status,
                "tasks": tasks,
                "session_log_backlog": [],
                "batches": list(batches),
                "cache_names": [],
            },
        }
    )


def _batch_payload(uuid, completed_at=None):
    return {
        "uuid": uuid,
        "action": "RUN",
        "status": "FINISHED" if completed_at else "RUNNING",
        "task_count": 1,
        "tasks": {"k": "K"},
        "options": None,
        "created_at": 1.0,
        "started_at": 1.0,
        "completed_at": completed_at,
        "error": None,
    }


def _status_frame(seq, key, status):
    return decode_frame(
        {
            "type": TaskStatusLane.type,
            "seq": seq,
            "session_id": "s-1",
            "key": key,
            "status": status,
            "origin": "run",
        }
    )


def test_a_sequence_gap_resubscribes_and_heals_from_the_snapshot():
    wire = RecordingWire()
    lane = RemoteSessionClient(wire, "s-1")
    events = []
    lane.subscribe(TaskStatusEvent, events.append)
    assert wire.sent[-1].type == SubscribeFrame.type

    lane.on_frame(_snapshot_frame(5, {"k": "READY_TO_PROCESS"}))
    lane.on_frame(_status_frame(6, "k", "RUNNING"))
    assert [e.status for e in events] == [TaskStatus.RUNNING]

    # The gap: seq 7 and 8 are lost. The lane resubscribes and drops the
    # stale frames until the recovery snapshot arrives.
    lane.on_frame(_status_frame(9, "k", "RUN_FINISHED"))
    assert wire.sent[-1].type == SubscribeFrame.type
    assert wire.sent[-1].session_id == "s-1"
    lane.on_frame(_status_frame(10, "k", "CHECKING_COMPLETION"))
    assert [e.status for e in events] == [TaskStatus.RUNNING]

    lane.on_frame(_snapshot_frame(12, {"k": "COMPLETED"}))
    assert [e.status for e in events] == [TaskStatus.RUNNING, TaskStatus.COMPLETED]

    # The stream continues from the snapshot's sequence.
    lane.on_frame(_status_frame(13, "k", "FAILED"))
    assert events[-1].status is TaskStatus.FAILED


def test_the_lane_walks_idle_subscribing_streaming_healing_and_back():
    wire = RecordingWire()
    lane = RemoteSessionClient(wire, "s-1")
    assert lane._state is LaneState.IDLE

    def ignore(event):
        pass

    lane.subscribe(TaskStatusEvent, ignore)
    assert lane._state is LaneState.SUBSCRIBING
    lane.on_frame(_snapshot_frame(1, {}))
    assert lane._state is LaneState.STREAMING
    lane.on_frame(_status_frame(5, "k", "RUNNING"))  # the gap
    assert lane._state is LaneState.HEALING
    lane.on_frame(_snapshot_frame(8, {}))
    assert lane._state is LaneState.STREAMING
    lane.on_subscribe_refused("gone")
    assert lane._state is LaneState.IDLE


def test_a_healing_snapshot_that_fails_to_decode_leaves_the_lane_streaming():
    """The state moves before the replay, so a bad payload costs the replay
    only. The lane keeps the new sequence and dispatches the next frame."""
    wire = RecordingWire()
    lane = RemoteSessionClient(wire, "s-1")
    statuses = []
    lane.subscribe(TaskStatusEvent, statuses.append)
    lane.on_frame(_snapshot_frame(1, {}))
    lane.on_frame(_status_frame(5, "k", "RUNNING"))  # the gap
    assert lane._state is LaneState.HEALING

    with pytest.raises(ValidationError):
        lane.on_frame(SnapshotFrame(session_id="s-1", seq=8, snapshot={"bad": True}))
    assert lane._state is LaneState.STREAMING
    assert lane._last_seq == 8

    lane.on_frame(_status_frame(9, "k", "RUNNING"))
    assert [event.key for event in statuses] == ["k"]


def test_a_recovery_snapshot_re_emits_its_batches():
    """The events of the gap are gone; the created and completed events of
    the snapshot batches rebuild the history of a live subscriber."""
    wire = RecordingWire()
    lane = RemoteSessionClient(wire, "s-1")
    created, completed = [], []
    lane.subscribe(BatchCreatedEvent, created.append)
    lane.subscribe(BatchCompletedEvent, completed.append)

    # The first snapshot heals nothing: no batch events replay.
    lane.on_frame(_snapshot_frame(5, {}, batches=[_batch_payload("b-1")]))
    assert created == []

    lane.on_frame(_status_frame(9, "k", "RUNNING"))  # the gap
    lane.on_frame(
        _snapshot_frame(
            12,
            {},
            batches=[
                _batch_payload("b-1", completed_at=2.0),
                _batch_payload("b-2"),
            ],
        )
    )
    assert [info.uuid for info in (e.info for e in created)] == ["b-1", "b-2"]
    assert [e.info.uuid for e in completed] == ["b-1"]
    assert created[0].info.tasks == {"k": "K"}


def test_a_recovery_snapshot_of_an_ended_session_emits_the_end():
    wire = RecordingWire()
    lane = RemoteSessionClient(wire, "s-1")
    ended = []
    lane.subscribe(SessionEndedEvent, ended.append)
    lane.on_frame(_snapshot_frame(1, {}))
    lane.on_frame(_status_frame(5, "k", "RUNNING"))  # the gap
    lane.on_frame(_snapshot_frame(8, {}, status="ENDED"))
    assert ended == [SessionEndedEvent(session_id="s-1")]


def test_a_frame_of_no_lane_is_logged_with_its_contents(caplog):
    """A frame that carries a session_id but names no lane must not vanish
    into the lane: the router logs it, fields included."""
    wire = Wire("ws://host:1", GivenCredential())
    wire.session_lane("s-1")
    with caplog.at_level("WARNING", logger="winslow"):
        wire._route(SubscribeFrame(session_id="s-1", request_id="r-9"))
    assert "subscribe frame has no destination" in caplog.text
    assert "request_id='r-9'" in caplog.text


def test_a_refused_subscribe_emits_the_end_instead_of_a_dead_lane():
    wire = RecordingWire()
    lane = RemoteSessionClient(wire, "s-1")
    ended = []
    lane.subscribe(SessionEndedEvent, ended.append)
    lane.on_subscribe_refused("session id 's-1' does not resolve")
    assert ended == [SessionEndedEvent(session_id="s-1")]


def test_a_reconnect_onto_a_lost_session_emits_the_end(e2e_repo):
    """The serve process restarts with an empty registry: the resubscribe
    is refused, and the lane surfaces the end instead of waiting for a
    snapshot forever."""
    workflow, session, registry = registered(e2e_repo)
    process = ServedProcess(registry).start()
    client = RemoteAppClient(process.url, token=TOKEN).connect()
    fresh = None
    try:
        remote = client.session(session.session_id)
        ended = threading.Event()

        def on_ended(e):
            ended.set()

        remote.subscribe(SessionEndedEvent, on_ended)
        time.sleep(0.3)

        process.stop()
        fresh = ServedProcess(SessionRegistry())
        fresh.port = process.port
        fresh.start()

        assert ended.wait(15), "the refused resubscribe never surfaced the end"
    finally:
        client.close()
        if fresh is not None:
            fresh.stop()


# --- the credential file -----------------------------------------------------------


def test_a_stored_credential_connects_and_remembers_the_user(e2e_repo, tmp_path):
    from winslow.access.credentials import (
        CredentialEntry,
        CredentialFile,
        credential_for,
        remember_user,
    )

    workflow, session, registry = registered(e2e_repo)
    process = ServedProcess(registry).start()
    store = CredentialFile(tmp_path / "credentials.toml")
    store.set(process.url, CredentialEntry(token=TOKEN, kind=CredentialKind.TICKET))
    try:
        token = credential_for(process.url, store)
        client = RemoteAppClient(process.url, token=token).connect()
        try:
            remember_user(store, process.url, client.wire.hello)
        finally:
            client.close()
    finally:
        process.stop()
    assert store.get(process.url).user == "can"


def test_no_credential_at_all_names_the_login_command(e2e_repo):
    workflow, session, registry = registered(e2e_repo)
    process = ServedProcess(registry).start()
    try:
        with pytest.raises(MisconfigurationError, match="winslow auth login"):
            RemoteAppClient(process.url).connect()
    finally:
        process.stop()


def test_connect_sends_the_stored_credential_and_remembers_the_user(
    e2e_repo, tmp_path, monkeypatch
):
    """The connect command end to end up to the app: the credential file is
    the one source of the token, and the hello user lands in the file."""
    import winslow.ui
    from winslow.access.credentials import CredentialEntry, CredentialFile
    from winslow.orchestrator import Command, Orchestrator, OrchestratorConfig

    workflow, session, registry = registered(e2e_repo)
    process = ServedProcess(registry).start()
    path = tmp_path / "credentials.toml"
    CredentialFile(path).set(
        process.url, CredentialEntry(token=TOKEN, kind=CredentialKind.TICKET)
    )
    monkeypatch.setattr(settings, "CREDENTIALS_FILE", str(path))
    seen = []

    class FakeApp:
        def __init__(self, client, logger, owns_sessions):
            seen.append(client.wire.hello.user)

        def run(self):
            return None

    monkeypatch.setattr(winslow.ui, "Winslow", FakeApp)
    config, unknown = Orchestrator.get_base_parser().parse_known_args(
        ["connect", process.url], namespace=OrchestratorConfig()
    )
    assert config.action is Command.CONNECT
    try:
        Orchestrator(config, directory=e2e_repo, unknown_args=unknown).start()
    finally:
        process.stop()
    assert seen == ["can"]
    assert CredentialFile(path).get(process.url).user == "can"
