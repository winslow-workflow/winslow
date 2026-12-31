"""The MCP endpoint contract: the tools over ActionHandler behind the /mcp
mount, one bearer token for both endpoints, and the endpoint switches on ServeApp.
The MCP client runs over an in-process ASGI transport with the app lifespan
entered by hand (a mounted MCP app starts through the parent lifespan)."""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict
from functools import partial

import pytest

from winslow.access.permissions import LOCAL, CredentialKind, PermissionContext
from winslow.conf import settings
from winslow.constants import Mode
from winslow.events import BatchCompletedEvent
from winslow.exceptions import MisconfigurationError
from winslow.model import BatchOutcome, Descriptors, HostStats
from winslow.serve import create_app
from winslow.serve import mcp as serve_mcp
from winslow.serve.app import ServeApp
from winslow.serve.auth import Authenticator
from winslow.serve.mcp import McpEndpoint
from winslow.session import Session, SessionRegistry
from winslow.task.status import TaskStatus as S

from harness import (
    TOKEN,
    credential_authenticator,
    loopback_authenticator,
    serve_authenticator,
)
from harness import (
    bare_orchestrator,
    build_workflow,
    by_name,
    gated_workflow,
    scratch_state_store,
    start_gated_batch,
    wait_for_status,
)


def registered(e2e_repo):
    workflow = build_workflow(e2e_repo, "my-workflow", Mode.TUI)
    session = Session(workflow)
    workflow.check_pipeline_eligibility()
    registry = SessionRegistry()
    registry.register(session)
    return workflow, session, registry


def mcp_app(registry, authenticator=None):
    authenticator = authenticator or serve_authenticator()
    return create_app(
        registry,
        authenticator,
        orchestrator=bare_orchestrator(),
        state_store=scratch_state_store(),
        endpoints=("ws", "mcp"),
        base_url="http://testserver",
    )


def unwrap(outcome):
    """The tool result as plain data. The SDK renders a list return as one
    text item per element and a dict return as one item."""
    if outcome.structured_content is not None:
        return outcome.structured_content
    items = [json.loads(item.text) for item in outcome.content]
    return items[0] if len(items) == 1 else items


@asynccontextmanager
async def mcp_client(app, token=TOKEN):
    """One ClientSession against the app, in-process. The app lifespan runs
    around the client, the way uvicorn runs it."""
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://testserver", headers=headers
        ) as http:
            async with streamable_http_client(
                "http://testserver/mcp", http_client=http
            ) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    yield session


def call_tools(app, calls, token=TOKEN):
    """Run MCP tool calls against the app, one after another; returns their
    results as plain data."""

    async def main():
        async with mcp_client(app, token) as session:
            return [unwrap(await session.call_tool(name, args)) for name, args in calls]

    return asyncio.run(main())


# The bound of a scenario and of one step in it. It only ends a test that
# hangs: a call that misses the end of its batch waits up to MCP_WAIT_LIMIT.
HANG = 20


def drive(app, scenario):
    """Run scenario(session) on one ClientSession, so several tool calls can
    be open at once as tasks."""

    async def main():
        async with mcp_client(app) as session:
            return await asyncio.wait_for(scenario(session), HANG)

    return asyncio.run(main())


def test_the_action_tools_drive_a_session_end_to_end(e2e_repo):
    workflow, session, registry = registered(e2e_repo)
    alpha = by_name(workflow)["Alpha"]

    listed, ack = call_tools(
        mcp_app(registry),
        [
            ("list_sessions", {}),
            (
                "run_tasks",
                {"session_id": session.session_id, "keys": [alpha.identity_key]},
            ),
        ],
    )
    row = listed[0] if isinstance(listed, list) else listed
    assert row["session_id"] == session.session_id
    assert ack["accepted"] is True
    assert ack["batch_uuid"]
    wait_for_status(workflow, alpha, S.COMPLETED)


def test_a_refusal_reaches_the_agent_as_data(e2e_repo):
    workflow, session, registry = registered(e2e_repo)
    (ack,) = call_tools(
        mcp_app(registry),
        [("stop_batch", {"session_id": session.session_id, "batch_uuid": "nope"})],
    )
    assert ack["accepted"] is False
    assert "nope" in ack["reason"]


