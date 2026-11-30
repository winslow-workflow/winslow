# Reviews

A producer task makes work, and reviewer tasks review it and can send it back. A producer can have several
reviewers, for example one for facts and one for style, and a reviewer can review several producers. Each task reads
the review files in its own gate and check, so every status is the answer of the check of that task. The graph stays
acyclic.

## Declare the tasks

A producer declares the `Producer` mixin before `Task`. A reviewer declares `Reviewer` and depends on the producers
that it reviews:

```python
from winslow import Parameter, Producer, Reviewer, Task


class WriteChapter(Producer, Task):
    chapter = Parameter(values=("1", "2", "3"))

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
        self.block_if(self.limit_reached(), "the limit is reached", context={"pending": counts})
        self.block_if(pending, f"{len(pending)} tasks to fix", context={"pending": counts})
        elsewhere = self.pending_elsewhere()
        self.block_if(elsewhere, "waiting for another reviewer", context={"tasks": elsewhere})
        return True

    def check(self):
        if self.review_is_wanted():
            self.require_action("the chapters are not reviewed as they stand")
        return True


class CheckStyle(Reviewer, Task):
    dependencies = WriteChapter
    # The same can_check and check as CheckFacts. Put them in a shared base
    # class when several reviewers use them.
```

A reviewer reviews its dependencies that are producers. `FetchSources` is a plain dependency of `CheckFacts`. To
depend on a producer without reviewing it, override `reviews(task)` and return false for it.

The mixins read and write the review files. The gates and the checks belong to the tasks, so every status shows in the
code of the task. The [signal context](tasks.md#attach-data-to-a-signal) carries the failures to a client, which
reads them from `signal_context` and does not parse the message.

## The review files

Each reviewer has a folder under [`REVIEWS_DIR`](settings.md), named by the identity of the workflow and the identity
key of the reviewer. Each round is a folder in it with one file for each producer, named by the identity key of the
producer:

```
.winslow/local/reviews/story-e6a45029/
├── check-facts-1c9e04aa/
│   ├── review-1/
│   │   ├── write-chapter-524b2a84.yaml
│   │   └── write-chapter-b8ab98ab.yaml
│   └── review-2/
└── check-style-7f31d2b0/
    └── review-1/
```

```yaml
failures:            # a list of mappings, empty when this producer passed the round
  - says: "chapter 2 kills Mara, chapter 3 has her at the wedding"
actioned: false      # the producer sets true after it changed its work
seen: 2              # the actioned count of the producer when the review started
```

The reviewer writes a whole round at once, so a reader sees a whole round or none. A producer sets `actioned: true` in
its own files, so no two producers write the same file. A failure that concerns two producers goes into the file of
each. The sessions of one workflow identity share the files.

## A fix asks every reviewer again

The actioned count of a producer is the number of its files, in all rounds of all its reviewers, that have failures
and are actioned. A reviewer writes the count into each file as `seen`. When the producer fixes a failure for one
reviewer, its count grows, so every reviewer whose last file shows another count is asked for a new round. The final
work is then the work that every reviewer passed.

## The statuses

A producer is pending with a reviewer when its file in the last round of that reviewer has failures and is not
actioned. The limit is `max_reviews`, `3` by default: the rounds in which one reviewer finds failures in one producer.
With the gates above, the first row that matches holds.

A producer answers across all its reviewers:

| Situation | Status |
|---|---|
| pending with a reviewer, at the limit | `BLOCKED` |
| pending with any reviewer | `ACTION_REQUIRED` |
| otherwise | its own check |

A reviewer answers from its own last round and its producers:

| Situation | Status |
|---|---|
| a producer is pending in its last round, at the limit | `BLOCKED` |
| a producer is pending in its last round | `BLOCKED` |
| a producer is pending with another reviewer | `BLOCKED` |
| no round, a producer has no file in it, a count differs from `seen`, or a file was actioned | `ACTION_REQUIRED` |
| otherwise | `COMPLETED` |

At the limit a person resolves the failures outside the workflow, for example by setting `actioned` by hand. A reviewer
whose producers are all skipped completes on an empty round.

`ACTION_REQUIRED` asks for work outside Winslow. A task with a `run` returns false from `check` instead, so Winslow
runs it, and the run fixes the work and calls `mark_actioned()`.

## The methods

| Name | Mixin | Meaning |
|---|---|---|
| `review_failures()` | `Producer` | `{reviewer key: failures}` of each reviewer it is pending with |
| `failures_at_limit()` | `Producer` | the part of `review_failures()` at the limit |
| `mark_actioned(reviewer_key=None)` | `Producer` | actions its pending files below the limit, or the one named |
| `get_reviewer_keys()` | `Producer` | the identity keys of its reviewers |
| `get_reviewed_keys()` | `Reviewer` | the identity keys of its producers, in pipeline order |
| `reviews(task)` | `Reviewer` | true when it reviews this producer dependency, true by default |
| `get_max_reviews()` | `Reviewer` | the limit, `max_reviews` by default |
| `get_current_review_count()` | `Reviewer` | its highest round number, `0` when there is none |
| `pending_failures()` | `Reviewer` | `{producer key: failures}` of each pending producer in its last round |
| `limit_reached()` | `Reviewer` | true when a pending producer in its last round is at the limit |
| `pending_elsewhere()` | `Reviewer` | the keys of its producers that are pending with another reviewer |
| `review_is_wanted()` | `Reviewer` | true when no producer is pending anywhere and a new round is wanted |
| `actioned_counts()` | `Reviewer` | `{producer key: actioned count}`, read when a review starts |
| `write_review(failures, seen)` | `Reviewer` | writes the next round and returns its folder |

`write_review` takes `{producer key: failures}`, where a producer that is left out passes, and `seen`, the result of
`actioned_counts()` from the start of the review:

```python
class ReviewReport(Reviewer, Task):
    dependencies = DraftReport

    def check(self):
        return not self.review_is_wanted()

    def run(self):
        seen = self.actioned_counts()
        self.write_review({key: review_the_report() for key in self.get_reviewed_keys()}, seen)
```

## How Winslow runs a review task

- A batch that names a reviewer also takes its producers. Each producer is a full task of the batch: it has an outcome
  with its message and context, and the batch options apply to it, `force_run` and `force_success` included.
- A run batch checks a producer and a reviewer each time, also when its status passes, because its review files can
  change. In a run batch the producers are processed before their reviewer.
- A producer and a reviewer have no [check TTL](sessions.md#trust-a-verified-success-check_ttl). After a restore, they
  check their review files again.

## Read the files from a client

An agent outside Winslow writes rounds and sets `actioned` by hand. The `review_files` read of a
[served session](serve.md) gives it the absolute paths:

```json
{"reviewer": {"folder": "/srv/story/.winslow/local/reviews/story-e6a45029/check-facts-1c9e04aa",
              "next_round": 3,
              "actioned_counts": {"write-chapter-524b2a84": 2, "write-chapter-b8ab98ab": 1}},
 "producer": null}
```

For a reviewer: its folder, the number of its next round, and the actioned counts to write as `seen`. The agent makes
the folder when it is missing, writes the round into a temporary folder in it, then renames that to
`review-<next_round>`. For a producer, an
entry per reviewer: the last round number, the path of its own file in it, and whether it is pending or at the limit.
The agent sets `actioned: true` in a pending file that is not at the limit.

The `dependency_statuses` read returns the live status of each dependency of a task, so a reviewer reads its producers.
