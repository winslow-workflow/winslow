"""The REST endpoint: the queries it passes to the store, the credential and
the permission of each request, and the answers to a bad request."""

import asyncio
import socket
import threading
from datetime import UTC, datetime

import httpx2
import pytest
from starlette.testclient import TestClient

from winslow.access.permissions import CredentialKind, PermissionContext, expand
from winslow.performance import (
    BatchFilter,
    BatchOrder,
    BatchPage,
    TaskBatches,
    TaskPerformance,
    TaskSteps,
    WorkflowHistory,
)
from winslow.serve import create_app
from winslow.session import SessionRegistry

from harness import (
    bare_orchestrator,
    fixed_authenticator,
    loopback_authenticator,
    scratch_state_store,
    serve_authenticator,
)

BASE = "http://127.0.0.1:8866"
STEPS = "steps?workflow=etl&task=load"
DEEP = '{"a":' * 21 + "1" + "}" * 21
TASK = TaskPerformance(
    task="load",
    index=0,
    batches=2,
    executions=3,
    check_seconds=0.5,
    run_seconds=None,
    full_seconds=1.5,
    attempts=2,
    errors=1,
    error_rate=0.5,
)


class RecordingStore:
    """The four performance reads, with the arguments of the last call."""

    def __init__(self):
        self.asked = None

    def load_performance_workflows(self):
        return [WorkflowHistory("etl", ({"day": 1},)), WorkflowHistory("reports", ())]

    def load_performance_tasks(self, batches):
        self.asked = batches
        return [TASK]

    def load_performance_batches(self, batches, task, page):
        self.asked = (batches, task, page)
        return TaskBatches(total=0, batches=())

    def load_performance_steps(self, workflow, batch_uuid, task):
        self.asked = (workflow, batch_uuid, task)
        return TaskSteps(workflow, batch_uuid, task) if batch_uuid == "b1" else None


def viewer(*scopes):
    return fixed_authenticator(
        PermissionContext(
            user="ada", scopes=expand(scopes), credential=CredentialKind.TOKEN
        )
    )


def api(
    store=None,
    authenticator=None,
    endpoints=("api",),
    base_url=BASE,
    host=BASE,
    **options,
):
    app = create_app(
        SessionRegistry(),
        authenticator or loopback_authenticator(),
        orchestrator=bare_orchestrator(),
        state_store=store or RecordingStore(),
        endpoints=endpoints,
        base_url=base_url,
        **options,
    )
    return TestClient(app, base_url=host)


def get(client, path, **options):
    return client.get(f"/api/performance/{path}", **options)


def test_the_tasks_answer_as_json_and_the_filter_reaches_the_store():
    store = RecordingStore()
    answer = get(
        api(store),
        "tasks",
        params={
            "workflow": "etl",
            "parameters": '{"day": 1}',
            "since": "2026-01-01T00:00:00+00:00",
            "until": "2026-01-02T00:00:00Z",
        },
    )
    assert answer.status_code == 200
    (row,) = answer.json()["tasks"]
    assert (row["task"], row["run_seconds"], row["error_rate"]) == ("load", None, 0.5)
    assert store.asked == BatchFilter(
        "etl",
        {"day": 1},
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 2, tzinfo=UTC),
    )


def test_the_batches_take_an_order_and_a_page():
    store = RecordingStore()
    query = "batches?workflow=etl&task=load"
    assert get(api(store), query).json() == {"total": 0, "batches": []}
    assert store.asked == (BatchFilter("etl"), "load", BatchPage())
    get(api(store), f"{query}&order=full_seconds&direction=asc&limit=5&offset=10")
    assert store.asked[2] == BatchPage(BatchOrder.FULL, False, 5, 10)


@pytest.mark.parametrize(
    "path, reason",
    [
        ("tasks", "workflow is required"),
        ("tasks?workflow=etl&since=2026-01-01", "since="),
        ("tasks?workflow=etl&parameters=[1]", "not a JSON object"),
        ('tasks?workflow=etl&parameters={"a":NaN}', "not a JSON object"),
        ('tasks?workflow=etl&parameters={"a":"\\ud800"}', "JSON object"),
        (f"tasks?workflow=etl&parameters={DEEP}", "20 levels"),
        ("tasks?workflow=etl&since=0001-01-01T00:00:00%2B14:00", "since="),
        ('tasks?workflow=etl&parameters={"a":1e400}', "JSON object"),
        ("tasks?workflow=etl&sinse=x", "sinse"),
        ("batches?workflow=etl", "task is required"),
        ("batches?workflow=etl&task=load&limit=501", "1 to 500"),
        ("batches?workflow=etl&task=load&limit=x", "whole number"),
        ("batches?workflow=etl&task=load&order=name", "run_seconds"),
    ],
)
def test_a_bad_query_names_the_parameter(path, reason):
    answer = get(api(), path)
    assert answer.status_code == 400
    assert reason in answer.json()["error"]


def test_the_steps_of_an_unknown_batch_answer_404():
    assert get(api(), f"{STEPS}&batch=b1").json()["batch_uuid"] == "b1"
    assert get(api(), f"{STEPS}&batch=b2").status_code == 404


def test_a_request_without_a_credential_answers_401():
    answer = get(api(authenticator=serve_authenticator()), "workflows")
    assert answer.status_code == 401
    assert answer.headers["www-authenticate"] == "Bearer"