def test_an_unknown_session_refuses_with_direction(e2e_repo):
    workflow, session, registry = registered(e2e_repo)
    (ack,) = call_tools(
        mcp_app(registry), [("run_tasks", {"session_id": "gone", "keys": ["k"]})]
    )
    assert ack["accepted"] is False
    assert "does not resolve to a live session" in ack["reason"]


def test_a_wrong_token_is_refused_before_any_tool(e2e_repo):
    workflow, session, registry = registered(e2e_repo)
    with pytest.raises(Exception):
        call_tools(mcp_app(registry), [("list_sessions", {})], token="wrong")


def test_a_loopback_bind_serves_mcp_without_auth(e2e_repo):
    workflow, session, registry = registered(e2e_repo)
    app = mcp_app(registry, authenticator=loopback_authenticator())
    (listed,) = call_tools(app, [("list_sessions", {})], token=None)
    row = listed[0] if isinstance(listed, list) else listed
    assert row["session_id"] == session.session_id


def test_the_mcp_door_builds_without_a_ticket_secret():
    """A non-loopback bind accepts per-user tokens, so the mount needs no
    secret (see BackendChain.context)."""
    app = create_app(
        SessionRegistry(),
        credential_authenticator(),
        orchestrator=bare_orchestrator(),
        state_store=scratch_state_store(),
        endpoints=("mcp",),
    )
    assert app is not None


def test_an_unknown_door_refuses_at_build():
    with pytest.raises(MisconfigurationError, match="grpc"):
        ServeApp(
            SessionRegistry(),
            loopback_authenticator(),
            orchestrator=bare_orchestrator(),
            state_store=scratch_state_store(),
            endpoints=("ws", "grpc"),
        )


def test_the_cli_parses_the_doors():
    from winslow.orchestrator import Orchestrator

    parser = Orchestrator.get_base_parser()
    assert parser.parse_args(["serve"]).endpoints == ["ws", "web"]
    assert parser.parse_args(["serve", "--endpoints", "mcp"]).endpoints == ["mcp"]
    assert parser.parse_args(["serve", "--endpoints", "ws", "mcp"]).endpoints == [
        "ws",
        "mcp",
    ]


def test_the_descriptors_tool_matches_the_websocket_shape(e2e_repo):
    from test_serve_actions import serve_orchestrator

    orchestrator = serve_orchestrator(e2e_repo)
    app = create_app(
        SessionRegistry(),
        serve_authenticator(),
        endpoints=("ws", "mcp"),
        base_url="http://testserver",
        orchestrator=orchestrator,
        state_store=scratch_state_store(),
    )
    (result,) = call_tools(app, [("descriptors", {})])
    # The MCP result round-trips through JSON, so tuples arrive as lists.
    rows = asdict(Descriptors.from_orchestrator(orchestrator))
    assert result == json.loads(json.dumps(rows))
    assert {"workflows", "overrides"} <= set(result)


def test_the_host_stats_tool_serves_the_dto_fields(e2e_repo):
    workflow, session, registry = registered(e2e_repo)
    (result,) = call_tools(mcp_app(registry), [("host_stats", {})])
    assert set(result) == set(HostStats.__dataclass_fields__)
    assert result["memory_total"] >= result["memory_used"] > 0


def test_a_read_refuses_an_unknown_session_as_data(e2e_repo):
    workflow, session, registry = registered(e2e_repo)
    result, options = call_tools(
        mcp_app(registry),
        [
            ("snapshot", {"session_id": "gone"}),
            ("batch_options", {"session_id": session.session_id}),
        ],
    )
    assert "does not resolve" in result["error"]
    assert options["dry_run"] is False


def test_the_server_names_its_service_and_its_environment(monkeypatch):
    from winslow.serve.app import ServeApp

    monkeypatch.setattr(settings, "SERVICE_NAME", "etl")
    monkeypatch.setattr(settings, "ENV", "prod")
    serve_app = ServeApp(
        SessionRegistry(),
        serve_authenticator(),
        orchestrator=bare_orchestrator(),
        state_store=scratch_state_store(),
        endpoints=("ws", "mcp"),
        base_url="http://testserver",
    )
    server = serve_app._build_mcp().server
    assert server.name == "etl-prod"
    assert server.instructions.startswith(
        "The live sessions of etl in the prod environment."
    )


