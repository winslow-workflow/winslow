# Spec: a batch read that waits for the end

Status: proposed, 17 Dec 2026. Reviewed against the code on 22 Dec 2026: the section "Changes after review" at the
end corrects this text and wins where the two differ. Design B, the call looks, is being built by the council's
decision of 22 Dec 2026 (`council/wait-for-batch/result.md` of the history book). By the owner's ruling the look,
`batch_completed`, is a read on both forms of the session client.

## Problem

`check_tasks` and `run_tasks` answer with an ack, and the batch runs on. An agent has one way to learn the result: it
calls `batch` again and again until the batch is finished. Each call is a turn of the agent, and each turn sends its
whole context to the model again.

Measured in the open history book, over 661 agent sessions that cost 656 USD at list price:

| Turns | Number | Cost |
|---|---|---|
| The first `batch` after a check or a run | 1,539 | 31 USD |
| Asking again, or a `sleep` between two questions | 2,541 | 50 USD |

Of 794 batches whose end an agent saw, half were seen to end within 26 seconds, a quarter after 282 seconds or more,
and a tenth after 437 or more. These times run until the agent looked, so the batches themselves are shorter.

A heartbeat does not solve this. An agent cannot listen between turns: it runs only on a message or on the result of
a tool call. So the result of the call must come when the batch is finished.

## Goal

- An agent learns the result of a check in two calls, the submit and one read, and spends no tokens while the batch
  runs. This removes the second row of the table above. The first row stays.
- Commands stay one-way signals: they answer with an ack and nothing else.
- A waiting call takes no thread and next to no CPU.
- A client that does not ask to wait sees no change.

## The parameter

`wait: float = 0`, in seconds, on the MCP tool `batch` only. The call answers when the batch is complete, or when the
time is over.

`check_tasks` and `run_tasks` do not change. They are commands: they say whether the batch was accepted, and never
carry its outcome. The wait belongs to the read.

- `wait=0` answers as today, in the same shape.
- A complete batch answers at once.
- When the time is over, the answer is the outcome as it stands. Its `completed_at` is null, and the agent calls
  `batch` with `wait` again. This is no error.
- The server caps `wait` at the setting `MCP_WAIT_LIMIT`, 240 seconds by default. A higher value is lowered to it, and
  the description of the tool names the limit. A negative value counts as 0.
- `batch` with no `batch_uuid` takes the latest batch when the call arrives, and waits for that one. A later batch
  does not change it.

Why 240 seconds: the shorter prompt cache of Claude lasts 5 minutes. The limit leaves time for the turn around the
wait, so the cache of the agent stays alive.

## MCP only

The websocket gets no such parameter. Its clients, the TUI and the web page, subscribe to the session and receive
each completed batch as it happens. So the wait belongs to `McpEndpoint` in `serve/mcp.py`. The port
(`SessionClient`) gets one read, `batch_completed(batch_uuid) -> bool`, which the local and the websocket client
both serve: one new read kind on the wire, and nothing that exists changes its shape. The other reads, the actions
and the CLI do not change.

## How the call waits

**Not on a worker thread.** `ServeApp.read` and `ServeApp.submit` run each call through `asyncio.to_thread`, on the
shared default pool: at most 32 threads, fewer on a machine with few cores. Calls that slept there would fill the
pool, and no other read or submit would get through. `batch.wait()` must not be used for this, and neither must a
loop that reads the status on a worker thread. A look on the event loop is the design.

The wait is a coroutine on the event loop. It looks, and does not subscribe to the bus:

1. Read the batch once, on a worker thread as today. Answer at once on an error, on a set `completed_at`, or when
   the limit is 0. Pin the uuid of this read.
2. Look every `LOOK_INTERVAL`, 0.5 seconds: `batch_completed(uuid)` of the local session client, called on the
   loop. It is a dict get and one attribute: no worker thread, no record store, no outcome.
