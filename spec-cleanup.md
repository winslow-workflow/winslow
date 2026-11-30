# Spec: readability cleanup

Status: proposal for the branch `signal-message-on-task-outcome`. Not started.

## Goal

Bring the whole source to the readability of `src/winslow/review/`: small named methods with one job each, plain
data, no magic, no copy-paste, no dead code. The bar is Django REST framework. The source of the findings is a
read-only review of all of `src/winslow/` in five parts. Every part came back "mostly readable"; the problems sit in a
handful of files.

## Rules for every item

- No behaviour change. The suite passes before and after each item, unchanged except for tests that call removed dead
  code or aliases.
- One item, one commit, so each change is reviewable and revertible on its own.
- The result follows `AGENTS.md`: declarative style, Simplified Technical English comments, error messages that say
  what to do.
- Line numbers below are as of commit `ac8de8e` and move as items land; the names stay valid.

## Phase 1: items from this branch

1. `constraints.py:123` (`reject_if`): a conditional expression used as a statement, and both branches do the same
   thing. Write `self.reject(msg, context=context)`.
2. `runner/base.py:540` (`process_task`): a walrus in an `elif` with an `and not` tail. Read `status = self.store[task]`
   on its own line.
3. `runner/headless.py:40` (`_open_batch`): a lambda bound to `eligible` and applied twice. Write a small method.

## Phase 2: dead and redundant code

1. `ui/builtin_plugins/workflow/task_list.py:55-65`: `TaskButton.__init__` takes and stores an `action` that nothing
   reads, and drops `*args, **kwargs`. Remove the parameter.
2. `ui/icons.py:31-45`: `EXECUTION_ICONS` and `get_execution_icon` have no caller. Remove them.
3. `ui/widgets/filterable_option_list.py:8,36`: no caller passes `auto_select_on_filter`. Remove it.
4. `_base.py:63`: `abspath` has no caller. Remove it.
5. `workflow/workflow.py:162`: `generate_store` takes `workflow_config` and does not use it. `workflow.py:53-56` maps
   both modes to `TaskStore`. Remove the argument and the map entry that repeats the default.
6. `orchestrator.py:286`: a comment with no code under it. Remove it.
7. `runner/execution.py:218`: `ExecutionBatch.started_at` is marked "not read yet". Remove it, or read it.
8. `runner/interactive.py:239-243`: `bulk_check` and `bulk_run` only alias `check` and `run`, and only tests call them.
   Call `check` and `run`.
9. Wrappers that only forward:
   - `bus.py:70` `get_event_classes`
   - `decorators.py:64` the `transient_property` alias of `TransientProperty`
   - `client/websocket.py` `_events`, `_refusal`, `request`
   - `serve/bridge.py` `unsubscribe_task_log`
   - `serve/app.py` `resolve_for`
   - `serve/auth.py` `Authenticator.describe`
   - `ui/plugin.py:162-164` `register` around `_register`

   Inline each one, unless it is public API: then keep it and say so in its docstring.
10. `access/backends.py`: `TokenBackend.login` and `TicketBackend.login` are identical. Make it the base default.
11. `graph.py:58-60`: a `for` loop that raises on its first pass. Use `next(...)`.

## Phase 3: long functions and copied blocks

1. `runner/base.py:507-589` `process_task`: one function does force_success, the pre-check, the dependencies, the
   runnability, the run and the post-check. Split out `_needs_run(task, ctx)` and `_require_dependencies(task)`.
2. `runner/base.py:186-227`: three `except` blocks repeat log, set ERROR, log, emit, re-raise. Write one
   `_mark_errored(task, exc, message, batch_uuid, phase)`.
3. `runner/base.py:463-505` `_resolve_dependencies`: the same sort into wait and check lists, twice, with mutable
   lists. Write one `_split(deps)` that returns `(waiting, checkable)`.
4. `runner/interactive.py`: `store = self._execution_record_store_map[batch_uuid]; if task.identity_key in store:`
   repeats at 61, 66, 135, 141 and 174. Write `_record(task, batch_uuid)` that returns the record or None.
5. `runner/interactive.py:268-274`: a copy of `HeadlessRunner._run_body` with one stop check. Let the headless loop
   call `self._stop_requested(uuid)`, which the base already answers with False.
6. `runner/headless.py:98-104` and the `submit_*_single` bodies: the single-task bodies duplicate the bulk bodies, and
   `_submit` swaps them by a dict. Use the bulk bodies for one task too, if the behaviour is equal; else document why
   not.
7. `cache/base.py:336-397` `_entry_value`: 60 lines for the reentrancy check, the lock, the state, the load, the error
   report, the write and the emit. Split out `_load(entry)` and `_store(name, value, state)`.
8. `cache/base.py:584-590` and `623-630`: the same signature arity check, twice. Write `_takes_one_argument(func)`.
9. `orchestrator.py:553-580` and `602-630`: `_handle_initialize` and `_handle_headless_run` repeat the workflow name
   check, the registry check, `_parse_workflow_args` and the `should_be_initialized` raise. Write one
   `_selected_workflow_class()`.