# --- batch with wait ---------------------------------------------------------


def gated(e2e_repo, authenticator=None):
    """A registered session of the gated workflow behind a ServeApp with the
    MCP endpoint."""
    workflow, tasks = gated_workflow(e2e_repo)
    registry = SessionRegistry()
    registry.register(workflow.session)
    serve_app = ServeApp(
        registry,
        authenticator or serve_authenticator(),
        orchestrator=bare_orchestrator(),
        state_store=scratch_state_store(),
        endpoints=("ws", "mcp"),
        base_url="http://testserver",
    )
    return workflow, tasks, serve_app


@pytest.fixture
def looks(monkeypatch):
    """A queue with one item per look of a waiting call, put on the loop. A
    test awaits an item in place of a sleep, then opens the gate. The interval
    is short, so no test waits half a second for the next look."""
    queue = asyncio.Queue()
    completed = McpEndpoint._completed

    def recording(self, session_id, batch_uuid):
        result = completed(self, session_id, batch_uuid)
        queue.put_nowait(result)
        return result

    monkeypatch.setattr(serve_mcp, "LOOK_INTERVAL", 0.01)
    monkeypatch.setattr(McpEndpoint, "_completed", recording)
    return queue


def count_batch_reads(monkeypatch, serve_app, around=None):
    """Count the batch reads of the app. around(number, read) replaces the
    read of that number, to place the end of the batch before or after it."""
    numbers = []
    original = serve_app.read

    async def read(spec, session_id, fields):
        if spec.name != "batch":
            return await original(spec, session_id, fields)
        numbers.append(len(numbers) + 1)
        plain = partial(original, spec, session_id, fields)  # noqa: E731
        if around is None:
            return await plain()
        return await around(numbers[-1], plain)

    monkeypatch.setattr(serve_app, "read", read)
    return numbers


async def release(gate, batch):
    """Open the gate and return once the batch thread has ended."""
    gate.set()
    assert await asyncio.to_thread(batch.join, HANG)


def waiting(session, session_id, wait=999, **args):
    return asyncio.ensure_future(
        session.call_tool("batch", {"session_id": session_id, "wait": wait, **args})
    )


def test_batch_without_wait_answers_in_the_same_shape_while_the_batch_runs(
    e2e_repo, monkeypatch, looks
):
    workflow, tasks, serve_app = gated(e2e_repo)
    session_id = workflow.session.session_id
    reads = count_batch_reads(monkeypatch, serve_app)
    gate, batch = start_gated_batch(workflow, tasks)
    try:
        plain, zero, negative = call_tools(
            serve_app.starlette(),
            [
                ("batch", {"session_id": session_id}),
                ("batch", {"session_id": session_id, "wait": 0}),
                ("batch", {"session_id": session_id, "wait": -5}),
            ],
        )
        for outcome in (plain, zero, negative):
            assert set(outcome) == set(BatchOutcome.__dataclass_fields__)
            assert outcome["uuid"] == batch.uuid
            assert outcome["completed_at"] is None
        assert reads == [1, 2, 3]
        assert looks.empty()
    finally:
        gate.set()
        batch.join(HANG)


def test_batch_with_wait_answers_the_outcome_after_the_release(
    e2e_repo, monkeypatch, looks
):
    workflow, tasks, serve_app = gated(e2e_repo)
    reads = count_batch_reads(monkeypatch, serve_app)
    gate, batch = start_gated_batch(workflow, tasks)

    async def scenario(session):
        # No batch_uuid: the call waits for the latest batch.
        call = waiting(session, workflow.session.session_id)
        assert [await looks.get() for _ in range(3)] == [False] * 3
        assert not call.done()
        # A look is no port read: it takes no worker thread.
        assert reads == [1]
        gate.set()
        return unwrap(await call)

    try:
        outcome = drive(serve_app.starlette(), scenario)
    finally:
        gate.set()
    assert outcome["uuid"] == batch.uuid
    assert outcome["completed_at"] is not None
    assert outcome["status"] == "FINISHED"
    assert outcome["tasks"][tasks["Gated"].identity_key]["status"] == "COMPLETED"
    assert reads == [1, 2]


