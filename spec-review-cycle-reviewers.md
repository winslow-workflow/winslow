# Spec: reviews as a relation, many reviewers per task

Status: proposal for the branch `signal-message-on-task-outcome`. It replaces the declarations of
`spec-review-cycle.md` and `spec-review-cycle-producers.md` (roles and review folders) and keeps their file format
and engine rules. Not built.

## Goal

A task can be reviewed by several reviewers, and a reviewer can review several tasks: for example `CheckFacts` and
`CheckStyle` both review every `WriteChapter`. A review is a relation between a reviewer and a reviewed task. The
relation lives in the declared dependencies, and every folder and file name comes from task identities. Nobody
declares a folder.

What stays from the earlier specs: each task answers from the files in its own gate and check, the graph stays
acyclic, a round is a folder written whole with one file per reviewed task, a reviewed task writes only its own
files, a batch that names a reviewer takes the tasks it reviews, a run batch checks a review task each time, and a
review task has no check TTL.

## Declaration

Two mixins, `Producer` and `Reviewer`, replace `ReviewCycle` and `ReviewRole`:

```python
class WriteChapter(Producer, Task):
    chapter = Parameter(values=("1", "2", "3"))


class CheckFacts(Reviewer, Task):
    dependencies = [WriteChapter, FetchSources]     # reviews WriteChapter, only depends on FetchSources


class CheckStyle(Reviewer, Task):
    dependencies = WriteChapter
```

- The tasks a reviewer reviews are its eligible dependencies that come from its explicit `dependencies`
  declaration (classes, names and groups, resolved, then narrowed by `depends_on`), that are `Producer` tasks, and for
  which `reviews(task)` returns true. `reviews(task)` is a reviewer method, default true. Override it to depend on a
  `Producer` task without reviewing it, for example to read an outline that another reviewer checks.
- A `Producer` is never a premier task (see "Startup checks"), so the implicit premier dependencies of a reviewer
  are never reviewed. A dependency that is not a `Producer` is a plain dependency.
- The reviewers of a reviewed task are the eligible `Reviewer` tasks that review it. The graph builds both maps after
  it resolves and sorts the dependencies, keeps only eligible reviewers in them, and stores them on the tasks (a
  reviewer's reviewed tasks in pipeline order, a reviewed task's reviewers in pipeline order).
- A `Reviewer` can depend on another `Reviewer`, for example to run after it in a run batch. It does not review it.
- `max_reviews` (default `3`) and `get_max_reviews()` belong to the reviewer. It limits, for each reviewed task, the
  rounds in which the reviewer finds failures in that task (see "Statuses").
- `review_role`, `review_path` and `get_review_path()` are removed.

## Where the files live

```
REVIEWS_DIR/<workflow identity>/<reviewer key>/review-<n>/<reviewed key>.yaml

.winslow/local/reviews/story-e6a45029/
├── check-facts-1c9e04aa/
│   ├── review-1/
│   │   ├── write-chapter-524b2a84.yaml
│   │   └── write-chapter-b8ab98ab.yaml
│   └── review-2/
└── check-style-7f31d2b0/
    └── review-1/
```

A key is `Task.identity_key`. Each reviewer owns one folder, so two reviewers never share one. The file format, the
whole-round write by folder rename, the atomic rewrite of `actioned`, the ignored names, the warning for an ignored
file with failures, and the rules for an unreadable file stay as in `spec-review-cycle-producers.md`.

A round file gains one required key, written by the reviewer:

```yaml
failures:
  - says: "chapter 2 kills Mara, chapter 3 has her at the wedding"
actioned: false
seen: 2          # the actioned count of this task when the review started
```

A file without `seen`, or with a `seen` that is not a non-negative integer, raises like any other malformed file.
The error says to write `seen`, and the value to use comes from `actioned_count(key)`.

## Reopen: a fix asks every reviewer again

When a reviewed task actions a failure of one reviewer, it changed its work, so every other reviewer's pass is out
of date.

- The actioned count of a task is the number of its files that have failures and `actioned: true`, in all rounds of
  all its eligible reviewers. A file with no failures does not count, even when it says `actioned: true`.
- `actioned_counts()` on a reviewer returns `{reviewed key: actioned count}` for its reviewed tasks. A reviewer reads
  it when it starts a review and passes it to `write_review`, so an action that lands during the review is not
  counted as seen.
- A reviewer wants a new round for a task when the task's actioned count differs from the `seen` value in the
  reviewer's last-round file for it, or when that file has failures and is actioned. The count only grows while the
  set of reviewers stays the same. It can drop when a reviewer becomes ineligible or is renamed, and "differs" then
  still asks for a new round.

A reopen does not spend the limit of a task: the limit counts only rounds with failures in that task. The cycle
ends: a task actions at most `max_reviews - 1` files per reviewer, because `mark_actioned` refuses a file at its
limit, and each reopen follows an action.

## Statuses