10. `session.py:343-443` `create_session`: 100 lines and 10 parameters. Split out `_session_logger(session_id)` and
    `_build_and_register(...)`, and pass the restore inputs as one object.
11. `session.py:292-340` `validate_values`: two copied loops for values and overrides. Write one
    `_checked(payload, known, label)`.
12. `workflow/workflow.py:421-476` `init_state` and `520-546` `archive_state`: a manual rollback through locals set to
    None, and a teardown that unsubscribes one of the four handlers that `attach` wired. Write `_start_persistence`
    and `_stop_persistence`, with `listener.detach(self)`, and share the stop.
13. `task/info.py:276-332`: two lambdas bound to names, and four section tuples built the same way. Write
    `_sourced_section(title, members)` and one list literal.
14. `filter/parser.py:33-66`: a nested `match` that repeats the AND/OR/NOT returns, and a walrus in a comprehension at
    64. Use two dicts, group to token and keyword to token. `filter/ast.py`: `AndNode.flatten` and `OrNode.flatten`
    are identical; share them. `filter/registry.py:28-41`: the short and long blocks are copies.
15. UI copies:
    - `ui/builtin_plugins/workflow/caches.py:395-417` `handle_load_all` and `handle_clear_all`: write one
      `_submit_visible(action, verb)`.
    - `caches.py:268-299` `_apply`: split into `_show_error` and `_show_entries`.
    - `ui/screens/dashboard.py:282-304` the three `add_*_session` methods: write one `_mount_row(list_id, row)`.
    - The `Line(Message)` class, the thread hop and `_write_line`, copied in `AppLogView`, `SessionLogView` and
      `TaskLogView`: move them into `LogView`.
    - The search wiring (`Input.Changed`/`Submitted`, `_row_visible`, `_apply_visibility`) copied three times: share
      it.
16. `ui/screens/workflow.py:366-385,457-488`: `handle_run_all` goes through `_fire`, `_handle_bulk_run`,
    `_handle_bulk_action`, `_submit_batch` and `submit_action`, as async functions that never await, on a hand-rolled
    task set. Call `_handle_bulk_action` from a sync handler, drop `_fire`, and build the action map once.
    `workflow.py:62-75` `refuse_if_ending` is a decorator with one user: write the two-line guard in place.
17. `ui/builtin_plugins/workflow/task_info.py:56-109` `ATTRIBUTE_CONTEXT`: str getters mixed with lambdas, a dispatch
    on None, str and callable with an impossible fallback, and an index loop for the rules. Write `_rows(info)` as
    `cache_overview.py` does.
18. `ui/builtin_plugins/workflow/task_detail.py:224-271`: a 50-line `compose` with a nested comprehension. Move it into
    `_transient_rows()` beside `_cache_reads()`.
19. `ui/widgets/workflow_form_widget.py:37-126`: a class with one-line private helpers and no state but a logger. Write
    module functions and a dict from field type to widget factory.

## Phase 4: magic that plain code replaces

1. `client/base.py:45-235`, the port machinery: `Call.__get__` returns a `partial`, `_PortMeta` wraps overrides by
   `setattr`, and `make_dataclass` builds classes with lambda properties. Keep the declarations as data, apply the
   guard with an explicit decorator on each override, and drop the descriptor `__get__`.
2. `serve/mcp.py:164-374`: about 25 hand-written tools repeat the fields and docs of the port declarations, and the two
   have drifted. Keep one source: generate the tools from the declarations, or keep the tools and drop `doc=` from the
   declarations.
3. `serve/app.py:723` and `serve/mcp.py` `@tool`/`_register_tools`: handlers registered by marker attributes and
   `_tagged`. Write a literal dict, for example `{SubscribeFrame: handle_subscribe}`.
4. `protocol/lanes.py:135-175` `_make_frame`: builds a dataclass, throws it away, and relies on registration as a side
   effect of `Frame.__init_subclass__`; `_fields` dumps to JSON text to compare. Store the frame class on the lane, and
   compare tuples.
5. `session.py:531-598` `submit`: dispatch by `getattr(self, f"{spec.name}_target")`, and an if/elif chain that sets a
   reason to raise at the bottom. Write an explicit `{name: (resolver, handler)}` map and guard clauses.
6. `registry.py:42-76`: triples of `(target, lambda, is_strict)` and two setters, to fill two dicts. Write an explicit
   `register()` that `TaskRegistry` extends.
7. `orchestrator.py:908-935` `start`: an if-chain where RUN returns a value and SHOW and SERVE return None. Write a
   `{Command: handler}` table where every handler returns.
8. `descriptors.py`:
   - `29,44-57`: the `_raw_values` InitVar that no caller passes. Drop it.
   - `39-42,70-91`: `from_tuple` and `from_dict` mutate four `_compound*` attributes after construction. Write one
     field, `compound: CompoundSpec | None`, set in the constructor.
   - `108-128`: a copy of `Parameter.__get__` and `__set__`. Share one descriptor.