def test_each_read_needs_view_task_on_the_workflow(monkeypatch):
    from winslow.session import AppActionHandler

    # Both names resolve to a scope, as collected workflows do.
    monkeypatch.setattr(AppActionHandler, "scope_of", _same_name)
    client = api(authenticator=viewer("etl:view_task"))
    bearer = {"Authorization": "Bearer t"}
    listed = get(client, "workflows", headers=bearer).json()["workflows"]
    assert [row["workflow"] for row in listed] == ["etl"]
    assert get(client, "tasks?workflow=etl", headers=bearer).status_code == 200
    for path in ("tasks?workflow=reports", "batches?workflow=reports&task=load"):
        answer = get(client, path, headers=bearer)
        assert answer.status_code == 403
        assert "'reports'" in answer.json()["error"]


def _same_name(self, workflow):
    return workflow


def test_a_refusal_tells_neither_the_scope_nor_what_exists(monkeypatch):
    from winslow.session import AppActionHandler

    monkeypatch.setattr(AppActionHandler, "scope_of", {"etl": "finance"}.get)
    store = RecordingStore()
    client = api(store, viewer("other:view_task"))
    bearer = {"Authorization": "Bearer t"}

    def refusal(path):
        answer = get(client, path, headers=bearer)
        return answer.status_code, answer.json()["error"]

    known, unknown = refusal("tasks?workflow=etl"), refusal("tasks?workflow=gone")
    assert known == (403, unknown[1].replace("gone", "etl"))
    # The refusal comes before the read, so a batch that exists changes nothing.
    assert refusal(f"{STEPS}&batch=b1") == refusal(f"{STEPS}&batch=b2") == known
    assert store.asked is None


def test_a_workflow_no_longer_collected_needs_the_permission_on_every_scope():
    bearer = {"Authorization": "Bearer t"}
    one = api(authenticator=viewer("etl:view_task"))
    assert get(one, "tasks?workflow=etl", headers=bearer).status_code == 403
    every = api(authenticator=viewer("*:view_task"))
    assert get(every, "tasks?workflow=etl", headers=bearer).status_code == 200


def test_a_store_without_the_reads_answers_501():
    answer = get(api(scratch_state_store()), "workflows")
    assert answer.status_code == 501
    assert "STATE_STORE" in answer.json()["error"]


def test_a_foreign_host_name_is_refused_where_no_credential_is_needed():
    assert get(api(host="http://evil.example"), "workflows").status_code == 400
    for host in ("localhost:8866", "[::1]:8866"):
        assert get(api(), "workflows", headers={"Host": host}).status_code == 200
    everywhere = "http://0.0.0.0:8866"
    for host in (socket.gethostname(), "10.0.0.7", "[fe80::1]"):
        headers = {"Host": f"{host}:8866"}
        answer = get(api(base_url=everywhere), "workflows", headers=headers)
        assert answer.status_code == 200
    evil = api(base_url=everywhere, host="http://evil.example:8866")
    assert get(evil, "workflows").status_code == 400


def test_a_malformed_host_is_refused_and_the_case_of_a_name_does_not_count():
    for host in ("[", "[::1"):
        answer = get(api(), "workflows", headers={"Host": host})
        assert answer.status_code == 400
    named = api(base_url="http://EtlHost:8866", host="http://etlhost:8866")
    assert get(named, "workflows").status_code == 200


def test_an_offset_reaches_the_store_as_utc():
    store = RecordingStore()
    get(api(store), "tasks?workflow=etl&since=2026-01-01T00:00:00%2B23:59")
    assert store.asked.since == datetime(2025, 12, 31, 0, 1, tzinfo=UTC)


def test_a_listed_origin_reads_with_its_credential():
    client = api(allowed_origins=("http://front.example",))
    asked = {"Access-Control-Request-Method": "GET"}
    asked["Access-Control-Request-Headers"] = "authorization"

    def allowed(origin):
        path = "/api/performance/workflows"
        preflight = client.options(path, headers={"Origin": origin, **asked})
        answer = client.get(path, headers={"Origin": origin})
        header = "access-control-allow-origin"
        return preflight.headers.get(header), answer.headers.get(header)

    assert allowed("http://front.example") == ("http://front.example",) * 2
    assert allowed("http://other.example") == (None, None)


def test_a_star_origin_opens_nothing():
    client = api(allowed_origins=("*",))
    answer = get(client, "workflows", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in answer.headers


def test_slow_reads_leave_the_threads_of_the_loop_free():
    release, names = threading.Event(), set()

    class SlowStore(RecordingStore):
        def load_performance_workflows(self):
            names.add(threading.current_thread().name.rpartition("_")[0])
            release.wait(5)
            return []

    app = api(SlowStore()).app

    async def scenario():
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=BASE) as client:
            path = "/api/performance/workflows"
            reads = [asyncio.create_task(client.get(path)) for _ in range(40)]
            await asyncio.sleep(0.1)
            await asyncio.wait_for(asyncio.to_thread(release.is_set), 1)
            release.set()
            return [answer.status_code for answer in await asyncio.gather(*reads)]

    assert asyncio.run(scenario()) == [200] * 40
    assert names == {"winslow-api"}


def test_a_read_that_takes_too_long_answers_503():
    class SlowStore(RecordingStore):
        def load_performance_workflows(self):
            raise TimeoutError("pick a shorter interval")

    answer = get(api(SlowStore()), "workflows")
    assert (answer.status_code, answer.json()["error"]) == (
        503,
        "pick a shorter interval",
    )


def test_the_endpoint_is_off_by_default_and_works_beside_mcp():
    assert get(api(endpoints=("ws",)), "workflows").status_code == 404
    assert get(api(endpoints=("ws", "mcp", "api")), "workflows").status_code == 200
