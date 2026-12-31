"""The history read answers one page: the latest batches, oldest first. A client
pages back with before. The websocket client accepts a large single answer as
a backstop."""

import asyncio
import threading

import pytest

from winslow.client.base import full_history
from winslow.client.local import LocalSessionClient
from winslow.client.websocket import RemoteAppClient
from winslow.conf import settings
from winslow.exceptions import RequestError

from harness import TOKEN, by_name
from test_client_websocket import ServedProcess, registered
from test_serve_mcp import call_tools, mcp_app


def checked(e2e_repo, count):
    """A session with count finished check batches over Alpha."""
    workflow, session, registry = registered(e2e_repo)
    client = LocalSessionClient(session)
    alpha = by_name(workflow)["Alpha"]
    for _ in range(count):
        ack = client.check_tasks(keys=(alpha.identity_key,))
        workflow.runner.get_batch(ack.batch_uuid).wait()
    return workflow, session, registry, client


def uuids(rows):
    return [row.uuid for row in rows]


def test_history_answers_the_latest_page_oldest_first(e2e_repo):
    workflow, session, registry, client = checked(e2e_repo, 25)
    all_uuids = [batch.uuid for batch in workflow.runner.batches]

    assert settings.HISTORY_PAGE_SIZE == 20
    assert uuids(client.history()) == all_uuids[-20:]
    assert uuids(client.history(limit=3)) == all_uuids[-3:]
    assert uuids(client.history(limit=100)) == all_uuids


def test_before_pages_back_to_an_empty_page(e2e_repo):
    workflow, session, registry, client = checked(e2e_repo, 12)
    pages, before = [], None

    while page := client.history(limit=5, before=before):
        pages.append(uuids(page))
        before = page[0].uuid

    assert [len(page) for page in pages] == [5, 5, 2]
    collected = [uuid for page in reversed(pages) for uuid in page]
    assert collected == [batch.uuid for batch in workflow.runner.batches]


def test_full_history_reads_every_page_oldest_first(e2e_repo, monkeypatch):
    monkeypatch.setattr(settings, "HISTORY_PAGE_SIZE", 4)
    workflow, session, registry, client = checked(e2e_repo, 10)
    reads = []
    history = client.history

    def recorded_history(**kw):
        reads.append(kw)
        return history(**kw)

    monkeypatch.setattr(client, "history", recorded_history)

    rows = full_history(client)

    assert uuids(rows) == [batch.uuid for batch in workflow.runner.batches]
    # Three pages of 4, 4 and 2 batches, then the empty page that ends it.
    assert len(reads) == 4


def test_before_names_a_running_batch(e2e_repo):
    workflow, session, registry, client = checked(e2e_repo, 3)
    gate = threading.Event()
    alpha = by_name(workflow)["Alpha"]

    def check():
        gate.wait(5)
        return True

    alpha.check = check
    ack = client.check_tasks(keys=(alpha.identity_key,))
    try:
        assert uuids(client.history(before=ack.batch_uuid)) == [
            batch.uuid for batch in workflow.runner.batches[:3]
        ]
    finally:
        gate.set()
        workflow.runner.get_batch(ack.batch_uuid).wait()


def test_a_new_batch_does_not_shift_the_pages_behind_it(e2e_repo):
    workflow, session, registry, client = checked(e2e_repo, 6)
    first = client.history(limit=3)

    alpha = by_name(workflow)["Alpha"]
    ack = client.check_tasks(keys=(alpha.identity_key,))
    workflow.runner.get_batch(ack.batch_uuid).wait()
    second = client.history(limit=3, before=first[0].uuid)

    all_uuids = [batch.uuid for batch in workflow.runner.batches]
    assert uuids(first) == all_uuids[3:6]
    assert uuids(second) == all_uuids[0:3]


def test_a_wrong_page_request_is_refused_with_direction(e2e_repo):
    workflow, session, registry, client = checked(e2e_repo, 1)

    for limit in (0, -3, True, 2.5):
        with pytest.raises(
            RequestError, match=f"int limit of 1 or more, got {limit!r}"
        ):
            client.history(limit=limit)
    with pytest.raises(
        RequestError, match="'nope' is not in the history.*pass the uuid of a row"
    ):
        client.history(before="nope")


def test_the_websocket_and_mcp_page_the_same_way(e2e_repo):
    workflow, session, registry, client = checked(e2e_repo, 4)
    before = client.history(limit=2)[0].uuid
    local = client.history(limit=2, before=before)

    process = ServedProcess(registry).start()
    remote_client = RemoteAppClient(process.url, token=TOKEN).connect()
    try:
        remote = remote_client.session(session.session_id).history(
            limit=2, before=before
        )
    finally:
        remote_client.close()
        process.stop()
    (served,) = call_tools(
        mcp_app(registry),
        [
            (
                "history",
                {"session_id": session.session_id, "limit": 2, "before": before},
            )
        ],
    )

    assert remote == local
    assert [row["uuid"] for row in served] == uuids(local)


def test_the_websocket_carries_an_answer_over_one_mebibyte(e2e_repo, monkeypatch):
    # Eight contexts of 168 KB: the answer that dropped the connection before.
    monkeypatch.setattr(settings, "SIGNAL_CONTEXT_SIZE_BYTES", 200_000)
    workflow, session, registry = registered(e2e_repo, "my-actions")
    task = by_name(workflow)["NeedsApproval"]
    blob = {"text": "x" * 168_000}

    def check():
        return task.require_action("why", context=blob)

    task.check = check
    client = LocalSessionClient(session)
    for _ in range(8):
        ack = client.check_tasks(keys=(task.identity_key,))
        workflow.runner.get_batch(ack.batch_uuid).wait()

    process = ServedProcess(registry).start()
    remote_client = RemoteAppClient(process.url, token=TOKEN).connect()
    try:
        rows = remote_client.session(session.session_id).history()
    finally:
        remote_client.close()
        process.stop()

    assert len(rows) == 8
    assert all(row.tasks[task.identity_key].signal_context == blob for row in rows)


def test_the_tui_refreshes_a_batch_older_than_one_page(e2e_repo):
    """The history pane refreshes one batch by its uuid, so a batch that left
    the latest page still gets its final outcomes."""
    from types import SimpleNamespace

    from winslow.ui.builtin_plugins.workflow.history import HistoryPane

    workflow, session, registry, client = checked(e2e_repo, 25)
    oldest = workflow.runner.batches[0].uuid
    alpha = by_name(workflow)["Alpha"]
    updated = []

    def ignore(*args, **kwargs):
        pass

    pane = SimpleNamespace(
        client=client,
        _rows={
            (oldest, alpha.identity_key): SimpleNamespace(update_outcome=updated.append)
        },
        _cards={},
        _apply_visibility=ignore,
        notify=ignore,
    )

    asyncio.run(HistoryPane._refresh_outcomes(pane, oldest))

    assert updated == [client.batch(oldest).tasks[alpha.identity_key]]
    assert oldest not in uuids(client.history())
