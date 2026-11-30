# Spec: the review cycle with many producers

Status: proposal for the branch `signal-message-on-task-outcome`. It extends `spec-review-cycle.md` and replaces
its file format. Not built.

## Goal

One reviewer reviews the work of several producers, for example five writers of one story and a reviewer that
checks their cohesion. Every failure belongs to one producer, and no two producers ever write the same file. One
format serves every cycle: a cycle with one producer is a cycle with many producers, where many is one.

The rest of `spec-review-cycle.md` holds: each task answers from the files in its own gate and check, the graph
stays acyclic, a batch that names a reviewer takes its producers, a run batch checks a review cycle task each
time, and a review cycle task has no check TTL.

## Where the reviews live

The review folder of a cycle is `REVIEWS_DIR / <workflow identity> / <review_path>`, for example
`.winslow/local/reviews/story-3f9a1c2b/chapters`. `REVIEWS_DIR` defaults to `.winslow/{env}/reviews`, relative
to the working directory. The workflow identity is `Workflow.cache_namespace`, so the sessions of one workflow
identity share the reviews. This part is built (commit `cc9253c`).

## Rounds and files

```
chapters/
├── review-1/
│   ├── write-chapter-3f9a1c2b.yaml
│   ├── write-chapter-1a2b77e0.yaml
│   └── write-chapter-c41d9a05.yaml
└── review-2/
    └── ...
```

- A round is a folder named `review-<n>`, `n` from 1, no leading zero. Only such folders count; a file named
  `review-<n>.yaml` (the old format) and any other entry are ignored. The last round is the one with the highest
  number. A gap in the numbers changes nothing. A missing review folder means no round.
- The producers of a reviewer are the eligible tasks in its `dependent_tasks` with the producer role (the
  existing `producers_of`). Each has one file per round, named `<identity key>.yaml`. The identity key is
  `Task.identity_key`: the instance name and a digest of the parameter values.
- A file whose name is not the identity key of a producer of the reviewer is ignored. When an ignored file has
  failures, the reviewer logs a warning that names it. An identity key changes when a producer is renamed, or
  between processes when a parameter value has a repr with a memory address (see `Task.identity_key`).
- A producer file:

  ```yaml
  failures:          # a list of mappings, empty when this producer passed the round
    - says: "chapter 2 kills Mara, chapter 4 has her at the wedding"
  actioned: false    # the producer sets true after it changed its work
  ```

- A failure that concerns two producers is written into the file of each. Each producer actions its own copy.
- A producer file that is empty, is not a mapping, has no `failures` list of mappings, has an `actioned` that is
  not a boolean, or holds a value that is not JSON data raises. The task that reads it ends in `ERROR`. The
  reviewer reads the file of each of its producers. A producer reads only its own file.

## Who writes what

- The reviewer writes a whole round at once. It writes a file for every producer into a temporary folder in the
  review folder, named `.review-<n>.<random>.tmp`, then renames that folder to `review-<n>`. A reader therefore
  sees a whole round or no round. The rename fails when a non-empty `review-<n>` exists, so of two writers of one
  round only the first succeeds; the second gets a `ReviewCycleError`. An empty `review-<n>` folder is replaced.
  A temporary folder that a crashed writer leaves behind does not match a round name and is ignored.
- A producer sets `actioned: true` in its own file of the last round, and in no other file. It writes to a
  temporary file and moves it into place, so the file keeps its mode and a reader sees a whole file.
- A person or an overseer can do both by hand, outside Winslow.

## Statuses

"Pending" means a producer whose file in the last round has failures and is not actioned. "At the limit" is
`get_current_review_count() >= get_max_reviews()`: the limit counts rounds. The first row that matches holds.
The rows follow from the example tasks below; the mixin adds no gate and no check.

**A producer**, from its own file in the last round:

| Its file | Status | Message and context |
|---|---|---|
| pending, at the limit | `BLOCKED` | the limit is reached; its failures |
| pending | `ACTION_REQUIRED` | the count of its failures; its failures |
| no round, no file, no failures, or actioned | its own check | |

**The reviewer**, from all producer files in the last round:

| Last round | Status | Message and context |
|---|---|---|
| a producer is pending, at the limit | `BLOCKED` | the limit is reached; the failure count of each pending producer |
| a producer is pending | `BLOCKED` | the count of pending producers; the failure count of each |
| no round, or a producer has no file in it | `ACTION_REQUIRED` | |
| a failure was actioned | `ACTION_REQUIRED` | |
| no failures in any file | `COMPLETED` | |

A producer with no file in the last round, for example one added after the round, is not reviewed in it, so the
reviewer is asked for a new round. A reviewer whose producers are all skipped has no producer: its round holds
no file, and it completes.

The limit stops the cycle only while a producer is pending. A round past the limit is possible after a person
actions the failures by hand, or after a producer joins: the reviewer is asked again. `write_review` has no
limit rule.

