# Spec: the review cycle

Status: proposal for the branch `signal-message-on-task-outcome`. Not built.

## Goal

A producer task makes work. A reviewer task, which depends on it, reviews the work and can send it back. The
cycle lives in review files. Each task reads them in its own check, so every status stays the answer of the
task's own check. The graph stays acyclic, and no status is written across tasks.

## Review files

A piece of work has one review folder, given by the mixin. It holds `review-1.yaml`, `review-2.yaml`, and so on.

```yaml
failures:            # a list of mappings, empty when the review passed
  - claim: "040.7"
    says: "The quote gives the date, not who commanded."
actioned: true       # set by the producer once it has changed the work
```

- The reviewer writes each file. The producer only sets `actioned: true` on the last file.
- Only files named `review-<n>.yaml` count. The last file is the one with the highest number. A gap in the
  numbers changes nothing.
- A missing folder means no review.
- A file that is empty, not a mapping, or has no `failures` list raises. The task ends in `ERROR`, never in a
  clean review.

## Statuses

The first row that matches holds.

| Last review file | Producer | Reviewer |
|---|---|---|
| failures, not actioned, `get_current_review_count() >= get_max_reviews()` | `BLOCKED` | `BLOCKED` |
| failures, not actioned | `ACTION_REQUIRED` | `BLOCKED` |
| none | its own check | `ACTION_REQUIRED` |
| actioned | its own check | `ACTION_REQUIRED` |
| no failures, not actioned | its own check | `COMPLETED` |

- Row 1 ends the cycle. Both blocks say the limit is reached and carry the failures as context. A person or the
  overseer resolves it by hand, outside the workflow, for example by clearing the folder. The next check answers
  from the files as they are then.
- `ACTION_REQUIRED` means work done outside Winslow. A task with a `run` returns false instead, since Winslow
  runs a task only after a failed check (`runner/base.py`, `process_task`).

## The mixin `ReviewCycle`

| Name | Kind | Meaning |
|---|---|---|
| `review_role` | class attribute | `ReviewRole.PRODUCER` or `ReviewRole.REVIEWER`. Default `None` |
| `review_path` | class attribute | the review folder, relative to the project root |
| `get_review_path()` | method | returns `review_path`. A task with parameters overrides it |
| `max_reviews` | class attribute | default `3` |
| `get_max_reviews()` | method | returns `max_reviews` |
| `get_current_review_count()` | method | the highest number of a review file, `0` when there is none |
| `get_failures()` | method | the failures of the last file. Empty when there is no file or it is actioned |
| `review_is_wanted()` | method, reviewer | true when there is no file or the last one is actioned |
| `write_review(failures)` | method, reviewer | writes the next file |
| `mark_actioned()` | method, producer | sets `actioned: true` on the last file. See below |

`mark_actioned()` refuses when there is no file, when the last file has no failures, and at the limit (row 1). The two
writing methods write to a temporary name and move the file into place.

The mixin adds no gate and no check. The tasks write their own:

```python
class WriteClaims(ReviewCycle, Task):
    review_role = ReviewRole.PRODUCER
    review_path = "research/claims.reviews"

    def can_check(self):
        failures, limit = self.get_failures(), self.get_max_reviews()
        at_limit = self.get_current_review_count() >= limit
        self.block_if(failures and at_limit, f"{limit} reviews, the last has failures", context={"failures": failures})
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

## Engine changes

1. **A batch that names a reviewer takes its producer.**
   - The producer of a reviewer is each task in its `dependent_tasks` (resolved through `depends_on`) whose
     `review_role` is `PRODUCER`. A producer whose status is `SKIPPED` is not added.
   - Added in `_open_batch` (`runner/headless.py`), before the records are made. A producer already in the
     batch, or already added for another reviewer, is not added again.
   - The added producer is a full task of the batch: it has a record with its message and context, it is
     checked in a check batch and processed in a run batch, and the batch options apply to it, `force_run` and
     `force_success` included.
   - `actions.py` chooses the single-task path (`_single_check_body`, `_single_run_body` in
     `runner/interactive.py`) before `_open_batch` runs. That path handles only the first task. The choice must
     be made after the producers are added, so a batch that gained tasks runs the bulk path.
   - One direction only: a batch that names a producer takes nothing more.

2. **A review cycle task is always checked in a run batch.** `process_task` (`runner/base.py`) skips a task with
   a `run` whose status already passes. That shortcut does not apply to a review cycle task.

3. **A review cycle task has no check TTL.** A snapshot keeps neither `BLOCKED` nor `ACTION_REQUIRED`, so a
   restored producer with a TTL would show as passed while its last review has failures.
   `Workflow.effective_check_ttl` returns `None` for a review cycle task.

4. **Startup checks**, each a `MisconfigurationError` naming the class:
   - a concrete `ReviewCycle` task with no `review_role`
   - a `ReviewCycle` class that sets `check_ttl`
   - a reviewer whose producer has another `get_review_path()`

5. **Tasks get the project root.** A task holds only its workflow config today. Each task gets the workflow's
   `root_dir` when the tasks are created. Without a `root_dir`, `review_path` is relative to the current
   directory.

6. **A read for a task's dependency statuses**, served over the local client, the websocket and MCP. A skipped
   dependency is left out.

   ```json
   [{"key": "write-claims-7120c55b", "label": "write-claims ('040')", "status": "COMPLETED"}]
   ```

7. **PyYAML** becomes a dependency of Winslow.

## Known behavior

- In a run batch the producer is processed before its reviewer. A reviewer whose `run` writes the review
  therefore produces a review its producer sees only in the next batch.

## Choices of this spec, to confirm

The maintainer decided the rest. These four are this spec's own:

1. The file format above.
2. `review_is_wanted()`, `write_review()` and `mark_actioned()`.
3. `review_path` relative to the project root, and item 5.
4. A skipped dependency left out of the read.

## Done means

- Tests:
  - each row of the table, and the row order
  - a gap in the numbers, a missing folder, an unreadable last file
  - `mark_actioned` refusing in each case
  - an overridden `get_max_reviews()`, a task with no role, a reviewer and producer with different paths
  - a producer with parameters and `depends_on`, a skipped producer
  - a producer and a reviewer with a `run`
  - a request naming one reviewer, run as a batch of two, with the producer's message in the batch
  - a batch naming both, and `force_run` and `force_success` on a batch naming the reviewer alone
  - a producer with a `run` that passed and is checked again in a run batch
  - a workflow `check_ttl` that review cycle tasks ignore, and a session restore
  - the read over the local client, the websocket and MCP
- Docs: a page for the review cycle, and the read in `docs/serve.md`.
- `pyproject.toml` and the lock file list PyYAML.
- A `CHANGELOG.md` entry under Unreleased.
