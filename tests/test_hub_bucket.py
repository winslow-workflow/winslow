"""The hub over a bucket: the signed requests, the publisher of a serve
process, the reader, and one round trip on a real bucket when the environment
names one."""

import hashlib
import os
import socket
import threading
import uuid
from datetime import datetime, timezone
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from winslow.client.feed import BatchView, SessionView, TaskView
from winslow.client.local import LocalAppClient
from winslow.exceptions import MisconfigurationError
from winslow.hub.bucket import (
    Bucket,
    BucketError,
    BucketRefused,
    ObjectMissing,
    StoredObject,
    _region,
    open_bucket,
    sign,
)
from winslow.hub.publisher import HEARTBEAT, StatusPublisher
from winslow.hub.reader import HubReader, PublishedServer
from winslow.hub.status import ServerStatus
from winslow.orchestrator import Command, Orchestrator, OrchestratorConfig
from winslow.session import SessionRegistry
from winslow.task.status import TaskStatus as S

from harness import gated_workflow, start_gated_batch
from test_client_websocket import wait_for

# Read before the no_hub fixture drops them.
REAL = {k: v for k, v in os.environ.items() if k.startswith("WINSLOW_HUB_")}
STAMP = "%Y-%m-%dT%H:%M:%S.000Z"


class FakeBucket:
    """An S3 endpoint in a thread. refusal is a (status, code) for every call."""

    def __init__(self):
        self.objects, self.ages, self.calls = {}, {}, []
        self.refusal = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, status, body=b""):
                self.send_response_only(status)
                self.send_header("Date", formatdate(usegmt=True))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_call(self):
                parts = urlsplit(self.path)
                key = unquote(parts.path).removeprefix("/status").lstrip("/")
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                fake.calls.append((self.command, key))
                assert self.headers["authorization"].startswith("AWS4-HMAC-SHA256")
                if fake.refusal:
                    status, code = fake.refusal
                    self.answer(status, f"<Error><Code>{code}</Code></Error>".encode())
                elif self.command == "PUT":
                    assert self.headers["content-type"] == "application/json"
                    fake.objects[key] = body
                    self.answer(200)
                elif self.command == "DELETE":
                    fake.objects.pop(key, None)
                    self.answer(204)
                elif key:
                    self.answer(
                        *(
                            (200, fake.objects[key])
                            if key in fake.objects
                            else (404, b"<Error><Code>NoSuchKey</Code></Error>")
                        )
                    )
                else:
                    self.answer(200, fake.listing(parse_qs(parts.query)))

            do_GET = do_PUT = do_DELETE = handle_call

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/status"

    def listing(self, query):
        """One object per page, so a reader must follow the token."""
        keys = sorted(k for k in self.objects if k.startswith(query["prefix"][0]))
        at = int(query.get("continuation-token", ["0"])[0])
        now = datetime.now(timezone.utc).timestamp()
        items = "".join(
            f"<Contents><Key>{key}</Key>"
            f"<ETag>{hashlib.md5(self.objects[key]).hexdigest()}</ETag>"
            f"<LastModified>{written:{STAMP}}</LastModified></Contents>"
            for key in keys[at : at + 1]
            for written in [
                datetime.fromtimestamp(now - self.ages.get(key, 0), timezone.utc)
            ]
        )
        more = at + 1 < len(keys)
        token = f"<NextContinuationToken>{at + 1}</NextContinuationToken>"
        return (
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"{items}{token if more else ''}</ListBucketResult>"
        ).encode()

    def count(self, method):
        return sum(1 for called, _ in self.calls if called == method)


@pytest.fixture
def fake():
    bucket = FakeBucket()
    yield bucket
    bucket.server.shutdown()
    bucket.server.server_close()


def bucket_of(fake, folder=""):
    return Bucket(fake.url + folder, "id", "secret")


def session(name="etl", **statuses):
    tasks = tuple(
        TaskView(label, status, 5.0, "ERROR - no page ✓", 4.0)
        for label, status in statuses.items()
    )
    batch = BatchView("b", "RUN", "RUNNING", 2, 1.0, 2.0, None)
    return SessionView(name, name, 1.0, tasks, batch)