"Pending" for a reviewed task and a reviewer: the task's file in that reviewer's last round has failures and is not
actioned. "At the limit" for a task and a reviewer: the reviewer's rounds that hold failures for the task number at
least `get_max_reviews()`. The first row that matches holds.

**A reviewed task**, across all its reviewers:

| Situation | Status | Context |
|---|---|---|
| pending with a reviewer, at the limit | `BLOCKED` | its failures at the limit, by reviewer key |
| pending with any reviewer | `ACTION_REQUIRED` | its failures, by reviewer key |
| otherwise | its own check | |

**A reviewer**, from its own last round and its reviewed tasks:

| Situation | Status | Message and context |
|---|---|---|
| a reviewed task is pending in its last round, at the limit | `BLOCKED` | a person resolves it; counts per task |
| a reviewed task is pending in its last round | `BLOCKED` | the tasks to fix; counts per task |
| a reviewed task is pending with another reviewer | `BLOCKED` | waiting for a fix asked by another reviewer |
| no round, a task has no file in it, a task's count differs from `seen`, or a file was actioned | `ACTION_REQUIRED` | |
| otherwise | `COMPLETED` | |

The third row stops a reviewer from reviewing work that is about to change; it holds the whole round, so one task
pending elsewhere delays the review of all its tasks. Below the limits it cannot deadlock: `mark_actioned()` with no
name actions every pending file of the task. At a limit a person resolves the failures, for example by setting
`actioned: true` by hand, which then reopens the other reviewers. A reviewer with no eligible reviewed task
completes on an empty round, as before.

A reviewed task answers from its own files, so it can be `COMPLETED` by its own check while a reviewer wants a new
round for it. Its other dependents then run on work that is not reviewed in its current form. To hold them back,
make them depend on the reviewer.

## The methods

| Name | Mixin | Meaning |
|---|---|---|
| `review_failures()` | `Producer` | `{reviewer key: failures}` of each reviewer it is pending with |
| `failures_at_limit()` | `Producer` | the part of `review_failures()` that is at the limit, by reviewer key |
| `mark_actioned(reviewer_key=None)` | `Producer` | sets `actioned: true` in its pending files, or in one |
| `get_reviewer_keys()` | `Producer` | the identity keys of its reviewers |
| `get_reviewed_keys()` | `Reviewer` | the identity keys of the tasks it reviews, in pipeline order |
| `get_current_review_count()` | `Reviewer` | its highest round number, `0` when there is none |
| `pending_failures()` | `Reviewer` | `{reviewed key: failures}` of each pending task in its last round |
| `limit_reached()` | `Reviewer` | true when a pending task in its last round is at the limit |
| `pending_elsewhere()` | `Reviewer` | a list of the keys of its reviewed tasks pending with another reviewer |
| `reviews(task)` | `Reviewer` | true when the reviewer reviews this `Producer` dependency. Default true |
| `review_is_wanted()` | `Reviewer` | true when no task is pending anywhere and a round is wanted (the row above) |
| `actioned_counts()` | `Reviewer` | `{reviewed key: actioned count}` (see "Reopen") |
| `write_review(failures, seen)` | `Reviewer` | writes the next round and returns its folder |

`write_review` takes `failures`, `{reviewed key: failures}`, where a task that is left out passes, and `seen`, the
result of `actioned_counts()` read when the review started, with every reviewed key. It never refuses for the limit.

`mark_actioned` refuses a named reviewer that is not one of the task's reviewers, a task with no pending file, and a
pending file at the limit. With no name it actions every pending file below its reviewer's limit and
returns their paths; it refuses only when there is no such file, and the files at a limit stay as they are.

## Gates

The tasks write their own `can_check` and `check` from the methods above, as in the earlier specs. The mixins add no
gate and no check, so every status is visible in the code of the task. With these gates the tables above hold:

```python
class WriteChapter(Producer, Task):
    def can_check(self):
        at_limit = self.failures_at_limit()
        self.block_if(at_limit, "a reviewer reached its limit", context={"failures": at_limit})
        return True

    def check(self):
        failures = self.review_failures()
        if failures:
            self.require_action("the reviews have failures", context={"failures": failures})
        return chapter_is_written(self.chapter)


class CheckFacts(Reviewer, Task):
    dependencies = [WriteChapter, FetchSources]

    def can_check(self):
        pending = self.pending_failures()
        counts = {key: len(failures) for key, failures in pending.items()}
        self.block_if(self.limit_reached(), "the limit is reached, a person resolves it", context={"pending": counts})
        self.block_if(pending, f"{len(pending)} tasks to fix", context={"pending": counts})
        elsewhere = self.pending_elsewhere()
        self.block_if(elsewhere, "waiting for fixes that another reviewer asked for", context={"tasks": elsewhere})
        return True

    def check(self):
        if self.review_is_wanted():
            self.require_action("the chapters are not reviewed as they stand")
        return True
```