9. `_parameterization.py`:
   - `113-122`: the metaclass deletes and rebinds entries of `dct` while it loops over the parameters. Build a new
     `dct`.
   - `476-556` `_generate_context_from_params`: four jobs and two copies of the keys/values/zip pattern. Split it.
   - `311-320`: a check for a case that the enum field rules out. Validate once in `Parameter.__post_init__`.
10. `util.py:208-231`: the import hook closure nests five levels and builds the scoped name three times. Write
    `_scoped_root(pkg, head)` and a flat dispatch.
11. `access/cli.py:28-130`: argparse tables as nested tuples, with handlers named by string and resolved by `getattr`.
    Write plain `add_parser` calls.

## Phase 5: patterns across the code

1. Walrus in comprehensions and conditions: `cache/container.py:24,53,87`, `cache/storage.py:249`,
   `cache/base.py:407,443`, `filter/parser.py:64,138`, `runner/headless.py:91,134,138`. Write the value on its own line
   or a named helper.
2. Code that touches another class's internals:
   - `serve/app.py:490-492,614-616` on `FrameQueue.deque` and `dropped`: add `reset()` and `pop_all()`.
   - `access/credentials.py:105-113` and `access/file.py:126-130` on `FileSnapshot._stamp` and `_value`, and the
     private `_write_text`: add `FileSnapshot.publish()`.
3. `actions.py:156-168,240-252`: helpers return `(value, reason)` and every caller unpacks them. Raise a private
   `_Refusal(reason)` and catch it once in `submit`. `actions.py:104-114`: `_workflow`, `_runner` and
   `permission_scope` wrap the session, and `submit` and `stop_batch` spell the scope two ways: pick one.
4. `client/websocket.py:216`: `_send` catches `AttributeError` to mean "no socket yet". Check `link.websocket is None`.
   `websocket.py:484-521`: the subscribe bookkeeping is copied for topics and task keys, and `_state` is written
   inside the lock in one place and outside it in three.
5. Repeated small helpers:
   - `x.timestamp() if x else None`, about six times in `model.py`: write `_epoch(dt)`.
   - The `user`, `credential`, `credential_id` triplet copied in `BatchInfo`, `BatchOutcome`, `BatchRecord` and
     `_batch_record`.
   - `LogContext(...)` for a session, built twice in `session.py`: write `LogContext.for_session(...)`.
   - The status count of `Workflow.headless_run` copies `Session.task_status_summary`.
   - The UI status sets `("ENDED", "ERROR")` and `("ENDING", "ENDED")`, six times in four files: name them once.
   - The `next(a for a in x.ancestors if isinstance(a, T))` scan, seven times: use `query_ancestor(T)`.
   - Inline plurals, five times: write `plural(n, word)`.
   - `get_name` as `derive_name(cls)` in three classes, and copied add and remove listener pairs.
   - The rich formatter and its UTC converter, built three times in `logger.py`: write `_formatter(fmt)`.
6. Comments that break the `AGENTS.md` rules, mostly in `cache/`: "rides BatchInfo" (`runner/execution.py:29`),
   "emits into the void" (`cache/base.py:199`), "Vanilla cached_property" (`cache/base.py:193`), "exactly like today"
   (`cache/container.py:66`), "The package face" (`cache/__init__.py:1`), and clauses joined by semicolons.
7. Naming that drifts: `kls`, `klass` and `task_kls` beside `cls`; `field` and `param` for one Parameter;
   `typing.Optional` and `Union` beside `str | None`. Pick one of each.
8. `@classmethod` on methods that never use `cls` (`_resolve_static`, `_send`, `_encode`, `_fingerprint`): make them
   plain functions or static methods.
9. Docstrings that narrate the code step by step (`_config.py:64-86`, `util.py:162-200`, `logger.py:157-167`,
   `task/info.py` `_classify_members` and `_attribute_sections`, `create_session`): cut them to the contract and the
   reason.

## Out of scope

- Moving `conf` and `task.context` to break the lazy imports in `logger.py:143`, `decorators.py:44` and
  `exceptions.py:55`. It is a layering change, worth its own spec.
- The private task attributes that the graph and the workflow set in place (`_priority`, `_index`, `_dependent_tasks`,
  `_run_nonce`). Turning them into data transformations touches the graph build; a separate spec.

## Keep as the model

`review/`, `access/permissions.py` and `policy.py`, `store.py` `ReactiveDict`, `events.py`, `task/status.py`,
`state.py` `FileStateStore`, `conf/`, the frozen `model.py` dataclasses with `from_*` constructors, `ui/reads.py`,
`ui/builtin_plugins/workflow/cache_overview.py`, `client/websocket.py` `Link`, `serve/auth.py` modes. The error
messages throughout already say what to do next.

## Done means

- Each phase lands as one commit per item, with the suite passing after each.
- A read-only review of the touched files after each phase finds none of the listed problems left.
- No line over 120 characters.