def status(*sessions, project="book", port=8866, **fields):
    values = {"host": "vm", "pid": 1, **fields}
    return ServerStatus(project=project, port=port, sessions=sessions, **values)


class FakeClient:
    """An AppClient whose sessions never answer beyond their list."""

    def sessions(self):
        return ()


# --- the bucket ------------------------------------------------------------------


@pytest.mark.parametrize(
    "query, signature",
    [
        (
            "lifecycle=",
            "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543",
        ),
        (
            "max-keys=2&prefix=J",
            "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7",
        ),
    ],
)
def test_the_signature_equals_the_published_examples_of_aws(query, signature):
    headers = sign(
        "GET",
        f"https://examplebucket.s3.amazonaws.com/?{query}",
        b"",
        "AKIAIOSFODNN7EXAMPLE",
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "us-east-1",
        datetime(2013, 5, 24, tzinfo=timezone.utc),
    )
    assert headers["authorization"].endswith(f"Signature={signature}")


def test_a_bucket_stores_lists_and_deletes_inside_its_folder(fake):
    bucket = bucket_of(fake, "/team a")
    for name in ("servers/one", "servers/two", "other"):
        bucket.put(name, name.encode())
    assert "team a/servers/one" in fake.objects
    fake.ages["team a/servers/two"] = 100
    one, two = bucket.list("servers/")
    assert (one.key, two.key) == ("servers/one", "servers/two")
    assert one.age < 5 and 95 < two.age < 105
    assert bucket.get("servers/one") == b"servers/one"
    bucket.delete("servers/one")
    assert [stored.key for stored in bucket.list("servers/")] == ["servers/two"]


@pytest.mark.parametrize(
    "refusal, expected",
    [
        ((403, "AccessDenied"), BucketRefused),
        ((404, "NoSuchBucket"), BucketRefused),
        ((403, "RequestTimeTooSkewed"), BucketError),
        ((503, "SlowDown"), BucketError),
        ((400, "RequestTimeout"), BucketError),
        ((404, "NoSuchKey"), ObjectMissing),
    ],
)
def test_a_wrong_clock_and_a_busy_store_are_not_refusals(fake, refusal, expected):
    fake.refusal = refusal
    with pytest.raises(BucketError) as caught:
        bucket_of(fake).put("x", b"x")
    assert type(caught.value) is expected


@pytest.mark.parametrize(
    "url", ["s3://status", "http://host/status", "https://host", "status"]
)
def test_a_hub_path_is_the_https_url_of_a_bucket(url):
    with pytest.raises(MisconfigurationError, match="https URL of the bucket"):
        Bucket(url, "id", "secret")


def test_the_environment_opens_the_bucket_and_then_forgets_the_key(monkeypatch):
    assert open_bucket() is None
    monkeypatch.setenv("WINSLOW_HUB_PATH", "https://a.r2.cloudflarestorage.com/hub")
    monkeypatch.setenv("WINSLOW_HUB_KEY_ID", "id")
    with pytest.raises(MisconfigurationError, match="set WINSLOW_HUB_SECRET in"):
        open_bucket()
    monkeypatch.setenv("WINSLOW_HUB_SECRET", "secret")
    assert open_bucket("https://b.example/mine").url == "https://b.example/mine"
    assert "WINSLOW_HUB_SECRET" in os.environ
    assert open_bucket(forget=True).url.endswith("/hub")
    assert not [name for name in os.environ if name.startswith("WINSLOW_HUB_")]
    # A key without a path opens nothing, and the tasks must not inherit it.
    monkeypatch.setenv("WINSLOW_HUB_SECRET", "secret")
    assert open_bucket(forget=True) is None
    assert "WINSLOW_HUB_SECRET" not in os.environ


@pytest.mark.parametrize(
    "host, region",
    [
        ("a.r2.cloudflarestorage.com", "auto"),
        ("s3.amazonaws.com", "us-east-1"),
        ("s3.eu-west-1.amazonaws.com", "eu-west-1"),
        ("s3.dualstack.us-west-2.amazonaws.com", "us-west-2"),
        ("s3.us-west-004.backblazeb2.com", "us-west-004"),
    ],
)
def test_the_host_names_the_signing_region(host, region):
    assert _region(host) == region