def test_a_complete_batch_answers_at_once_without_a_look(e2e_repo, monkeypatch, looks):
    workflow, tasks, serve_app = gated(e2e_repo)
    reads = count_batch_reads(monkeypatch, serve_app)
    gate, batch = start_gated_batch(workflow, tasks)
    gate.set()
    assert batch.join(HANG)
    (outcome,) = call_tools(
        serve_app.starlette(),
        [("batch", {"session_id": workflow.session.session_id, "wait": 999})],
    )
    assert outcome["completed_at"] is not None
    assert reads == [1]
    assert looks.empty()


def test_the_commands_take_no_wait_and_ack_while_the_batch_runs(e2e_repo):
    workflow, tasks, serve_app = gated(e2e_repo)
    session_id = workflow.session.session_id
    gate = workflow.target[("gate",)] = threading.Event()

    async def scenario(session):
        listed = await session.list_tools()
        schemas = {tool.name: tool.input_schema["properties"] for tool in listed.tools}
        ack = unwrap(
            await session.call_tool(
                "run_tasks",
                {"session_id": session_id, "keys": [tasks["Gated"].identity_key]},
            )
        )
        outcome = unwrap(
            await session.call_tool(
                "batch", {"session_id": session_id, "batch_uuid": ack["batch_uuid"]}
            )
        )
        return schemas, ack, outcome

    try:
        schemas, ack, outcome = drive(serve_app.starlette(), scenario)
    finally:
        gate.set()
    assert "wait" in schemas["batch"]
    assert "wait" not in schemas["run_tasks"]
    assert "wait" not in schemas["check_tasks"]
    assert ack["accepted"] is True
    assert "tasks" not in ack
    assert outcome["completed_at"] is None
    assert workflow.runner.get_batch(ack["batch_uuid"]).join(HANG)


def test_a_wait_above_the_limit_is_lowered_and_times_out_with_no_end(
    e2e_repo, monkeypatch, looks
):
    monkeypatch.setattr(settings, "MCP_WAIT_LIMIT", 0.05)
    workflow, tasks, serve_app = gated(e2e_repo)
    reads = count_batch_reads(monkeypatch, serve_app)
    gate, batch = start_gated_batch(workflow, tasks)

    async def scenario(session):
        return unwrap(await waiting(session, workflow.session.session_id, wait=999))

    try:
        outcome = drive(serve_app.starlette(), scenario)
        assert outcome["uuid"] == batch.uuid
        assert outcome["completed_at"] is None
        assert outcome["status"] == "RUNNING"
        assert reads == [1, 2]
        assert not looks.empty()
    finally:
        gate.set()
        batch.join(HANG)


def test_the_description_of_batch_names_the_limit(monkeypatch):
    monkeypatch.setattr(settings, "MCP_WAIT_LIMIT", 77)
    serve_app = ServeApp(
        SessionRegistry(),
        serve_authenticator(),
        orchestrator=bare_orchestrator(),
        state_store=scratch_state_store(),
        endpoints=("mcp",),
        base_url="http://testserver",
    )

    async def scenario(session):
        return {
            tool.name: tool.description for tool in (await session.list_tools()).tools
        }

    descriptions = drive(serve_app.starlette(), scenario)
    assert "lowers wait to 77 seconds" in descriptions["batch"]
    assert descriptions["history"].startswith("The latest batches of the session")


def test_a_batch_that_completes_after_the_first_read_answers_at_the_first_look(
    e2e_repo, monkeypatch, looks
):
    workflow, tasks, serve_app = gated(e2e_repo)
    gate, batch = start_gated_batch(workflow, tasks)

    async def around(number, read):
        result = await read()
        if number == 1:
            assert result.completed_at is None
            await release(gate, batch)
        return result

    reads = count_batch_reads(monkeypatch, serve_app, around)

    async def scenario(session):
        return unwrap(await waiting(session, workflow.session.session_id))

    outcome = drive(serve_app.starlette(), scenario)
    assert outcome["completed_at"] is not None
    assert reads == [1, 2]
    assert looks.qsize() == 1