3. Between two looks, sleep on `closing`, the event of the shutdown, with the interval as its time limit.
4. When a look says complete, when the limit is over or when `closing` is set, read the outcome once more on a
   worker thread and answer.

- A `KeyError` or a `RequestError` in a look counts as complete: the session or the batch is gone, and the last
  read answers with the reason.
- The test for the end is `completed_at`, not the name of a status, so a batch that ends in another way also answers.
- Nothing crosses from the thread of the batch to the call, so there is no wake-up to lose.

## Cases

| Case | Answer |
|---|---|
| The batch is stopped | when its current task ends and the batch completes, as for any batch |
| The session ends while a call waits | within one look of `completed_at`, whatever the session does |
| The agent disconnects or cancels | the coroutine is cancelled; it holds nothing to release |
| The server shuts down | every waiting call is released before the server waits for its connections |
| Two agents wait for one batch | both answer |
| The credential runs out during the wait | the last read checks it, as each read does |

For the shutdown, `ServeApp.close_streams` also releases the waiting calls. Otherwise one of them could hold the exit
for up to 240 seconds.

## Signs of life

While a call waits, it reports progress every 15 seconds through the `Context` of the MCP SDK. The SDK sends nothing
when the client did not ask for progress. A report costs the agent no tokens. It keeps a client that watches for a
silent server from dropping the call.

## The history book, after the release

In one change with the new version of Winslow, as an older server does not know the parameter:

- `agents/winslow.md`: after the ack of `check_tasks` or `run_tasks`, call `batch` with its `batch_uuid` and
  `wait: 240`. If the batch is not complete, make the same call again. No `sleep`, and no other way to wait.
- `launcher.py` gives the Winslow server `"timeout": 300000` in its MCP config. Claude Code otherwise drops an HTTP
  request after 60 seconds.
- `launcher.py` sets `CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS=0` for its agents. Claude Code otherwise moves a tool call to
  the background after 2 minutes, and the agent goes on without the result.
- `.mcp.json` gets the same `timeout`, for sessions that a person starts.
- The launcher's own loop in `batch()` can stay. It is plain Python and costs no tokens.

## Tests

In `tests/test_serve_mcp.py`, with a task that a test holds and releases:

- No `wait`: `batch` answers in today's shape, with the batch still running.
- `batch` with `wait` answers after the release, with the outcome, and well before the limit.
- `check_tasks` and `run_tasks` take no `wait`, and answer their ack while the batch still runs.
- The limit: a batch that is never released answers with `completed_at` null. A `wait` above `MCP_WAIT_LIMIT` is
  lowered to it.
- A batch that completes between the first read and the first look answers at the first look.
- **Threads:** with more waiting calls than the pool has threads, a new `check_tasks` and a `list_sessions` still
  answer.
- Session end, stop, and shutdown during a wait: each answers or ends promptly.
- A cancelled call leaves no task on the loop.
- Two calls that wait for one batch both answer.

## Not known yet

- **Why some batches take minutes.** A check that waits behind the checks of other agents would do it, but nobody has
  looked. The wait makes a slow batch cheap, not fast.
- **How Claude Code treats a held call in `claude -p`.** The limits above are from its docs. Test a hold of 4 minutes
  against a real server first.
- **A disconnected agent.** That the MCP SDK cancels the coroutine is to be tested, not assumed. If it does not, the
  time limit still ends the wait.

## Done when

- The tests pass, and `docs/serve.md` and the changelog name the parameter and the setting.
- In the next story after the release, the turns that ask again or sleep are counted from the transcripts, against
  the 3.8 a session of today.

## Changes after review (22 Dec 2026)

A review read this spec against the code of 0.12.0 and the MCP SDK 2.0.0. The council then took design B: read
once, look, read once more (see "How the call waits"). These points change.

### Corrections

