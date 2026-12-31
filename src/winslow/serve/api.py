"""The REST endpoint: the performance history of the state store as JSON,
under /api/performance. Each request sends its credential as a bearer header,
and the mode of the server checks it (see Authenticator)."""

import asyncio
import ipaddress
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from urllib.parse import urlsplit

from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from winslow.access.permissions import ANY, Permission
from winslow.exceptions import CredentialRefused
from winslow.performance import BatchFilter, BatchOrder, BatchPage
from winslow.protocol.codec import CODEC

MAX_LIMIT = 500
MAX_OFFSET = 1_000_000_000
MAX_WORKERS = 4
# A JSON value deeper than this can exceed the recursion limit of a store.
MAX_DEPTH = 20


class Refusal(Exception):
    """A request the endpoint refuses, with the HTTP status of the answer."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def _refuse_constant(name):
    """Python reads NaN and Infinity, which JSON does not have."""
    raise ValueError(f"{name} is not JSON")


def _is_address(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _depth(value):
    if not isinstance(value, (dict, list)):
        return 0
    children = value.values() if isinstance(value, dict) else value
    return 1 + max(map(_depth, children), default=0)


class Query:
    """The query string of one request. Each read converts one parameter, and
    a bad value raises a Refusal that names it."""

    def __init__(self, params, allowed):
        self.params = params
        if unknown := sorted(set(params) - set(allowed)):
            raise Refusal(
                400, f"{unknown} name no parameter - this path takes {list(allowed)}."
            )

    def required(self, name):
        if value := self.params.get(name):
            return value
        raise Refusal(400, f"{name} is required - add {name}=<value> to the query.")

    def _convert(self, name, convert, shape):
        value = self.params.get(name)
        if not value:
            return None
        try:
            return convert(value)
        except (ValueError, OverflowError, RecursionError):
            raise Refusal(400, f"{name}={value!r} is not {shape}.") from None

    @classmethod
    def _to_moment(cls, value):
        moment = datetime.fromisoformat(value)
        if moment.utcoffset() is None:
            raise ValueError("no offset")
        return moment.astimezone(UTC)

    @classmethod
    def _to_object(cls, value):
        parsed = json.loads(value, parse_constant=_refuse_constant)
        if not isinstance(parsed, dict):
            raise ValueError("not an object")
        if _depth(parsed) > MAX_DEPTH:
            raise ValueError("too deep")
        # A lone surrogate is legal in JSON text, and it has no UTF-8 form.
        # A number such as 1e400 reads as infinity.
        json.dumps(parsed, ensure_ascii=False, allow_nan=False).encode()
        return parsed

    def moment(self, name):
        shape = (
            "an ISO 8601 time with an offset, for example 2026-01-31T09:00:00Z. "
            "Write a + in the query as %2B"
        )
        return self._convert(name, self._to_moment, shape)

    def json_object(self, name):
        return self._convert(
            name, self._to_object, f"a JSON object of at most {MAX_DEPTH} levels"
        )

    def number(self, name, default, low, high):
        value = self._convert(name, int, "a whole number")
        if value is None:
            return default
        if not low <= value <= high:
            raise Refusal(400, f"{name}={value} is out of range - use {low} to {high}.")
        return value

    def choice(self, name, default, choices):
        value = self.params.get(name) or default
        if value not in choices:
            raise Refusal(400, f"{name}={value!r} is not one of {list(choices)}.")
        return value


FILTER_PARAMS = ("workflow", "parameters", "since", "until")


def batch_filter(query):
    return BatchFilter(
        workflow=query.required("workflow"),
        parameters=query.json_object("parameters"),
        since=query.moment("since"),
        until=query.moment("until"),
    )


class PerformanceApi:
    """The routes of /api/performance. Every read needs view_task on the scope
    of the workflow."""

    def __init__(self, serve_app):
        self.store = serve_app.state_store
        self.authenticator = serve_app.authenticator
        self.scope_of = serve_app.local.actions.scope_of
        self.allowed_hosts = serve_app.allowed_hosts()
        # The websocket compares an origin as text, so "*" matches no page there.
        self.allowed_origins = [
            origin for origin in serve_app.allowed_origins or () if origin != "*"
        ]
        # The default pool of the loop also serves the websocket and the
        # actions. A slow query must not hold its threads.
        self.workers = ThreadPoolExecutor(MAX_WORKERS, "winslow-api")

    def mount(self):
        routes = [
            Route("/workflows", self.workflows),
            Route("/tasks", self.tasks),
            Route("/batches", self.batches),
            Route("/steps", self.steps),
        ]
        # A page of a listed origin that embeds the web UI reads from here.
        cors = Middleware(
            CORSMiddleware,
            allow_origins=self.allowed_origins,
            allow_headers=["Authorization"],
        )
        return Mount("/api/performance", routes=routes, middleware=[cors])

    async def workflows(self, request):
        return await self._answer(request, self._workflows)

    async def tasks(self, request):
        return await self._answer(request, self._tasks)

    async def batches(self, request):
        return await self._answer(request, self._batches)

    async def steps(self, request):
        return await self._answer(request, self._steps)

    async def _answer(self, request, read):
        """The result of the read as JSON. The credential check and the read
        both block, so they run on a worker thread."""
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(self.workers, self._read, request, read)
        except Refusal as refusal:
            headers = {"WWW-Authenticate": "Bearer"} if refusal.status == 401 else None
            return JSONResponse(
                {"error": refusal.reason}, refusal.status, headers=headers
            )
        return JSONResponse(CODEC.dump(result))

    def _check_host(self, request):
        """Refuse a web page that points its own host name at this server. A
        server that checks a bearer needs no such test: the page has none. An
        IP address passes, because a page cannot point an address elsewhere."""
        if self.authenticator.mode.checks_bearer:
            return
        host = request.headers.get("host", "")
        try:
            name = urlsplit(f"//{host}").hostname
        except ValueError:
            name = None
        if name not in self.allowed_hosts and not _is_address(name):
            raise Refusal(
                400,
                f"host {host!r} is not a name of this server - use one of "
                f"{sorted(self.allowed_hosts)}, or set SERVE_PUBLIC_URL.",
            )

    def _read(self, request, read):
        self._check_host(request)
        try:
            context = self.authenticator.mode.get_context(self._token(request))
        except CredentialRefused as exc:
            raise Refusal(401, str(exc)) from exc
        try:
            return read(request.query_params, context)
        except NotImplementedError as exc:
            raise Refusal(501, str(exc)) from exc
        except TimeoutError as exc:
            raise Refusal(503, str(exc)) from exc

    @classmethod
    def _token(cls, request):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        return token.strip() if scheme.lower() == "bearer" else None

    def _can_view(self, context, workflow):
        """A workflow that the engine does not collect any more has no scope,
        so its history needs view_task on every scope."""
        scope = self.scope_of(workflow) or ANY
        return context.allows(scope, Permission.VIEW_TASK)

    def _check(self, context, workflow):
        """The refusal names the workflow of the request only, so a caller
        learns neither a scope nor whether the workflow exists."""
        if not self._can_view(context, workflow):
            raise Refusal(
                403, f"{context.user} lacks view_task on the workflow {workflow!r}."
            )

    def _workflows(self, params, context):
        Query(params, ())
        rows = self.store.load_performance_workflows()
        return {
            "workflows": [row for row in rows if self._can_view(context, row.workflow)]
        }

    def _tasks(self, params, context):
        batches = batch_filter(Query(params, FILTER_PARAMS))
        self._check(context, batches.workflow)
        return {"tasks": self.store.load_performance_tasks(batches)}

    def _batches(self, params, context):
        page_params = ("order", "direction", "limit", "offset")
        query = Query(params, (*FILTER_PARAMS, "task", *page_params))
        batches, task = batch_filter(query), query.required("task")
        page = BatchPage(
            order=BatchOrder(
                query.choice("order", BatchOrder.CREATED_AT.value, tuple(BatchOrder))
            ),
            descending=query.choice("direction", "desc", ("asc", "desc")) == "desc",
            limit=query.number("limit", BatchPage.limit, 1, MAX_LIMIT),
            offset=query.number("offset", BatchPage.offset, 0, MAX_OFFSET),
        )
        self._check(context, batches.workflow)
        return self.store.load_performance_batches(batches, task, page)

    def _steps(self, params, context):
        query = Query(params, ("workflow", "batch", "task"))
        names = [query.required(name) for name in ("workflow", "batch", "task")]
        workflow, batch_uuid, task = names
        self._check(context, workflow)
        steps = self.store.load_performance_steps(workflow, batch_uuid, task)
        if steps is None:
            raise Refusal(
                404,
                f"{workflow} has no batch {batch_uuid} with an execution of {task}.",
            )
        return steps
