# Spec: reviews by fingerprint and state

Status: built. It replaces the actioned count, the hand-written gates and most methods of
`spec-review-cycle-reviewers.md`. The relation, the folders, the rounds and the engine rules of that spec stay.

## Problem

A review is a statement about one version of the work. Winslow 0.9 names the version with the actioned count of
the producer, which moves only when the producer actions a failure.

In the open history book run, section 040 has three reviewers: fact checker, section reviewer, editor. The editor
reworded "the citadel of Messina" itself. The count did not move, so the fact checker and the section reviewer were
never asked about the new text. A person who edits the text by hand has the same effect.

A second problem shows in the fix. Each task builds its statuses by hand from query methods of the mixins. Each new
rule then needs a new method and a new line in the gates of every project.

## Goal

- Every change to the work of a producer asks every reviewer that did not read the changed work.
- One model that a person can say in a few sentences, and a small public surface.

## The fingerprint

A producer has a fingerprint: a text that changes when its work changes. Each producer class defines it:

```python
class WriteChapter(Producer, Task):
    def review_fingerprint(self):
        return fingerprint(chapter_path(self.chapter))
```

- A reviewer reads the fingerprints when its review starts, and writes them into its files.
- Winslow computes the fingerprint again on each check, and stores it nowhere else.
- This is the model of a code review tool, which binds an approval to a commit.

`fingerprint(*paths)` is a helper, exported from `winslow`. It returns the SHA-256 hex digest of one record for
each path, in the given order:

| The path is | Its record |
|---|---|
| a file | the tag `file`, then the bytes of the file |
| a directory | the tag `directory`, the number of its files, then the relative POSIX path and the bytes of each |
| not there | the tag `missing` |

- Each tag, path and content is written with its length before it, so two different inputs give two different
  digests.
- The files of a directory are every file below it, at any depth, sorted by relative POSIX path. The walk follows
  a link to a directory.
- The names of the given paths take no part, so a moved project keeps its fingerprints.
- The order of the paths is part of the result.
- A call with no path raises `ReviewCycleError`. So does a path that cannot be read.

## The state

A producer has one state with each of its reviewers. One pure function gives it, from the last file of the reviewer
for the producer, the fingerprint of the producer now, and the limit:

```python
def review_state(file, fingerprint, at_limit):
    if file is None or file.fingerprint != fingerprint:
        return LIMIT if at_limit() else REVIEW
    if not file.failures:
        return PASSED
    if at_limit():
        return LIMIT
    return DECLINED if file.actioned else FIX
```

| State | Who acts next |
|---|---|
| `REVIEW` | the reviewer: it did not read the work as it stands |
| `FIX` | the producer: the reviewer failed the work as it stands |
| `PASSED` | nobody |
| `DECLINED` | a person: the producer set `actioned` and left the work as it was |
| `LIMIT` | a person: the reviews of the producer reached the limit |

Consequences:

- A change of the work answers a failure. The producer writes no review file, and `mark_actioned()` is removed.
- A reviewer that changes the work during its review read the work before its change, so its state is `REVIEW`
  like that of every other reviewer. Two reviewers that change the work at the same time each read the change of
  the other in the next review.
- `actioned: true` has one meaning: the producer leaves its work as it is. A person then changes the work, or
  removes a wrong failure from the file.
- Work that goes back to a fingerprint that failed has its failures open again.
- A change that is taken back gives the earlier fingerprint, so a reviewer that passed that version is `PASSED`.
- The open failures of a pair are the failures of its last file, when that file has the fingerprint of the work.

## The statuses

The mixins set the status from the states. They override the sealed `_evaluate_can_check` (the blocks) and
`_evaluate_check` (the turn of the task), and then call the next class, so the constraints, the `can_check` and the
`check` of the task run as usual. The first row that matches holds.

A producer, across its reviewers:

| Situation | Status | Message |
|---|---|---|
| `LIMIT` with open failures | `BLOCKED` | a reviewer reached its limit |
| `DECLINED` | `BLOCKED` | actioned, but the work is the version that failed |
| `FIX` | `ACTION_REQUIRED` | the reviews have failures |
| otherwise | its own check | |

A reviewer, across its producers:

| Situation | Status | Message |
|---|---|---|
| a producer is not complete | `BLOCKED` | waiting for producers, with their names and statuses |
| `LIMIT` with a producer | `BLOCKED` | the limit is reached |
| a producer has open failures with any reviewer | `BLOCKED` | a producer has open failures |
| `REVIEW` with a producer | `ACTION_REQUIRED` | the work is not reviewed as it stands |
| otherwise | its own check, or complete when it defines none | |

- The signal context of a producer is `{"failures": {reviewer key: failures}}`. That of a reviewer is
  `{"tasks": [producer keys]}`.
