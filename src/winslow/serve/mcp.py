"""The MCP endpoint: one tool per port read and action, over the same
LocalAppClient the local TUI consumes (see winslow.client). The acks and
the refusals travel as tool results, so an agent reads every reason as
data. Blocking work runs on worker threads. Requires the [mcp] extra."""

import asyncio
from contextlib import suppress
from functools import partial

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl

from winslow._meta import _tagged
from winslow.client.base import AppClient, SessionClient
from winslow.conf import settings
from winslow.exceptions import CredentialRefused, RequestError
from winslow.access.permissions import PermissionContext
from winslow.protocol.codec import CODEC
from winslow.task.context import scoped_permissions


class WinslowAccessToken(AccessToken):
    """The AccessToken of the SDK with the PermissionContext of the request
    on it. The SDK reads expires_at for its own expiry check, as an int
    second; the context keeps the float one."""

    context: PermissionContext


class BearerTokenVerifier(TokenVerifier):
    """The bearer token of one MCP request, through the same mode rule the
    websocket connection request runs (see CredentialMode.get_context). The
    token carries the whole context, so the tool call reads the stores once
    (see Authenticator.mcp_context)."""

    def __init__(self, mode, scopes=()):
        self.mode = mode
        # The scopes the resource metadata lists. The SDK checks them against
        # the required scopes of the metadata, and a credential carries no
        # scope claim of its own, so every accepted token gets the whole list.
        self.scopes = list(scopes)

    async def verify_token(self, token):
        try:
            context = await asyncio.to_thread(self.mode.get_context, token)
        except CredentialRefused:
            return None
        return WinslowAccessToken(
            token=token,
            client_id=context.user,
            scopes=self.scopes,
            expires_at=None if context.expires_at is None else int(context.expires_at),
            context=context,
        )


def tool(method=None, *, description=None):
    """Mark a method as an MCP tool. _register_tools collects the marked
    methods in declaration order (see McpEndpoint).

    description is a callable that returns the text for the agent, in place
    of the docstring. A text that names a setting needs it: the settings
    module of the project is not loaded when this module is imported."""
    if method is None:
        return partial(tool, description=description)
    method._mcp_tool = True
    method._mcp_description = description
    return method


def batch_description():
    return (
        'Return the outcomes of one batch: the read for "how did my batch go", '
        "with the batch_uuid of the ack of run_tasks or check_tasks. Each task "
        "has its status and its signal_message, which is the text behind a "
        "BLOCKED, FAILED or ACTION_REQUIRED status. signal_context is the "
        "structured data of that message, or null. Without batch_uuid, the tool "
        "reads the latest batch of the session. wait is a number of seconds: the "
        "call answers when the batch is complete. When the time is over first, "
        "the answer has completed_at null: call batch with the same batch_uuid "
        f"and wait again. The server lowers wait to {settings.MCP_WAIT_LIMIT:g} "
        "seconds."
    )


# The seconds between two looks of a waiting batch call. A batch answers this
# much late at most, and each waiting call costs one timer per interval. Raise
# it when many calls wait at one time and the CPU of the looks matters.
LOOK_INTERVAL = 0.5


def is_final(outcome):
    """True for a batch read that a wait cannot change: a refusal, or the
    outcome of a complete batch. The test is completed_at and not the name of
    a status, so a batch that ends in any way answers."""
    return "error" in outcome or outcome["completed_at"] is not None


