# The review cycle

A producer task makes work. A reviewer task depends on it, reviews the work, and can send it back. The cycle
lives in review files: each task reads them in its own gate and check, so every status is the answer of the
check of that task. The graph stays acyclic.

## Declare the two tasks

Both tasks declare the `ReviewCycle` mixin before `Task`, a role, and the same review folder:

```python
from winslow import ReviewCycle, ReviewRole, Task


class WriteClaims(ReviewCycle, Task):
    review_role = ReviewRole.PRODUCER
    review_path = "research/claims.reviews"

    def can_check(self):
        failures, limit = self.get_failures(), self.get_max_reviews()
        at_limit = self.get_current_review_count() >= limit
        self.block_if(failures and at_limit, f"{limit} reviews, the last has failures",
                      context={"failures": failures})
        return True

    def check(self):
        failures = self.get_failures()
        if failures:
            self.require_action(f"the review has {len(failures)} failures", context={"failures": failures})
        return claims_are_whole()


class ReviewClaims(ReviewCycle, Task):
    review_role = ReviewRole.REVIEWER
    review_path = "research/claims.reviews"
    dependencies = WriteClaims

    def can_check(self):
        failures, limit = self.get_failures(), self.get_max_reviews()
        at_limit = self.get_current_review_count() >= limit
        message = f"{limit} reviews, the last has failures" if at_limit else f"{len(failures)} failures to fix"
        self.block_if(failures, message, context={"failures": failures})
        return True

    def check(self):
        if self.review_is_wanted():
            self.require_action("the work is not reviewed as it stands")
        return True
```

The mixin reads and writes the review files. The gates and the checks belong to the tasks. The
[signal context](tasks.md#attach-data-to-a-signal) carries the failures to a client, which reads them from
`signal_context` and does not parse the message.

Each review cycle task declares a role and a review folder, and no `check_ttl`. `review_path` is relative to
the project root. A task with parameters overrides `get_review_path()`, so each instance has its own folder.
A reviewer and its producer read the same folder.

## The review files

The review folder holds `review-1.yaml`, `review-2.yaml`, and so on:

```yaml
failures:            # a list of mappings, empty when the review passed
  - claim: "040.7"
    says: "The quote gives the date, not who commanded."
actioned: true       # set by the producer once it has changed the work
```

Each file holds a mapping with a `failures` list. The reviewer writes each file. The producer sets
`actioned: true` on the last file. The last file is the one with the highest number, and a gap in the
numbers changes nothing. A missing folder means no review. A date in a file stays text.

## The statuses

With the tasks above, the last review file gives these statuses. The first row that matches holds:

| Last review file | Producer | Reviewer |
|---|---|---|
| failures, not actioned, `get_current_review_count() >= get_max_reviews()` | `BLOCKED` | `BLOCKED` |
| failures, not actioned | `ACTION_REQUIRED` | `BLOCKED` |
| none | its own check | `ACTION_REQUIRED` |
| actioned | its own check | `ACTION_REQUIRED` |
| no failures, not actioned | its own check | `COMPLETED` |

The first row ends the cycle at `max_reviews`, which is `3` by default. Override `get_max_reviews()` to set
it per task. A person resolves the last review outside the workflow, for example by clearing the folder, and
the next check answers from the files as they are then.

`ACTION_REQUIRED` asks for work outside Winslow. A task with a `run` returns false from `check` instead, so
Winslow runs it.

## The methods

| Name | Meaning |
|---|---|
| `get_review_path()` | the review folder, `review_path` by default |
| `get_max_reviews()` | the limit of the cycle, `max_reviews` by default |
| `get_current_review_count()` | the highest number of a review file, `0` when there is none |
| `get_failures()` | the failures of the last file, empty when there is no file or it is actioned |
| `review_is_wanted()` | true when there is no file or the last one is actioned |
| `write_review(failures)` | for the reviewer: writes the next file and returns its path |
| `mark_actioned()` | for the producer: sets `actioned: true` on the last file and returns its path |

`write_review` and `mark_actioned` write to a temporary name and move the file into place, so a reader sees
a whole file. `mark_actioned` works on a last file that has failures and is below the limit.

A producer and a reviewer with a `run` go round the cycle in run batches:

```python
class DraftReport(ReviewCycle, Task):
    review_role = ReviewRole.PRODUCER
    review_path = "reviews/report"

    def check(self):
        return not self.get_failures() and report_exists()

    def run(self):
        write_the_report()
        if self.get_failures():
            self.mark_actioned()


class ReviewReport(ReviewCycle, Task):
    review_role = ReviewRole.REVIEWER
    review_path = "reviews/report"
    dependencies = DraftReport

    def check(self):
        return not self.review_is_wanted()

    def run(self):
        self.write_review(review_the_report())
```

The gates of the first example apply to this pair too. In a run batch the producer is processed before its
reviewer, so the producer acts on a new review in the next batch.

## How Winslow runs a review cycle task

- A batch that names a reviewer also takes its producer, each dependency with the producer role. The
  producer is a full task of the batch: it has an outcome with its message and context, and the batch
  options apply to it, `force_run` and `force_success` included. A batch that names a producer takes
  nothing more.
- A run batch checks a review cycle task each time, also when its status passes, because its review files
  can change.
- A review cycle task has no [check TTL](sessions.md#trust-a-verified-success-check_ttl). After a restore, a
  producer that passed in the earlier process checks its review files again.

## Read the producer from the reviewer

The `dependency_statuses` read of a [served session](serve.md) returns the live status of each dependency of
a task, in pipeline order:

```json
[{"key": "write-claims-7120c55b", "label": "write-claims ('040')", "status": "ACTION_REQUIRED"}]
```

A skipped dependency is left out.