- A task with a `run` is `FAILED` in the `ACTION_REQUIRED` row, with the same message, so Winslow runs it.
- A reviewer reviews only work that is done. The runner holds this row, because it has the statuses: it blocks a
  reviewer before its gate when the status of a producer is not a passing one. It first checks each producer
  that no check answered yet, and waits for each producer that another thread processes. A check batch checks its
  reviewers after its other tasks. A producer with open failures is not complete,
  so the third row holds a reviewer only right after its own run wrote failures.
- A reviewer with no producer is complete with no round.

## The limit

A change asks for a review, so reviewers that keep changing the work can ask each other without end. `max_reviews`
bounds this. It is the number of reviews of one producer by one reviewer, `5` by default.

- A round reviews the producers whose file does not repeat the file before it. A file repeats when it has the
  fingerprint of the file before it and neither has failures. A reviewer writes such a file in a round for another
  producer, so a stable chapter does not use up its limit.
- A round in which every file repeats reviews all its producers. An agent that writes rounds with an old
  fingerprint therefore reaches the limit.
- The count follows the versions of the work, so the changes of all reviewers use up the limit of each reviewer.
- At the limit a person raises `max_reviews` or removes the folder of the reviewer.

## The public surface

| Name | Mixin | Meaning |
|---|---|---|
| `review_fingerprint()` | `Producer` | defined by each producer class |
| `get_review_failures()` | `Producer` | `{reviewer key: failures}`, the open failures |
| `should_review(task)` | `Reviewer` | override to depend on a producer without reviewing it |
| `max_reviews`, `get_max_reviews()` | `Reviewer` | the limit |
| `get_fingerprints()` | `Reviewer` | `{producer key: fingerprint}`, read when a review starts |
| `write_review(failures, fingerprints)` | `Reviewer` | writes the next round |
| `review_folder` | `Reviewer` | its folder, with the rounds |

Every other method of 0.9 is removed or private.

## The file

```yaml
failures:
  - says: "chapter 2 kills Mara, chapter 3 has her at the wedding"
actioned: false
fingerprint: "9c2e41d0…"
```

- `fingerprint` replaces `seen`. It must be a `str`: YAML reads an unquoted `17`, `1.10` or `true` as another type,
  and the error says to write the value in quotes.
- The reviewer writes each round one time. A producer changes only `actioned`, by hand. `mark_actioned()` and
  the rewrite code are removed.
- A file of 0.9 has no `fingerprint` and is malformed. The error and the changelog give the two ways: remove the
  folder of the reviewer, or add `fingerprint: ""` to each file to keep its rounds for the limit.

## The `review_files` read

- `ReviewerFiles.fingerprints`, a `dict[str, str]`, replaces `actioned_counts`.
- `ProducerReview.state`, the value of the state, replaces `pending` and `at_limit`.

## Startup check

`check_reviews` raises `MisconfigurationError` when an eligible `Producer` class does not define
`review_fingerprint`: its method is the base method of the mixin. A `review_fingerprint()` that returns a value
that is not a `str` raises `ReviewCycleError` when it is read.

`check_reviews` also raises when a class declares its mixin after `Task`. The overrides of the mixin are then not
first in the MRO, and the reviews would not set the status.

## Cost

One gate or check of a review task computes the fingerprint of each producer it concerns one time. For
`fingerprint(*paths)` this is a read of the files of the producer. A review task has no check TTL.

## Code

| File | Content |
|---|---|
| `src/winslow/review/fingerprint.py` | `fingerprint(*paths)` |
| `src/winslow/review/state.py` | `ReviewState`, `Review`, `review_state`, `open_failures` |
| `src/winslow/review/files.py` | the folders and the files; `fingerprint` in a file; `repeats` |
| `src/winslow/review/mixins.py` | the public surface, the statuses, the limit |
| `src/winslow/review/relation.py` | the relation, the startup checks, the read |

## Tests

1. A failure asks the producer and holds every reviewer of it.
2. A change of the work answers a failure and asks every reviewer, with no review file written.
3. A change by a reviewer asks every reviewer, that reviewer too, and one more review completes all.
4. A change by hand asks every reviewer, and a change back does not.
5. A change during a review asks for the next review.
6. `actioned` on the same work blocks the producer for a person, and the removal of the failure completes all.
   `actioned` on changed work asks the reviewer.
7. Work that goes back has its failures open again.
8. The limit: a round for one producer is no review of the other, a reviewer that changes the work each round
   reaches it, rounds that all repeat reach it, failures at the limit block the producer, a raised `max_reviews`
   allows one more review, and a reviewer at the limit that passed the work is complete.
9. A producer and a reviewer with a `run` go round with no review file written by the producer.
10. `fingerprint`: files, directories, missing paths, links, order, inputs that must differ, no path.
11. A `Producer` without `review_fingerprint` stops the workflow at startup. A fingerprint that is not text raises.
12. The file form: no `fingerprint`, a file of 0.9, a `fingerprint` that is a number.
13. The `review_files` read serves the fingerprints and the states, over the local client, the websocket and MCP.

## Not in scope

- A "trivial change" rule that keeps a review across a change.
- A cache of fingerprints.
- A diff between two versions of the work.