def test_a_later_batch_does_not_change_the_batch_a_call_waits_for(e2e_repo, looks):
    workflow, tasks, serve_app = gated(e2e_repo)
    session_id = workflow.session.session_id
    gate, batch = start_gated_batch(workflow, tasks)

    async def scenario(session):
        call = waiting(session, session_id)
        await looks.get()
        later = unwrap(
            await session.call_tool(
                "check_tasks",
                {"session_id": session_id, "keys": [tasks["Gated"].identity_key]},
            )
        )
        gate.set()
        return later, unwrap(await call)

    try:
        later, outcome = drive(serve_app.starlette(), scenario)
    finally:
        gate.set()
    assert later["accepted"] is True, later
    assert later["batch_uuid"] != batch.uuid
    assert outcome["uuid"] == batch.uuid
    assert outcome["completed_at"] is not None


class CountingPool(ThreadPoolExecutor):
    """Counts its jobs. With the short interval of looks a sleep on a thread
    frees the thread at once, so a full pool does not show it: the count does."""

    jobs = 0

    def submit(self, *args, **kwargs):
        self.jobs += 1
        return super().submit(*args, **kwargs)


def test_waiting_calls_hold_no_worker_thread(e2e_repo, monkeypatch, looks):
    workflow, tasks, serve_app = gated(e2e_repo)
    session_id = workflow.session.session_id
    gate, batch = start_gated_batch(workflow, tasks)
    answered = []

    async def around(number, read):
        result = await read()
        answered.append(number)
        return result

    count_batch_reads(monkeypatch, serve_app, around)

    async def scenario(session):
        pool = CountingPool(2)
        asyncio.get_running_loop().set_default_executor(pool)
        calls = [waiting(session, session_id) for _ in range(3)]
        while len(answered) < len(calls):
            await looks.get()
        jobs = pool.jobs
        for _ in range(6):
            await looks.get()
        assert pool.jobs == jobs
        listed = await asyncio.wait_for(session.call_tool("list_sessions", {}), HANG)
        assert not any(call.done() for call in calls)
        gate.set()
        return unwrap(listed), [unwrap(await call) for call in calls]

    try:
        listed, outcomes = drive(serve_app.starlette(), scenario)
    finally:
        gate.set()
    row = listed[0] if isinstance(listed, list) else listed
    assert row["session_id"] == session_id
    assert [outcome["uuid"] for outcome in outcomes] == [batch.uuid] * 3
    assert all(outcome["completed_at"] is not None for outcome in outcomes)


def test_two_calls_that_wait_for_one_batch_both_answer(e2e_repo, looks):
    workflow, tasks, serve_app = gated(e2e_repo)
    gate, batch = start_gated_batch(workflow, tasks)

    async def scenario(session):
        calls = [
            waiting(session, workflow.session.session_id, batch_uuid=batch.uuid)
            for _ in range(2)
        ]
        for _ in calls:
            await looks.get()
        assert not any(call.done() for call in calls)
        gate.set()
        return [unwrap(await call) for call in calls]

    try:
        outcomes = drive(serve_app.starlette(), scenario)
    finally:
        gate.set()
    assert [outcome["uuid"] for outcome in outcomes] == [batch.uuid] * 2
    assert all(outcome["completed_at"] is not None for outcome in outcomes)


@pytest.mark.parametrize("command", ["stop_batch", "end_session"])
def test_a_stop_and_a_forced_end_answer_when_the_batch_completes(
    e2e_repo, looks, command
):
    workflow, tasks, serve_app = gated(e2e_repo)
    session_id = workflow.session.session_id
    gate, batch = start_gated_batch(workflow, tasks)
    arguments = {
        "stop_batch": {"session_id": session_id, "batch_uuid": batch.uuid},
        "end_session": {"session_id": session_id, "force": True},
    }[command]

    async def scenario(session):
        call = waiting(session, session_id, batch_uuid=batch.uuid)
        await looks.get()
        ack = unwrap(await session.call_tool(command, arguments))
        assert ack["accepted"] is True, ack
        # The stop is cooperative: the call waits for the task that runs.
        assert not call.done()
        gate.set()
        return unwrap(await call)

    try:
        outcome = drive(serve_app.starlette(), scenario)
    finally:
        gate.set()
    assert outcome["uuid"] == batch.uuid
    assert outcome["completed_at"] is not None
    assert outcome["status"] == "STOPPED"