class McpEndpoint:
    """The MCPServer of one serve process. The tools read through the port
    of the ServeApp and submit through submit_guarded, so a broken action
    reaches the agent as a refused ack."""

    def __init__(self, serve_app, base_url):
        self.serve_app = serve_app
        self._base_url = base_url
        # The shutdown sets this event and never clears it, so it releases
        # every waiting batch call and a call that arrives later does not
        # wait (see close_streams). Without it, each waiting call holds its
        # connection until uvicorn cancels the request with an error log.
        self.closing = asyncio.Event()
        # The environment is in the identity of the server, so an agent with
        # several deployments tells them apart by name.
        self.server = MCPServer(
            name=f"{settings.SERVICE_NAME}-{settings.ENV}",
            instructions=(
                f"The live sessions of {settings.SERVICE_NAME} in the {settings.ENV} "
                "environment. list_sessions and "
                "descriptors show what runs and what can run; the read tools "
                "serve snapshots, history, logs and caches; the action tools "
                "answer with an ack: accepted, or refused with the reason."
            ),
            **self._auth_settings(base_url),
        )
        self._register_tools()

    def _auth_settings(self, base_url):
        authenticator = self.serve_app.authenticator
        if not authenticator.mode.checks_bearer:
            return {}
        # The resource metadata names the server an agent logs in at: the
        # issuer of the first listed backend that has one, else this server,
        # which issues nothing. The backends check the audience of a ticket
        # and an OIDC token themselves (SERVE_PUBLIC_URL), so the SDK does not
        # compare the resource.
        chain = authenticator.mode.chain
        issuing = next((b for b in chain.backends if b.authorization_server), None)
        issuer = issuing.authorization_server if issuing else base_url
        scopes = list(issuing.scopes) if issuing else []
        return {
            "token_verifier": BearerTokenVerifier(authenticator.mode, scopes),
            "auth": AuthSettings(
                issuer_url=AnyHttpUrl(issuer),
                resource_server_url=AnyHttpUrl(f"{base_url}/mcp"),
                validate_token_resource=False,
                required_scopes=scopes or None,
            ),
        }

    def streamable_http_app(self):
        # The DNS rebinding protection of the SDK allows loopback hosts only by
        # default. The serve host must pass its own Host header.
        host = self._base_url.split("//", 1)[-1].split("/", 1)[0].split(":", 1)[0]
        return self.server.streamable_http_app(
            transport_security=TransportSecuritySettings(
                allowed_hosts=[host, f"{host}:*", "127.0.0.1:*", "localhost:*"]
            )
        )

    @property
    def session_manager(self):
        return self.server.session_manager

    def close_listen_streams(self):
        """End every open subscriptions/listen stream with its final frame. A
        stream lives as long as its client, so the shutdown ends the streams
        before it waits for the connections (see ServeApp.close_streams)."""
        entry = self.server._lowlevel_server.get_request_handler("subscriptions/listen")
        if entry is not None:
            entry.handler.close()

    def close_streams(self):
        self.closing.set()
        self.close_listen_streams()

    def _permissions(self):
        """The PermissionContext of the request (see Authenticator.mcp_context)."""
        return self.serve_app.authenticator.mcp_context(get_access_token())

    async def _submit(self, action, session_id=None):
        """The ack of the action as a dict (see ServeApp.submit). An unknown
        session id answers the refused ack shape, so an agent reads it as data."""
        try:
            with scoped_permissions(self._permissions()):
                ack = await self.serve_app.submit(action, session_id)
        except RequestError as exc:
            return {"accepted": False, "reason": str(exc)}
        return CODEC.dump(ack)

    async def _read(self, spec, *args, session_id=None, **kwargs):
        """One port read as a tool result (see ServeApp.read). A refusal
        answers {'error': reason}, so an agent reads it as data."""
        try:
            with scoped_permissions(self._permissions()):
                result = await self.serve_app.read(
                    spec, session_id, spec.bind(args, kwargs)
                )
        except RequestError as exc:
            return {"error": str(exc)}
        return CODEC.dump(result)

    def _register_tools(self):
        for method in _tagged(type(self), "_mcp_tool"):
            describe = method._mcp_description
            self.server.add_tool(
                getattr(self, method.__name__),
                description=describe and describe(),
            )

    def _wait_limit(self, wait):
        """The seconds one batch call can wait. The expiry of a credential is
        tested when the request arrives and not again, so the time the
        credential has left bounds the wait here."""
        bounds = (
            # A NaN is not above 0, so it counts as no wait. As a bound it
            # passes every comparison with the deadline, and the call waits
            # past the limit and past the credential.
            wait if wait > 0 else 0,
            settings.MCP_WAIT_LIMIT,
            self._permissions().remaining(),
        )
        return min(bound for bound in bounds if bound is not None)

    def _completed(self, session_id, batch_uuid):
        """One look of a waiting batch call, on the event loop. A read through
        ServeApp.read takes a worker thread and builds a whole outcome. That
        is too much for a look that repeats (see LOOK_INTERVAL).

        The look runs without the permission context of the caller. The
        first read of the call is guarded, and a refusal there answers
        before any look.

        A session or a batch that is gone counts as complete: the wait
        ends, and the last read of the call answers with the reason."""
        try:
            return self.serve_app.local.session(session_id).batch_completed(batch_uuid)
        except (KeyError, RequestError):
            return True

    @tool
    async def list_sessions(self) -> list:
        """The live sessions of this server."""
        return await self._read(AppClient.sessions)

    @tool
    async def run_tasks(
        self, session_id: str, keys: list[str], options: dict | None = None
    ) -> dict:
        """Submit a run batch for the given task identity keys. options
        carries the batch options of this submit, for example
        {"force_run": true} (see batch_options for the baseline)."""
        return await self._submit(
            SessionClient.run_tasks.build(dict(keys=keys, options=options)), session_id
        )

    @tool
    async def check_tasks(
        self, session_id: str, keys: list[str], options: dict | None = None
    ) -> dict:
        """Submit a check batch for the given task identity keys. options
        works as in run_tasks."""
        return await self._submit(
            SessionClient.check_tasks.build(dict(keys=keys, options=options)),
            session_id,
        )

    @tool
    async def stop_batch(self, session_id: str, batch_uuid: str) -> dict:
        """Request a stop of one live batch."""
        return await self._submit(
            SessionClient.stop_batch.build(dict(batch_uuid=batch_uuid)), session_id
        )

    @tool
    async def end_session(self, session_id: str, force: bool = False) -> dict:
        """End the session. force stops its running batches first."""
        return await self._submit(
            SessionClient.end_session.build(dict(force=force)), session_id
        )

    @tool
    async def load_cache_entries(self, session_id: str, entries: list) -> dict:
        """Load the given cache entries. Each entry is a
        [cache_name, entry_name] pair (see caches)."""
        return await self._submit(
            SessionClient.load_cache_entries.build(dict(entries=entries)), session_id
        )

    @tool
    async def clear_cache_entries(self, session_id: str, entries: list) -> dict:
        """Clear the given cache entries. entries works as in
        load_cache_entries."""
        return await self._submit(
            SessionClient.clear_cache_entries.build(dict(entries=entries)), session_id
        )

    @tool
    async def descriptors(self) -> dict:
        """The workflows this server can start (their options fill the
        `values` of start_session) and the orchestrator overrides."""
        return await self._read(AppClient.descriptors)

    @tool
    async def manifests(self) -> list:
        """The open manifests of dead sessions. restore_session rebuilds
        one under its stored session id."""
        return await self._read(AppClient.manifests)

    @tool
    async def host_stats(self) -> dict:
        """The resources of the host that runs the sessions: memory in
        bytes, the cpu load since the previous sample and the hostname."""
        return await self._read(AppClient.host_stats)

    @tool
    async def start_session(
        self, workflow: str, overrides: dict | None = None, values: dict | None = None
    ) -> dict:
        """Create one live session of the named workflow. The ack carries its
        SessionInfo under `session`, or a refusal with the reason."""
        return await self._submit(
            AppClient.create_session.build(
                dict(workflow=workflow, overrides=overrides, values=values)
            )
        )

    @tool
    async def restore_session(self, session_id: str) -> dict:
        """Rebuild one dead session from its open manifest (see manifests).
        The ack carries its SessionInfo under `session`."""
        return await self._submit(
            AppClient.restore_session.build(dict(session_id=session_id))
        )

    @tool
    async def snapshot(self, session_id: str) -> dict:
        """The current state of the session: `tasks` maps each identity key
        to its status (the keys feed run_tasks and check_tasks), plus the
        batches and the session log backlog."""
        return await self._read(SessionClient.snapshot, session_id=session_id)

    @tool
    async def roster(self, session_id: str) -> list:
        """One stub task capture per task, in launch order."""
        return await self._read(SessionClient.roster, session_id=session_id)

    @tool
    async def task_detail(self, session_id: str, task_key: str) -> dict:
        """The full capture of one task: attributes, docs, source."""
        return await self._read(
            SessionClient.task_detail, task_key, session_id=session_id
        )

    @tool
    async def dependency_statuses(self, session_id: str, task_key: str) -> list:
        """The live status of each dependency of one task, in pipeline order:
        key, label and status. A skipped dependency is left out."""
        return await self._read(
            SessionClient.dependency_statuses, task_key, session_id=session_id
        )

    @tool
    async def runnability(self, session_id: str, task_key: str) -> dict:
        """What holds back a run of one task. Call it for a FAILED task before
        run_tasks. dependencies: each unsatisfied dependency with key, label,
        status and active. For active true, wait and read again. For active
        false, check or run that dependency first, because a run of the task
        ends BLOCKED while it stays. constraints: one result per runnability
        constraint. can_run: the result of the can_run of the task. Each
        result has name, passed, message, context and error. passed null
        means not called, or an error where error has text. The tool
        calls these gates of the task, up to the first gate that does not
        pass. It calls them where dependencies is empty, no batch works on
        the task and the task is not skipped. A run can go on where
        dependencies is empty and each passed is true."""
        return await self._read(
            SessionClient.runnability, task_key, session_id=session_id
        )

    @tool
    async def review_files(self, session_id: str, task_key: str) -> dict:
        """The review files of one task, with absolute paths. For a reviewer:
        its folder, the number of its next round, and the fingerprint of each
        producer, to write into its file in quotes. For a producer: its file
        with each reviewer, the round, the state: passed, review, fix,
        declined or limit, and the declared changes of that reviewer (edges).
        Make the reviewer folder when it is missing, write a round into a
        temporary folder in it, then rename that to review-<next_round>. A
        reviewer that changed the work adds after, the fingerprint after its
        change, and changes, a list of the types of the change where it has
        types."""
        return await self._read(
            SessionClient.review_files, task_key, session_id=session_id
        )

    @tool
    async def review_states(
        self,
        session_id: str,
        states: list[str] | None = None,
        producer: str | None = None,
        reviewer: str | None = None,
    ) -> list:
        """Each producer of the workflow with each of its reviewers, in
        pipeline order, as the review files stand now. Call it to find the
        reviews that wait for a decision: a person decides on a pair with
        state declined, and on a pair with state limit. Each pair has
        producer and reviewer (task keys), state: passed, review, fix,
        declined or limit, actioned, used, limit, path, failures and error.
        failures holds the open failures of the file at path, as the reviewer
        wrote them, with the reply of the producer where it wrote one.
        actioned true means that the producer set actioned on these failures:
        a declined pair at the limit has state limit and actioned true. used
        is the number of counted rounds against limit, the max_reviews of the
        reviewer. A pair with state limit and no failures has work that
        changed after the last round: raise max_reviews of the reviewer, or
        remove its folder. error has text where a pair could not be read:
        state, used or limit is then null. states keeps the pairs in the named
        states and each pair with an error, for example ["declined",
        "limit"]. producer and reviewer each take a task key and keep the
        pairs of that task. The tool writes no status and no file. The status of a task
        follows the state at its next check."""
        return await self._read(
            SessionClient.review_states,
            states,
            producer,
            reviewer,
            session_id=session_id,
        )

    @tool
    async def history(
        self, session_id: str, limit: int | None = None, before: str | None = None
    ) -> list:
        """The latest batches of the session with their per-task outcomes,
        oldest first: HISTORY_PAGE_SIZE (20) by default, or limit. To page
        back, pass the uuid of the oldest row as before. For the outcome of the
        batch you submitted, call batch with the batch_uuid of its ack instead."""
        return await self._read(
            SessionClient.history, limit, before, session_id=session_id
        )

    @tool(description=batch_description)
    async def batch(
        self, session_id: str, batch_uuid: str | None = None, wait: float = 0
    ) -> dict:
        read = partial(self._read, SessionClient.batch, session_id=session_id)
        first, limit = await read(batch_uuid), self._wait_limit(wait)
        if is_final(first) or limit <= 0:
            return first
        # The uuid of the first read stays, so a later batch of the session
        # does not change the batch this call waits for.
        batch_uuid = first["uuid"]
        clock = asyncio.get_running_loop().time
        deadline = clock() + limit
        # The call reads the state of the batch, because a batch can complete
        # without its event (see HeadlessRunner). The call sleeps on the event
        # loop, because a sleep on a worker thread fills the pool that every
        # read and submit shares (see ServeApp.read).
        while not self.closing.is_set() and not self._completed(session_id, batch_uuid):
            left = deadline - clock()
            if left <= 0:
                break
            with suppress(TimeoutError):
                async with asyncio.timeout(min(LOOK_INTERVAL, left)):
                    await self.closing.wait()
        return await read(batch_uuid)

    @tool
    async def record_detail(
        self, session_id: str, batch_uuid: str, task_key: str
    ) -> dict:
        """The execution record of one task in one batch: the task capture
        after the run, its phases, and its snapshots."""
        return await self._read(
            SessionClient.record_detail, batch_uuid, task_key, session_id=session_id
        )

    @tool
    async def log_tail(
        self, session_id: str, batch_uuid: str, task_key: str, limit: int | None = None
    ) -> list:
        """The stored log lines of one task in one batch."""
        return await self._read(
            SessionClient.log_tail, batch_uuid, task_key, limit, session_id=session_id
        )

    @tool
    async def caches(self, session_id: str) -> list:
        """The caches of the session: entry states and value previews. The
        names feed load_cache_entries, clear_cache_entries and cache_value."""
        return await self._read(SessionClient.caches, session_id=session_id)

    @tool
    async def cache_value(
        self, session_id: str, cache_name: str, entry_name: str
    ) -> dict:
        """The rendered value of one cache entry."""
        return await self._read(
            SessionClient.cache_value, cache_name, entry_name, session_id=session_id
        )

    @tool
    async def apply_filter(
        self, session_id: str, query: str, scope: str = "tasks"
    ) -> list:
        """The identity keys the filter query matches. scope is 'tasks' for
        the roster or 'history' for the executed records."""
        return await self._read(
            SessionClient.apply_filter, query, scope=scope, session_id=session_id
        )

    @tool
    async def batch_options(self, session_id: str) -> dict:
        """The batch option baseline of the session. A run_tasks `options`
        dict overrides it per submit."""
        return await self._read(SessionClient.batch_options, session_id=session_id)

    @tool
    async def session_params(self, session_id: str) -> dict:
        """The configuration values the session runs with."""
        return await self._read(SessionClient.session_params, session_id=session_id)