A task with a `run` returns false from `check` instead of `require_action`, so Winslow runs it, and the run fixes the
work and calls `mark_actioned()`.

## Startup checks

Each is a `MisconfigurationError` that names the class. They run at graph build on eligible tasks.

- a class that is both `Reviewer` and `Producer`
- an eligible `Reviewer` whose explicit `dependencies`, resolved to classes (names and groups included), contain no
  `Producer` class: a forgotten mixin. A reviewer whose reviewed tasks are all skipped at run time passes.
- a `Reviewer` or `Producer` class that sets `check_ttl`
- a `Producer` class that is premier: a premier task is an implicit dependency of every task, so it would be
  reviewed by every reviewer

## Engine

- A batch that names a reviewer takes the tasks it reviews (today: its producers). A batch that names a reviewed task
  takes nothing more.
- A run batch checks a `Reviewer` or `Producer` task each time. Neither has a check TTL.
- `dependency_statuses` stays.

## Reading the files from a client

An agent outside Winslow writes rounds and sets `actioned` by hand, so it needs the paths and the counts. The
`review_files(task_key)` read serves them over the local client, the websocket and MCP, with absolute paths:

```json
{"reviewer": {"folder": "/srv/story/.winslow/local/reviews/story-e6a45029/check-facts-1c9e04aa",
              "next_round": 3,
              "actioned_counts": {"write-chapter-524b2a84": 2, "write-chapter-b8ab98ab": 1}},
 "producer": null}

{"reviewer": null,
 "producer": {"check-facts-1c9e04aa": {"round": 2, "path": "/srv/.../review-2/write-chapter-524b2a84.yaml",
                                       "pending": true, "at_limit": false}}}
```

- `reviewer` is set for a `Reviewer` task: its folder, the number of the next round, and the actioned count of each
  reviewed task, which the agent writes as `seen`. An agent makes the folder when it is missing, writes a round into
  a temporary folder in it, and renames that to `review-<next_round>`. When the rename fails, another writer was
  first: it reads the answer again and reviews again.
- `producer` is set for a `Producer` task, keyed by reviewer key, with an entry for each reviewer: the last round
  number (null when there is none), the path of its own file in that round (null when there is no file), whether it
  is pending, and whether it is at the limit. An agent sets `actioned: true` only in a pending file that is not at
  the limit.
- Both are null for a task that is neither. An unknown key is refused.

## Shared folders

The sessions of one workflow identity share the review folders. Two sessions that write round `n` of one reviewer at
once are separated by the whole-round rename: the second gets a `ReviewCycleError` and reviews again. An empty
`review-<n>` folder, which only a person makes, is replaced by the rename. A reviewer that
is renamed, or whose parameters change, gets a new identity key and a new folder. Its old folder stays on disk, and
Winslow does not read it.

## Alternatives considered for the mixins

- Class attributes in place of mixins, for example `reviewer = True` and `reviewed = True`. This works, but the review
  methods would then live on `Task` for every task, and a plain task would carry methods that do nothing.
- No marker on the reviewed task: a reviewer reviews all its explicit dependencies. A reviewer then cannot depend on a
  task without reviewing it.
- An explicit `reviews = ...` attribute on the reviewer. This needs no marker on the reviewed task, but the reviewed
  task still needs the methods, so it needs a mixin or methods on `Task`.

The mixins stay: they mark the two sides for the engine and keep the methods opt-in.

## Decisions

1. Reopen with the `seen` count.
2. Hand-written gates. The mixins add no gate and no check.
3. `review_failures()` grouped by reviewer key, and `mark_actioned()` acting on every pending file by default.
4. Reviewers of one task review at the same time; order comes only from a dependency between reviewers. A reviewer
   waits while the task is pending with another reviewer (the third reviewer row).
5. `reviews(task)` as the way to depend on a `Producer` task without reviewing it.
6. A class with both mixins is refused, so a reviewer is not reviewed. Reviewing a reviewer can come later.

## Done means

- Tests:
  - both tables and their row order; two reviewers of one task; a reviewer of several tasks
  - reopen after an action; a reopen that a new round of the acting reviewer does not cancel (the count only grows);
    the end at the limits; a reopen by another reviewer past a reviewer's own limit
  - a round without `seen`; `actioned_count` during a review
  - a forgotten `Producer` mixin; a class with both mixins; a premier `Producer`; a reviewer that depends on a
    reviewer; a plain dependency that is not reviewed; `reviews(task)` returning false; a group `Producer` dependency
  - `mark_actioned()` with some files at a limit; a reviewed task with a `run`
  - the folder and file names from identity keys; the `review_files` read over the three transports
  - the batch, TTL, restore and read tests in the new form
- Docs: `docs/review-cycle.md` rewritten for the relation.
- The exports `ReviewCycle` and `ReviewRole` are removed, and `Reviewer` and `Producer` are exported.
- `CHANGELOG.md` describes the final form, and notes that folders under a declared `review_path` are no longer read.