def test_a_session_that_ended_answers_from_the_first_look(e2e_repo, monkeypatch, looks):
    workflow, tasks, serve_app = gated(e2e_repo)
    gate, batch = start_gated_batch(workflow, tasks)
    workflow.session.end()

    async def around(number, read):
        result = await read()
        if number == 1:
            await release(gate, batch)
            assert workflow.session.has_ended
        return result

    reads = count_batch_reads(monkeypatch, serve_app, around)

    async def scenario(session):
        return unwrap(await waiting(session, workflow.session.session_id))

    outcome = drive(serve_app.starlette(), scenario)
    assert outcome["completed_at"] is not None
    assert reads == [1, 2]
    assert looks.qsize() == 1


def test_a_session_that_leaves_the_registry_ends_the_wait_with_the_reason(
    e2e_repo, looks
):
    workflow, tasks, serve_app = gated(e2e_repo)
    session_id = workflow.session.session_id
    gate, batch = start_gated_batch(workflow, tasks)

    async def scenario(session):
        call = waiting(session, session_id)
        await looks.get()
        serve_app.local.registry.remove(session_id)
        return await call

    try:
        result = drive(serve_app.starlette(), scenario)
    finally:
        gate.set()
        batch.join(HANG)
    assert not result.is_error
    assert "does not resolve" in unwrap(result)["error"]


def raising_hook(workflow):
    def hook(batch, tasks):
        raise RuntimeError("the capture of a task failed")

    return hook


def ending_hook(workflow):
    """An end of the session after complete() and before the publish: the
    session finalizes at once and closes its bus."""
    finished = workflow.runner._batch_finished

    def hook(batch, tasks):
        finished(batch, tasks)
        workflow.session.end()

    return hook


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("hook, ended", [(raising_hook, False), (ending_hook, True)])
def test_a_batch_that_completes_without_its_event_answers_at_the_next_look(
    e2e_repo, monkeypatch, looks, hook, ended
):
    workflow, tasks, serve_app = gated(e2e_repo)
    published = []
    workflow.subscribe(BatchCompletedEvent, published.append)
    monkeypatch.setattr(workflow.runner, "_batch_finished", hook(workflow))
    gate, batch = start_gated_batch(workflow, tasks)

    async def scenario(session):
        call = waiting(session, workflow.session.session_id)
        await looks.get()
        assert not call.done()
        gate.set()
        return unwrap(await call)

    try:
        outcome = drive(serve_app.starlette(), scenario)
    finally:
        gate.set()
    assert outcome["uuid"] == batch.uuid
    assert outcome["completed_at"] is not None
    assert published == []
    assert workflow.session.has_ended is ended


def test_an_error_answers_at_once_with_wait(e2e_repo, looks):
    workflow, tasks, serve_app = gated(e2e_repo)
    session_id = workflow.session.session_id
    no_batch, unknown_uuid, unknown_session = call_tools(
        serve_app.starlette(),
        [
            ("batch", {"session_id": session_id, "wait": 999}),
            ("batch", {"session_id": session_id, "batch_uuid": "nope", "wait": 999}),
            ("batch", {"session_id": "gone", "wait": 999}),
        ],
    )
    assert "has no batch yet" in no_batch["error"]
    assert "'nope' is not in the history" in unknown_uuid["error"]
    assert "does not resolve" in unknown_session["error"]
    assert looks.empty()


class ContextMode:
    """A mode without a bearer that asks context() for the context of each
    request, for a tool that a test calls without an HTTP request."""

    checks_bearer = False

    def __init__(self, context):
        self.context = context

    def get_context(self, token):
        return self.context()


def expiring(seconds):
    """An authenticator whose credential expires seconds after each request.
    The expiry counts from the request, so the time a slow machine takes
    before the call does not use it up."""

    def local_until():
        return LOCAL.until(time.time() + seconds)

    return Authenticator(ContextMode(local_until))