def test_both_commands_take_the_hub_path():
    parser = Orchestrator.get_base_parser()
    serve = parser.parse_args(["serve", "--hub-path", "u"], OrchestratorConfig())
    hub = parser.parse_args(["hub", "connect", "--hub-path", "u"], OrchestratorConfig())
    assert serve.hub_path == hub.hub_path == "u"
    assert hub.action is Command.HUB


# --- the status --------------------------------------------------------------------


def test_a_status_survives_the_round_trip():
    sent = status(session(a=S.RUNNING, b=S.FAILED), claude_id="cse_01Ab")
    assert ServerStatus.decode(sent.encode()) == sent
    assert sent.claude_url == "https://claude.ai/code/session_01Ab"
    (bare,) = ServerStatus.decode(sent.without_logs().encode()).sessions
    assert {(task.log, task.logged_at) for task in bare.tasks} == {("", None)}


def test_a_line_with_an_odd_byte_still_publishes():
    odd = SessionView("s", "s", 1.0, (TaskView("a", S.FAILED, log="x\udcff"),))
    (sent,) = ServerStatus.decode(status(odd).encode()).sessions
    assert sent.tasks[0].log == "x?"


def test_the_key_names_the_claude_session_or_the_machine_and_the_port():
    assert status(claude_id="cse_1", port=9).key == "servers/cse_1-9.json"
    assert status(project="my book", host="mac.local").key == (
        "servers/mac.local-my-book-8866.json"
    )


@pytest.mark.parametrize("claude_id", [None, "cse_a/../b", "https://evil", ""])
def test_only_a_well_formed_id_becomes_a_link(claude_id):
    assert status(claude_id=claude_id).claude_url is None


@pytest.mark.parametrize("body", [b"", b"[]", b'{"version": 2}', b'{"version": 1}'])
def test_an_object_of_another_version_is_a_value_error(body):
    with pytest.raises(ValueError, match="another winslow version"):
        ServerStatus.decode(body)


# --- the publisher -------------------------------------------------------------------


def test_a_serve_process_publishes_its_batch_and_removes_its_object(e2e_repo, fake):
    workflow, tasks = gated_workflow(e2e_repo)
    registry = SessionRegistry()
    registry.register(workflow.session)
    client = LocalAppClient(registry, orchestrator=None, state_store=None)
    identity = ServerStatus.of_process("/x/book", 8866)
    publisher = StatusPublisher(bucket_of(fake), client, identity, interval=0.05)
    reader = HubReader(bucket_of(fake))

    def published():
        reader.poll()
        return [s for server in reader.servers for s in server.sessions]

    publisher.start()
    gate = None
    try:
        gate, batch = start_gated_batch(workflow, tasks)
        label = str(tasks["Gated"])

        def is_running():
            return label in [t.label for s in published() for t in s.running]

        def is_idle():
            sessions = published()
            return sessions and not sessions[0].is_busy

        def is_gone():
            return not fake.objects

        wait_for(is_running, "the running task never arrived")
        (server,) = reader.servers
        assert server.server.label == f"book @{socket.gethostname()}"
        assert server.is_busy and server.runs_in(socket.gethostname(), {os.getpid()})
        gate.set()
        assert batch.join(20)
        wait_for(is_idle, "the end of the batch never arrived")
        # The session ends: the server has nothing to show.
        workflow.session.end()
        wait_for(is_gone, "the object stayed")
    finally:
        if gate is not None:
            gate.set()
        publisher.close()
    assert fake.objects == {}


@pytest.fixture
def publisher(fake, monkeypatch):
    """A publisher whose sessions the test sets, without its thread."""
    made = StatusPublisher(bucket_of(fake), FakeClient(), status())

    def nothing(*args):
        pass

    made._follower = SimpleNamespace(
        sessions=(session(a=S.RUNNING),), follow=nothing, close=nothing
    )
    return made


