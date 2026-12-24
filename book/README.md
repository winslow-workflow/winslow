# Winslow stories

A [kitap](https://github.com/openbooknetwork/kitap) book that shows how winslow works. The engine of this book,
`plugins/engines/flow`, draws each picture from data that a trace script records from the real winslow code.

## Build

```bash
npm install
npm run build    # record the traces again, then build the site to dist/
npm run dev      # watch, rebuild and serve on http://localhost:8080
npm run check    # check the pages of each story
```

`npm run trace` only records the traces. It calls the scripts in `trace/` from the root of the repository, so each
trace uses the winslow of this checkout.

## Stories

| Story | Scene | Trace | Data |
|---|---|---|---|
| How a task runs | `lifecycle` | `trace/lifecycle.py` | `content/task-lifecycle/flow.json` |
| How dependencies resolve | `graph` | `trace/dependencies.py` | `content/dependencies/graph.json` |

A story picks its scene in `story.yaml` with `flow: { scene: graph }`. The default scene is `lifecycle`.

## Layout

```
site.yaml                         the site, its theme and its engine
content/<story>/                  a story: story.yaml, its traced data and a folder per page
plugins/engines/flow.mjs          the engine: picks the scene of the story
plugins/engines/flow/             lifecycle.mjs and graph.mjs read the data of a scene, sheet.mjs is the sheet of both,
                                  client.js draws both scenes
trace/workflows/                  the workflows that the traces run: lifecycle, release, cycle and stale_name
trace/lifecycle.py                runs both tasks in each combination of the run options and the start state
trace/dependencies.py             resolves the dependency graphs with the registry tables and the output of winslow
                                  show, and records headless runs of delivery
```

## The flow key of a page

In the lifecycle scene, a page picks its run:

```yaml
flow: { task: CheckReport, flags: [force_run, dry_run], world: done }
```

`task` is `WriteReport` (the default, with a check and a run) or `CheckReport` (with only a check). `flags` takes
`force_run`, `force_success` and `dry_run`. `world` is `empty`, with no report before the run, or `done`, with the
report already there. A page plays its run once, with a Replay button. The page with `explore: true` also shows
switches for the task, the run options and the start state.
A page with `still: true` shows the whole map with no run. A page with a sheet shows groups of terms in place of the
map. A group has a title, optional notes and its terms. A note is one line, with an optional label:

```yaml
flow:
  sheet:
    - title: "Run options"
      items:
        - { term: "--dry-run", text: "Calls dry_run() in place of run()." }
```

The map colours each status as the winslow UIs do (`src/winslow/ui/icons.py`). The trace records that icon map into
`flow.json`.

In the graph scene, a page picks a view:

```yaml
flow: { view: lookup, case: delivery, task: validate }
flow: { view: graph, case: delivery, focus: [deploy] }
flow: { view: order, case: release }
flow: { view: run, run: fails }
```

- `lookup` shows the code of `task`, the three lookup tables of the task registry and the tasks that each entry of
  its declaration matches.
- `graph` draws the resolved graph of `case`, with the tasks in `focus` lit. A case that winslow rejects stands on a
  circle.
- `order` adds a column head for each step of a run and the position of each task in the pipeline.
- `run` plays a recorded headless run on the graph: each status write of the runner lands on its card, and the log
  lines of the runner print in the terminal. With `explore: true` the page has switches for the variations of the
  run.

`case` is `delivery`, `delivery-legacy`, `release`, `cycle` or `stale-name`. `run` is `plain`, or the variations
joined with `+` in this order: `legacy` (passes `--legacy`), `fails` (the run of ingest-payments raises an error)
and `filter` (passes `--filter transform`). A page with a sheet works as in the lifecycle scene.