def test_a_cancelled_call_leaves_nothing_on_the_loop(e2e_repo, looks):
    workflow, tasks, serve_app = gated(e2e_repo, loopback_authenticator())
    gate, batch = start_gated_batch(workflow, tasks)

    async def main():
        call = asyncio.ensure_future(
            serve_app.mcp_endpoint.batch(workflow.session.session_id, wait=999)
        )
        await asyncio.wait_for(looks.get(), HANG)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert asyncio.all_tasks() == {asyncio.current_task()}

    try:
        asyncio.run(main())
    finally:
        gate.set()
        batch.join(HANG)


def test_a_credential_that_expires_first_ends_the_wait(e2e_repo, looks):
    workflow, tasks, serve_app = gated(e2e_repo, expiring(0.05))
    gate, batch = start_gated_batch(workflow, tasks)

    async def main():
        return await asyncio.wait_for(
            serve_app.mcp_endpoint.batch(workflow.session.session_id, wait=999), HANG
        )

    try:
        outcome = asyncio.run(main())
        assert outcome["uuid"] == batch.uuid
        assert outcome["completed_at"] is None
        assert not looks.empty()
    finally:
        gate.set()
        batch.join(HANG)


def test_a_credential_without_an_expiry_waits_up_to_the_limit(e2e_repo, looks):
    workflow, tasks, serve_app = gated(e2e_repo, loopback_authenticator())
    endpoint = serve_app.mcp_endpoint
    assert endpoint._permissions().remaining() is None
    assert endpoint._wait_limit(999) == settings.MCP_WAIT_LIMIT
    assert endpoint._wait_limit(7) == 7
    assert endpoint._wait_limit(-5) == 0
    assert endpoint._wait_limit(float("inf")) == settings.MCP_WAIT_LIMIT
    gate, batch = start_gated_batch(workflow, tasks)

    async def main():
        call = asyncio.ensure_future(
            endpoint.batch(workflow.session.session_id, wait=999)
        )
        await asyncio.wait_for(looks.get(), HANG)
        assert not call.done()
        gate.set()
        return await asyncio.wait_for(call, HANG)

    try:
        outcome = asyncio.run(main())
    finally:
        gate.set()
    assert outcome["completed_at"] is not None


def test_a_wait_that_is_not_a_number_does_not_wait(e2e_repo, monkeypatch, looks):
    # The limits are short, so a NaN that passes them fails here and not
    # after HANG. A client in another language can send the JSON literal.
    monkeypatch.setattr(settings, "MCP_WAIT_LIMIT", 0.05)
    workflow, tasks, serve_app = gated(e2e_repo, expiring(0.05))
    endpoint = serve_app.mcp_endpoint
    assert endpoint._wait_limit(float("nan")) == 0
    gate, batch = start_gated_batch(workflow, tasks)

    async def main():
        return await asyncio.wait_for(
            endpoint.batch(workflow.session.session_id, wait=float("nan")), HANG
        )

    try:
        outcome = asyncio.run(main())
        assert outcome["uuid"] == batch.uuid
        assert outcome["completed_at"] is None
        assert looks.empty()
    finally:
        gate.set()
        batch.join(HANG)


def test_a_caller_without_the_view_permission_gets_the_refusal_and_no_look(
    e2e_repo, looks
):
    # The look has no permission check of its own. The refusal of the first
    # read must answer before a look, for a real batch and for a wrong uuid.
    stranger = PermissionContext(
        user="lucas", scopes=frozenset(), credential=CredentialKind.TICKET
    )

    def stranger_identity():
        return stranger

    workflow, tasks, serve_app = gated(
        e2e_repo, Authenticator(ContextMode(stranger_identity))
    )
    session_id = workflow.session.session_id
    gate, batch = start_gated_batch(workflow, tasks)

    async def main():
        return [
            await asyncio.wait_for(
                serve_app.mcp_endpoint.batch(session_id, batch_uuid, wait=999), HANG
            )
            for batch_uuid in (None, batch.uuid, "nope")
        ]

    try:
        answers = asyncio.run(main())
    finally:
        gate.set()
        batch.join(HANG)
    assert len({answer["error"] for answer in answers}) == 1
    assert "lacks my-gates:view_task" in answers[0]["error"]
    assert looks.empty()
