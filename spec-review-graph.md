# Spec: `winslow show --reviews`, the review cycle as JSON

Status: agreed, 3 Dec 2026, after a design review. Scope cut on the user's word: the declaration only. Live state
(review rounds, edges, statuses) is left for a later spec.

## Problem

To answer "who wakes whom, on which change, and did it find anything" we read code and review folders by hand, and
wrote four throwaway scripts in one day (replay, wasted rounds, rework, the dummy flow). Winslow knows the answers: the
task graph, each producer's reviewers in pipeline order, their content types, the review rounds and the edges. It has
no way to print them.

## Goal

One read of a workflow's review cycle as stable JSON, for two readers: a UI that draws producers, reviewers and the
types between them, and an agent that must reason about the cycle. It runs no task and no check pass, and **Winslow
writes nothing**. Building the graph runs the tasks' own `get_parameters`, `should_be_initialized` and
`is_eligible` and fills the workflow's eager cache entries (`Workflow._initialize_caches`), as any build does; what
those hooks do is the workflow's business. No session, manifest, status or review file is written.

## Command

Following `show` and `run`:

```
winslow show --reviews --workflow build --story genpei-war
```

`--clear-cache` is refused with `--reviews`. The JSON goes to stdout alone; log lines (such as the build's "Skipping
initialization") go to stderr.

## The JSON

```json
{
  "schema_version": 1,
  "workflow": "build",
  "values": {"story": "genpei-war"},
  "producers": [
    {
      "key": "write-texts-df76e19e", "task": "write-texts",
      "groups": ["section-writer"], "agent_name": "section-writer-050",
      "parameters": {"section": "050"},
      "declares": ["fact", "wording"],
      "waits_for": ["plan-section-050"],
      "constraints": {"checkability": ["BriefAgreed"]},
      "reviewers": ["check-texts-0d1a25b5", "review-texts-d168c8a4", "edit-story-1ca49c0a"],
      "wakes": {"fact": ["check-texts-0d1a25b5", "review-texts-d168c8a4", "edit-story-1ca49c0a"],
                "wording": ["review-texts-d168c8a4"],
                "untyped": ["check-texts-0d1a25b5", "review-texts-d168c8a4", "edit-story-1ca49c0a"]}
    }
  ],
  "reviewers": [
    {
      "key": "check-texts-0d1a25b5", "task": "check-texts",
      "groups": ["fact-checker"], "agent_name": "fact-checker-050",
      "parameters": {"section": "050"},
      "content_types": ["fact"],
      "max_reviews": 12,
      "reviewed": ["write-texts-df76e19e"],
      "waits_for": ["write-texts-df76e19e"],
      "constraints": {"checkability": ["BriefAgreed", "BriefSliced"], "success": ["TypesComputed"]}
    }
  ]
}
```

- **Lists keep order:** `reviewers` is in pipeline order (`link_reviews`).
- **`content_types`** has three values, as in Winslow: `null` (woken by every change), `[]` (woken only by an untyped
  change), or a list of types. History's `CheckImages` is `null`.
- **`wakes`** is computed with Winslow's own `review.state.wakes()`, never by its own rule, and has an `untyped` row
  (an untyped change, such as every producer's own fix, wakes every reviewer). It leaves out the author of an edge,
  whom `wakes()` never wakes, since that depends on the edge. A test checks every row against
  `wakes()`.
- **Fingerprints are whole:** a fingerprint is any text, and review files hold it whole; cutting it would break joins.

A schema for all of it goes in `docs/review-graph.md`.

## What it does not do

- No live state: no rounds, edges, counts or statuses. A later spec may add them.
- No cost or time per round: Winslow does not know them.
- No UI: a separate page reads the JSON.

## Tests

- A test workflow of one producer and three reviewers, one with `content_types` `null`, one `[]`, one a list; the
  JSON matches a recorded file; every `wakes` row matches `wakes()`.
- Winslow writes nothing: the review folders and the session store are byte-identical before and after.
- stdout parses as JSON while the build logs.

## Docs

`docs/review-graph.md` with the schema and an example; a link from `docs/review-cycle.md`; `show --reviews` in the CLI
help.

## Done when

The command, the docs and the tests above pass.