The reviewer's context holds a count per producer, not the failures themselves: several producers' failures can
pass `SIGNAL_CONTEXT_SIZE_BYTES`. Each producer's context holds its own failures. A reviewer or a producer whose
context passes the cap ends in `ERROR`.

## The mixin

| Name | Role | Meaning |
|---|---|---|
| `get_current_review_count()` | both | the highest round number, `0` when there is none |
| `get_producer_keys()` | reviewer | the identity keys of its producers, in pipeline order |
| `get_failures()` | producer | its own failures in the last round. Empty when it has no file there or actioned it |
| `pending_failures()` | reviewer | `{identity key: failures}` of the pending producers in the last round |
| `review_is_wanted()` | reviewer | true when no producer is pending and a round is wanted: there is no round, a producer has no file in the last round, or a failure was actioned |
| `write_review(failures)` | reviewer | writes the next round and returns its folder |
| `mark_actioned()` | producer | sets `actioned: true` in its own file of the last round and returns the path |

`write_review` takes a mapping from identity key to a list of failure mappings. A producer that is left out
gets an empty list, so an empty mapping is a round that every producer passed. A key that is not one of
`get_producer_keys()` is refused, and so is a value that is not a list of JSON-data mappings.

`mark_actioned()` refuses when the producer has no file in the last round, when its file has no failures, and at
the limit. `get_review_path()`, `get_max_reviews()` and `review_folder()` stay as they are.

```python
class WriteChapter(ReviewCycle, Task):
    review_role = ReviewRole.PRODUCER
    review_path = "chapters"
    chapter = Parameter(values=("1", "2", "3"))

    def can_check(self):
        failures, limit = self.get_failures(), self.get_max_reviews()
        at_limit = self.get_current_review_count() >= limit
        self.block_if(failures and at_limit, f"{limit} reviews, the last has failures", context={"failures": failures})
        return True

    def check(self):
        failures = self.get_failures()
        if failures:
            self.require_action(f"the review has {len(failures)} failures", context={"failures": failures})
        return chapter_is_written(self.chapter)


class ReviewStory(ReviewCycle, Task):
    review_role = ReviewRole.REVIEWER
    review_path = "chapters"
    dependencies = WriteChapter

    def can_check(self):
        pending, limit = self.pending_failures(), self.get_max_reviews()
        at_limit = self.get_current_review_count() >= limit
        message = f"{limit} reviews, the last has failures" if at_limit else f"{len(pending)} producers to fix"
        counts = {key: len(failures) for key, failures in pending.items()}
        self.block_if(pending, message, context={"pending": counts})
        return True

    def check(self):
        if self.review_is_wanted():
            self.require_action("the story is not reviewed as it stands")
        return True
```

## Startup checks

Each is a `MisconfigurationError` that names the class. The checks look at eligible tasks only, so a skipped
producer or a skipped reviewer never stops a workflow.

- existing: a concrete `ReviewCycle` task with no `review_role`; a `ReviewCycle` class that sets `check_ttl`; a
  `review_path` that is missing, absolute, or contains `..`; a reviewer whose producer has another review folder
- new: a producer that is a producer of two or more eligible reviewers
- new: two eligible reviewers with the same review folder

A producer with no eligible reviewer and a reviewer with no eligible producer are legal: the first answers from
its own check only, and the second completes on an empty round.

## Known behavior

- A producer reads the last round and then writes its file. When a new round lands in between, from another
  session of the same workflow identity or from a person, the producer marks the older round. It stays
  `ACTION_REQUIRED` and actions the new round on its next check.
- In a run batch the producers are processed before their reviewer, so a producer acts on a new round in the
  next batch.

## Choices of this spec, to confirm

1. A producer with no file in the last round asks the reviewer for a new round, and its own status is its own
   check.
2. A file with a name that is no producer key is ignored, with a warning when it has failures.
3. A producer belongs to at most one eligible reviewer, and a review folder to at most one eligible reviewer.
4. `pending_failures()` and `get_producer_keys()` as reviewer methods beside the producer's `get_failures()`.
5. The reviewer's context holds counts, not failures.

## Done means

- Tests:
  - each row of both tables, and the row order
  - a round of several producers; a cohesion failure in two files; a producer that actions while another is
    pending; a producer added after a round; an ignored file, with the warning when it has failures; an
    unreadable producer file; an old `review-<n>.yaml` file that is ignored
  - the whole-round write; a second writer that meets a non-empty round folder; an empty mapping
  - `mark_actioned` touching only its own file and refusing in each case; `write_review` refusing an unknown key
    and a bad value
  - the at-limit case with a producer file missing
  - the startup checks, with a skipped producer and a skipped reviewer that pass them
  - the existing batch, TTL, restore and read tests in the new format
- Docs: `docs/review-cycle.md` describes the new format and the statuses.
- `CHANGELOG.md` describes the review cycle in its final form.
