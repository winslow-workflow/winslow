# Tasks

A task is one unit of work. It knows how to do the work, and how to report that the work is already done.

## The contract

Two methods form the contract:

- `run()` makes a change.
- `check()` reports whether the wanted end state is already true.

Winslow calls `check()` before it runs a task. If `check()` returns true, Winslow marks the task completed and
does not run it. The `run()` method is optional, and a task that omits it only reports a state. See
[the introduction](index.md) for the full explanation.

## A task reads the config of its workflow

Winslow builds each task with the workflow config of the run. A task reads a value from
`self.workflow_config`, and reads the environment name from `self.env`.

```python
class WriteReport(Task):
    def run(self):
        rows = self.fetch(limit=self.workflow_config.limit)
        self.write(rows, region=self.workflow_config.region)
```

The values thus change between two runs of the same workflow. A task can read them in any method, which
includes the gates below.

## The order of the methods

Winslow calls the methods of a task in this order:

1. `is_eligible()`: is this task relevant for the current config?
2. `can_check()`: may Winslow check the task now?
3. `check()`: is the work already done? If it is, the task is complete and `run()` does not happen.
4. `can_run()`: may the task run now?
5. `run()`: do the work.
6. `can_check()` and `check()` again: confirm the work.

Steps 1, 2 and 4 are gates, and each one returns true by default. A simple task implements only `check()` and
`run()`.

Winslow runs a task only after the tasks it depends on. See [Dependencies](dependencies.md) for the order
between tasks.

## Control the outcome

Three gates decide what happens to a task. Each gate has a method that you override:

| Gate | The method | The question |
| --- | --- | --- |
| Eligibility | `is_eligible()` | Is this task relevant for the current config? |
| Checkability | `can_check()` | May Winslow check the task now? |
| Runnability | `can_run()` | May the task run now? |

A gate method returns true or false. It returns true by default:

```python
class PublishWheel(Task):
    def is_eligible(self):
        return self.env == "prod"
```

### Signal a decision with a reason

A gate returns true or false. A signal method instead attaches a reason to a stop, and records the message on
the task log:

```python
class Publish(Task):
    def can_run(self):
        self.block_if(self.workflow_config.maintenance, "a maintenance window is open")
        return True
```

Each method has its own signal:

| The method | The signal | The status |
| --- | --- | --- |
| `is_eligible()` | `self.skip(msg)` | `SKIPPED` |
| `can_run()` | `self.block(msg)` | `BLOCKED` |
| `can_check()` | `self.block(msg)` | `BLOCKED` |
| `check()` | `self.fail(msg)` | `FAILED` |
| `check()` | `self.require_action(msg)` | `ACTION REQUIRED` |

!!! warning "A gate must return true when no signal fires"

    A signal method raises. The `block_if` form raises only when its condition is true, so a gate that uses it
    falls through to the `return True`. A gate that returns nothing stops the task. Keep the `return True`
    after a conditional signal.

### The signal forms

The `skip`, `block` and `fail` signals have an `_if` form: `skip_if`, `block_if` and `fail_if`. It signals
only when the condition is true. The plain form signals every time, so call it inside your own logic:

```python
class NightlyReport(Task):
    def is_eligible(self):
        if self.env not in ("staging", "prod"):
            self.skip("this task runs in staging and production only")
        return True
```

### Attach data to a signal

Each signal method and each `_if` form takes an optional `context` beside the message. The context is a dict
of data for a client that reads the outcome:

```python
class FetchReports(Task):
    def check(self):
        missing = self.missing_reports()
        self.fail_if(
            missing,
            f"{len(missing)} reports are not fetched",
            context={"missing": missing},
        )
        return True
```

The outcome of a task that is `BLOCKED`, `FAILED` or `ACTION REQUIRED` carries the message as
`signal_message` and the context as `signal_context`, in each `batch` and `history` answer of a
[served session](serve.md). A client reads `signal_context["missing"]` as a list. The session keeps the
context of every batch.

A context holds JSON values: strings, numbers, booleans, `None`, lists, and dicts with string keys. Winslow
checks and copies the context on every call of the method, so the outcome holds the values of that moment.
A tuple arrives as a list.

!!! warning "A signal belongs to one method"

    A signal that a method does not accept becomes an `ERROR`. The `skip` signal is for `is_eligible`, the
    `block` signal is for `can_run` and `can_check`, and the `fail` signal is for `check`. A `skip` inside
    `can_run`, or a `fail` inside `run`, thus errors the task.

## Share a value between check and run

A `transient_property` computes a value once, and caches it for one execution of the task. The first `check`
and the `run` after it share the cache. The final `check` starts with an empty cache:

```python
from winslow import Task, transient_property


class SyncCatalog(Task):
    @transient_property
    def remote_rows(self):
        return fetch_remote_rows()  # An expensive call.

    def run(self):
        write_rows(self.remote_rows)

    def check(self):
        return count_local_rows() == len(self.remote_rows)
```

The first `check` computes `remote_rows`, and `run` reads the same value. A second computation could disagree
with the check. The final `check` computes the value again, so the confirmation reads the state that the run
produced.

For a value that outlives one execution pass - shared reference data, an expensive lookup that many tasks
read - declare a [cache](caching.md) instead.

## Protect a secret value

`@protected` hides the value of a member. The task reads the real value, and the UI, the served reads and the
stored history show `*****`:

```python
from winslow import Task, protected


class PublishCatalog(Task):
    @protected
    @property
    def api_headers(self):
        return {"Authorization": f"Token {read_token()}"}

    def run(self):
        publish(headers=self.api_headers)
```

The decorator applies to a `property`, a `cached_property`, a `transient_property` and a
[cache entry](caching.md#declare-a-cache). A subclass that overrides the member keeps the protection. The log
of a task shows what the task writes to it, so keep a protected value out of the log messages. A cache with
file storage writes the real value to its file, so keep a protected entry in memory.

## Name the agent of a task

`agent_name` names the agent that does the work of a task. A `{parameter}` placeholder takes the value of that
parameter, so each instance of a [task with parameters](parameterization.md) gets its own agent:

```python
class WriteChapter(Task):
    chapter = Parameter(values=("1", "2", "3"))
    agent_name = "chapter-writer-{chapter}"     # chapter-writer-1, chapter-writer-2, chapter-writer-3
```

A name without placeholders is one agent for every instance. The parts of a compound parameter are placeholders
too, for example `"translator-{source}-{target}"`. `get_agent_name()` returns the name of an instance; override it for
a name that a template cannot express. The `roster` and `task_detail` reads serve the name as `agent_name`, and the
[`!a` filter](filters.md#select-by-agent) selects tasks by it.

## A complete example

The `release` workflow shows every gate in one flow. It builds an artifact, tests it, verifies the report, and
publishes it. Each gate reacts to the environment or to a config flag.

```python title="examples/release/workflow.py"
--8<-- "examples/release/workflow.py"
```

[Download this example](https://github.com/winslow-workflow/winslow/blob/main/examples/release/workflow.py)

Run it headless with `winslow run --mode headless --workflow release`. Each variation shows one gate:

| The variation | The result |
| --- | --- |
| The default, in the `local` environment | Build, test and verify complete. Publish is skipped, because the environment is not production. |
| `ENV = "prod"` in the settings module | Every task completes. |
| `ENV = "prod"` and `--maintenance` | Publish is blocked, because a maintenance window is open. |
| `ENV = "prod"` and `--offline` | Verify is blocked, and publish waits on it. |

Each task writes a marker into the `state` directory. Delete the directory to run the flow again.