1. **The credential.** "The last read checks it, as each read does" is false. The expiry of a token is tested once,
   when the HTTP request arrives, and a read tests scopes only. So the wait is at most
   `min(wait, MCP_WAIT_LIMIT, the time the credential has left)`, as the websocket bounds its stream with
   `until_expiry`. A held call never outlives its credential. A credential with no expiry bounds nothing: its
   `remaining()` is `None` and is left out of the `min`.
2. **A session that ends.** It does not answer "at once". `Session.end` with a running batch goes to ENDING, and
   the batch runs to its end. The call answers within one look of `completed_at`, whatever the session does: also
   when an `end()` between `complete()` and the publish closes the bus first, so that no `BatchCompletedEvent`
   is published. The row of "Cases" says so.
3. **Shutdown.** A waiting call cannot hold the exit for 240 seconds: uvicorn stops after `SHUTDOWN_GRACE`, 5
   seconds. It would still cost those 5 seconds and an error in the log. `McpEndpoint` holds one `asyncio.Event`,
   `closing`, and no registry of calls. Each call sleeps on `closing` between two looks. `close_streams` sets it, and it
   stays set, so a call that arrives during the shutdown does not wait. A released call makes its one read and
   answers with `completed_at` null.
4. **Signs of life: the section is cut.** `report_progress` does nothing where the client sent no token, and the
   transport already sends a ping every 15 seconds.

### Additions to "How the call waits"

- **Pin the batch.** With no `batch_uuid`, the first read gives the uuid of the latest batch, and the call waits
  for that uuid.
- **An error answers at once:** no batch yet, an unknown uuid, an unknown session.
- **A raise in `_batch_finished`** skips the publish, though `completed_at` is set. The look reads
  `completed_at`, so the answer comes within 0.5 seconds all the same.

### The setting and the description

- `MCP_WAIT_LIMIT` is in `conf/defaults.py`, beside the `SERVE_*` settings.
- The description of the tool is its docstring today. To name the limit, the description is built with the value
  of the setting.

### The design that was taken

The review offered a simpler way beside the subscribe: the call reads `completed_at` on the event loop every half
second, with `closing` as its sleep. It needs no subscriber and no callback from another thread, and costs up to
half a second. The council took it. `McpEndpoint` holds no batch object: the look goes through the port, as
`batch_completed`. Measured on the build, six runs of 30 seconds with 100 waiting calls: 0.35 to 0.57 seconds of
CPU, 0.36 in the middle, which is 1.2 % of one core.

### Tests

`call_tools` of the tests runs calls one after another, so each wait is a task on one `ClientSession`, with
`gated_workflow` and `start_gated_batch` of `tests/harness.py`.

- **No sleep and no measured time.** A test sets `LOOK_INTERVAL` to 0.01, waits on a count of looks, then opens
  the gate.
- **The limit:** `MCP_WAIT_LIMIT` patched to 0.05 and `wait=999`. One test for the cap and the time-out.
- **The end without its event:** a raise in `_batch_finished`, and an `end()` before the publish. Both answer
  at the next look.
- **Threads:** a default executor of 2 threads, three waiting calls, then `list_sessions` under `wait_for`.
- **Shutdown:** a `ServeApp` built directly, as `tests/test_serve_shutdown.py` does, and `close_streams()`.
- **Cancel:** the tool called as a task, cancelled, and the loop then holds no task of the call.
- **The credential:** a credential with less time left than `wait` ends the wait at its expiry, and a credential
  with no expiry waits up to the limit.
- **`batch_completed`:** false while the batch runs and true after its end, on the local and the websocket client.
- **Stop and end:** `stop_batch`, or `end_session(force=True)`, then the gate.

### Not checked, and not to be built on yet

The review could not check these from this repository: that Claude Code drops an HTTP request of MCP after 60
seconds without `"timeout"`, that it moves a tool call to the background after 2 minutes unless
`CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS=0`, the 5-minute cache behind the 240 seconds, and whether a disconnected
client cancels the call on every transport path. The section "The history book, after the release" waits until a
hold of 4 minutes is tested against a real `claude -p`.
