# Reviews

A producer task makes work, and reviewer tasks review it and can send it back. A producer can have several
reviewers, for example one for facts and one for style, and a reviewer can review several producers. The graph stays
acyclic.

## Declare the tasks

A producer declares the `Producer` mixin before `Task`, and defines `review_fingerprint()`. A reviewer declares
`Reviewer` and depends on the producers that it reviews:

```python
from winslow import Parameter, Producer, Reviewer, Task, fingerprint


class WriteChapter(Producer, Task):
    chapter = Parameter(values=("1", "2", "3"))

    def review_fingerprint(self):
        return fingerprint(chapter_path(self.chapter))

    def check(self):
        return chapter_is_written(self.chapter)


class CheckFacts(Reviewer, Task):
    dependencies = [WriteChapter, FetchSources]


class CheckStyle(Reviewer, Task):
    dependencies = WriteChapter
```

A reviewer reviews its dependencies that are producers. `FetchSources` is a plain dependency of `CheckFacts`. To
depend on a producer without reviewing it, override `should_review(task)` and return false for it.

The mixins set the status of each task from the reviews (see [The statuses](#the-statuses)). The `can_check` and
`check` of a task add its own conditions, as in any task. A reviewer is complete without a `check`.

## A change asks every reviewer again

A review is a statement about one version of the work. The fingerprint of a producer is a text that changes when its
work changes: the return value of `review_fingerprint()`. A reviewer reads the fingerprints when its review starts
and writes them into its files. Winslow computes the fingerprint again on each check, and a reviewer whose last file
shows another value is asked for a new review. The final work is then the work that every reviewer passed.

Every change counts, whoever makes it: the producer that fixes a failure, a reviewer that rewords a sentence itself,
a person who edits a file. A reviewer that changes the work during its review read the work before its change, so it
is asked for one more review, like the other reviewers.

`fingerprint(*paths)` returns a SHA-256 digest of the content at the paths, in the given order:

| The path is | It adds |
|---|---|
| a file | the bytes of the file |
| a directory | the relative path and the bytes of each file below it, at any depth, in sorted order |
| not there | a marker, so work that is not written yet has a fingerprint too |

The names of the given paths take no part, so a moved project keeps its fingerprints. Pass the paths in a fixed
order, and pass only paths that hold the work of the producer. Any other text works as a fingerprint too, for
example a commit id or the version of a row.

## The states

A producer has one state with each of its reviewers. The state follows from the last file of the reviewer for the
producer and from the fingerprint of the producer now. It names who acts next:

| State | The last file of the reviewer | Who acts next |
|---|---|---|
| `review` | is missing, or has another fingerprint than the work | the reviewer reviews |
| `fix` | has the fingerprint of the work, and failures | the producer changes its work |
| `passed` | has the fingerprint of the work, and no failures | nobody |
| `declined` | as `fix`, with `actioned: true` | a person |
| `limit` | any that did not pass, at the limit of the reviewer | a person |

A producer answers failures with a change of its work: the fingerprint then differs, so the state is `review`. A
producer that leaves its work as it is sets `actioned: true` in the file, and a person decides: change the work, or
remove a wrong failure from the file.

The limit is `max_reviews`, `5` by default: the reviews of one producer by one reviewer. A round reviews a producer
when its file has a new fingerprint or failures, or follows a file with failures. Files in a row with one fingerprint
and no failures are one review, so a round for one producer leaves the count of the others as it is. A round in which
every file repeats is a review of each of its producers. The changes of all reviewers count: a producer that changed
four times is at the limit of a reviewer that passed every version. At the limit a person raises `max_reviews` of the
reviewer, or removes its folder to start its reviews again.

## The statuses

The first row that matches holds. A producer answers across all its reviewers:

| Situation | Status | Message |
|---|---|---|
| `limit` with a reviewer that failed the work as it stands | `BLOCKED` | a reviewer reached its limit |
| `declined` with a reviewer | `BLOCKED` | actioned, but the work is the version that failed |
| `fix` with a reviewer | `ACTION_REQUIRED` | the reviews have failures |
| otherwise | its own check | |

A reviewer answers across all its producers:

| Situation | Status | Message |
|---|---|---|
| a producer is not complete | `BLOCKED` | waiting for producers: write-chapter (2) (FAILED) |
| `limit` with a producer | `BLOCKED` | the limit is reached |
| a producer has failures on its work as it stands, from any reviewer | `BLOCKED` | a producer has open failures |
| `review` with a producer | `ACTION_REQUIRED` | the work is not reviewed as it stands |
| otherwise | its own check | |

The [signal context](tasks.md#attach-data-to-a-signal) of a producer carries `failures`, as
`{reviewer key: failures}`. The signal context of a reviewer carries `tasks`, the keys of the producers of that row.

A reviewer reviews only work that is done: it waits until each of its producers is complete. A producer with a
failure is `ACTION_REQUIRED` or `BLOCKED`, so its reviewers wait in the first row. The third row holds a reviewer
right after its own `run` wrote failures.

`ACTION_REQUIRED` asks for work outside Winslow. A task with a `run` is `FAILED` in that row instead, with the same
message, so Winslow runs it: the run of a producer changes the work, and the run of a reviewer writes a round.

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
failures:                  # a list of mappings, empty when this producer passed the round
  - says: "chapter 2 kills Mara, chapter 3 has her at the wedding"
actioned: false            # true: the producer leaves its work as it is
fingerprint: "9c2e41d0…"   # the fingerprint of the producer when the review started
```

The reviewer writes a whole round at once, so a reader sees a whole round or none. A failure that concerns two
producers goes into the file of each. The sessions of one workflow identity share the files.

## The methods

| Name | Mixin | Meaning |
|---|---|---|
| `review_fingerprint()` | `Producer` | the fingerprint of its work, defined by each producer class |
| `get_review_failures()` | `Producer` | `{reviewer key: failures}` of each reviewer that failed its work as it stands |
| `should_review(task)` | `Reviewer` | true when it reviews this producer dependency, true by default |
| `get_max_reviews()` | `Reviewer` | the limit, `max_reviews` by default |
| `get_fingerprints()` | `Reviewer` | `{producer key: fingerprint}`, read when a review starts |
| `write_review(failures, fingerprints)` | `Reviewer` | writes the next round and returns its folder |
| `review_folder` | `Reviewer` | its folder, with the rounds |

`write_review` takes `{producer key: failures}`, where a producer that is left out passes, and the result of
`get_fingerprints()`. A producer and a reviewer with a `run`:

```python
class DraftReport(Producer, Task):
    def review_fingerprint(self):
        return fingerprint(REPORT)

    def check(self):
        return REPORT.exists()

    def run(self):
        write_the_report(fixing=self.get_review_failures())


class ReviewReport(Reviewer, Task):
    dependencies = DraftReport

    def run(self):
        fingerprints = self.get_fingerprints()
        self.write_review({key: review_the_report() for key in fingerprints}, fingerprints)
```

## How Winslow runs a review task

- A batch that names a reviewer also takes its producers. Each producer is a full task of the batch: it has an outcome
  with its message and context, and the batch options apply to it, `force_run` and `force_success` included.
- A run batch checks a producer and a reviewer each time, also when its status passes, because the work and the review
  files can change. A batch processes the producers before their reviewer.
- A producer and a reviewer have no [check TTL](sessions.md#trust-a-verified-success-check_ttl). After a restore, they
  check their reviews again.

## Read the files from a client

An agent outside Winslow writes the rounds of a reviewer by hand. The `review_files` read of a
[served session](serve.md) gives it the absolute paths:

```json
{"reviewer": {"folder": "/srv/story/.winslow/local/reviews/story-e6a45029/check-facts-1c9e04aa",
              "next_round": 3,
              "fingerprints": {"write-chapter-524b2a84": "9c2e41d0…",
                               "write-chapter-b8ab98ab": "a1f37b52…"}},
 "producer": null}
```

For a reviewer: its folder, the number of its next round, and the fingerprint to write into the file of each
producer, in quotes. The agent makes the folder when it is missing, writes the round into a temporary folder in it,
then renames that to `review-<next_round>`. For a producer, an entry per reviewer: the last round number, the path of
its own file in it, and the state.

The `dependency_statuses` read returns the live status of each dependency of a task, so a reviewer reads its producers.