def test_only_a_change_or_the_heartbeat_writes(fake, publisher):
    publisher.publish()
    publisher.publish()
    assert fake.count("PUT") == 1
    publisher._follower.sessions = (session(a=S.FAILED),)
    publisher.publish()
    assert fake.count("PUT") == 2
    publisher._stored_at -= HEARTBEAT
    publisher.publish()
    assert fake.count("PUT") == 3


def test_a_failed_write_is_tried_again_and_a_refusal_stops(fake, publisher):
    fake.refusal = (503, "SlowDown")
    assert publisher._attempt(publisher.publish)
    fake.refusal = None
    assert publisher._attempt(publisher.publish)
    assert len(fake.objects) == 1
    publisher._follower.sessions = (session(a=S.FAILED),)
    fake.refusal = (403, "AccessDenied")
    assert not publisher._attempt(publisher.publish)


def test_a_server_without_sessions_removes_the_object_of_a_dead_one(fake, publisher):
    fake.objects[status().key] = b"old"
    publisher._follower.sessions = ()
    publisher.publish()
    publisher.publish()
    assert fake.objects == {}
    assert fake.count("DELETE") == 1


# --- the reader ------------------------------------------------------------------------


def test_the_reader_reads_a_changed_object_once_and_forgets_an_old_one(fake):
    bucket, reader = bucket_of(fake), HubReader(bucket_of(fake))
    live, silent, old = (status(session(a=S.RUNNING), port=p) for p in (1, 2, 3))
    for each in (live, silent, old):
        bucket.put(each.key, each.encode())
    bucket.put("servers/broken.json", b"?")
    fake.ages = {silent.key: 1200, old.key: 8 * 86400}
    reader.poll()
    by_key = {server.key: server for server in reader.servers}
    assert set(by_key) == {live.key, silent.key, "servers/broken.json"}
    assert by_key[live.key].silent_for is None and by_key[live.key].is_busy
    assert by_key[silent.key].silent_for > 1190 and not by_key[silent.key].is_busy
    assert "another winslow version" in by_key["servers/broken.json"].note

    fake.calls.clear()
    reader.poll()
    # Three list pages and one more, and no object read.
    assert all(key == "" for _, key in fake.calls)

    fake.refusal = (403, "AccessDenied")
    reader.poll()
    assert "403 AccessDenied" in reader.note
    assert len(reader.servers) == 3

    # Nobody knows whether a server still runs while the bucket is away.
    reader._read_at -= 600
    reader.poll()
    assert all(server.silent_for for server in reader.servers)


def test_an_object_the_key_cannot_read_becomes_a_note():
    def refuse(key):
        raise BucketRefused("no permission")

    def list_stored(prefix):
        return (StoredObject("servers/x.json", "e", 1.0),)

    reader = HubReader(SimpleNamespace(list=list_stored, get=refuse))
    reader.poll()
    assert [server.note for server in reader.servers] == ["no permission"]


def test_a_published_server_carries_its_place_in_the_label():
    server = PublishedServer("k", "e", 1.0, status(claude_id="cse_1"))
    assert server.server.label == "book (cloud)"
    assert server.server.pid is None


# --- a real bucket ----------------------------------------------------------------------


@pytest.mark.skipif(len(REAL) < 3, reason="the environment names no hub bucket")
def test_a_real_bucket_takes_the_round_trip():
    url = f"{REAL['WINSLOW_HUB_PATH'].rstrip('/')}/test-{uuid.uuid4().hex}"
    key_id, secret = REAL["WINSLOW_HUB_KEY_ID"], REAL["WINSLOW_HUB_SECRET"]
    bucket, sent = Bucket(url, key_id, secret), status(session(a=S.RUNNING))
    reader = HubReader(bucket)
    try:
        bucket.put(sent.key, sent.encode())
        reader.poll()
        assert reader.note is None
        assert [server.status for server in reader.servers] == [sent]
        with pytest.raises(BucketRefused):
            Bucket(url, key_id, "x" * 64).put(sent.key, b"{}")
    finally:
        bucket.delete(sent.key)
    assert bucket.list("") == ()
