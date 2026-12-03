# Spec: typed changes, which wake only the reviewers of their type

Status: proposed, revised after review. It builds on `spec-review-fingerprint.md`: the fingerprint, the states, the
rounds and the folders stay. It adds two optional fields to a review file, one optional attribute to a reviewer, one
optional attribute and one optional method to a producer, and one rule to the state.

## Problem

Since 0.10, every change to the work of a producer asks every reviewer again, whoever makes it. That is right for a
change of substance. It is costly for a small one.

In the open history book, the texts of a section have three reviewers: a fact checker, a section reviewer and an
editor, and a fourth, a story auditor, was added after them. Each reviewer fixes small faults itself ("who finds it
fixes it"). On the Genpei War (30 pages, 2 Dec 2026):

- The story auditor's first round cost $5.84. The rechecks it set off cost about $21: fact checks, map audits and
  section reviews of pages where the auditor had changed a few words.
- The section reviewer of section 040 changed one word. That asked the fact checker for a ninth round, and the fact
  check stopped at its limit of 8. The editor and the auditor then waited on it.
- A reviewer that fixes on the fly is asked again for its own fix, so every fix costs it one more round.

A longer story has more sections and more reviewers, and each fix sets off the same chain.

## Goal

- A change says what kind of change it is. It wakes only the reviewers whose kind matches.
- A change that says nothing wakes every reviewer, as today. A workflow that declares no type behaves as today, file
  for file.
- A reviewer is not asked again for a typed change it made itself, whatever its type. This is intended: the author
  read the work and made the change.
- A producer can refuse a typed change, so a wrong label falls back to a full review.

## Types

A **type** is a name a workflow chooses, such as `wording`, `fact`, `map` or `image`.

A producer declares the types a change of its work can have:

```python
class WriteTexts(Producer, Task):
    content_types = ("fact", "wording")    # the default is (): no change of its work is typed
```

A reviewer declares the types it reviews:

```python
class CheckFacts(Reviewer, Task):
    content_types = ("fact",)          # wakes for a change of type fact, and for an untyped change

class ReviewTexts(Reviewer, Task):
    content_types = ("fact", "wording")

class EditStory(Reviewer, Task):
    content_types = None               # the default: wakes for every change
```

- `content_types = ()` wakes the reviewer for untyped changes only.
- Declaration checks, at the start of the graph: `content_types` is a tuple of non-empty strings; `content_types` is
  `None` or such a tuple; each type of a reviewer's `content_types` is in the `content_types` of at least one producer
  it reviews. A fault raises `MisconfigurationError` with the declared types in its message.

## The file: changes and after

A reviewer that changes the work of a producer during its round says so in its file for that producer, with two new
fields:

```yaml
failures: []
actioned: false
fingerprint: "9c2e41d0"       # the work as the review read it, as today
changes: [wording]            # the types of the reviewer's change of the work in this round
after: "b81f30aa"             # the fingerprint of the work after the change, read when the round is written
```

- Both fields are optional, and they go together: a file with one of them and not the other has no edge, and Winslow
  logs a warning.
- `changes` is a list of strings. Each must be in the producer's `content_types`. A file whose `changes` names a type
  that is not declared, or is not a list of strings, has no edge, and Winslow logs a warning that names the declared
  types. A typo then costs a review, never a skipped one. `_form_problem` and `FILE_FORM` say the form, and `after`
  must be text.
- `write_review(failures, fingerprints, changes=None)` takes `changes` as `{producer key: [types]}`. It reads `after`
  itself, from `review_fingerprint()`, when it writes the round. It raises for a type that is not declared.
- A hand-writing agent reads the fingerprint again after its edits. The `review_files` read serves the current
  fingerprints; a project may give its agents another way.

## Edges

An **edge** is a typed change of one producer:

```python
@dataclass(frozen=True)
class Edge:
    author: str          # the identity key of the reviewer
    round: int
    types: frozenset
    before: str          # the file's fingerprint
    after: str
    accepted: bool       # the producer accepts it (see below)
```

- A file makes an edge when it has a valid `changes` and `after`, and `after` is not equal to `fingerprint`.
- The edges of a producer are read from the files of all its reviewers, once per evaluation: a `_Reads` object
  holds the edges of each producer and the round counts of each reviewer for one gate or check, and
  `Reviewer._review_of` takes it as an argument. A producer with no `content_types` has no edges and reads no file
  for them.
- Two edges of two authors from one `before` are refused (`accepted: False`), so they count as untyped. The `after`
  of each is read when its round is written, so it can hold the change of the other author, of a type that the edge
  does not name.
- A file that cannot be read makes no edge, and Winslow logs one warning for its path. A file with a wrong `changes`
  or `after` gives one warning for each path and problem in a process.
- Removing the folder of a reviewer removes its edges. A review that carried over one of them then wakes. The docs say
  so.

## The producer can refuse an edge

```python
class WriteTexts(Producer, Task):
    def accepts_change(self, types, before, after):
        """Return True when a change of these types, from fingerprint before to fingerprint after, may carry a review
        over. The default returns True."""
```

- The producer keeps what it needs to answer. For example, it saves a snapshot of its work in `review_fingerprint()`
  for each fingerprint, and compares the two. The history book checks a `wording` change so: no date, figure, name,
  link or negation changed.
- An edge the producer refuses has `accepted: False`, and counts as untyped. An exception from it counts as a refusal,
  and Winslow logs it.
- Winslow caches the answer in memory for each `(workflow identity, producer key, types, before, after)`, under a
  lock for each key, so it is not asked twice in one process and two producers do not wait for each other.

## The read index

Winslow keeps an index in memory for each reviewer folder, keyed by its absolute path: for each round number, the
stamp of the round folder (inode and modification time), the parsed file of each producer, and the stamp of each
file (modification time and size).

- Each read lists the round folders once, and parses only a round that is new or whose stamp changed. A check with
  no new round parses no file. A file added to a round folder changes its stamp.
- A round that is missing drops out of the index. A folder with no round leaves the index.
- The last file of a producer is read again from disk when it has failures or its file stamp changed: the producer
  sets `actioned` in it, and a person removes a wrong failure from it. The round counts take the last file from the
  same read.
- A file that cannot be read is kept as unreadable, and is read again on each access, so a person can repair it.
- The parse runs outside the lock; one lock guards the merge into the index.

## The state: a review carries over typed changes

The fingerprints a reviewer's passed file carries over to:

```python
def carried_from(edges, reviewer_key, content_types, start):
    """Return the frozenset of fingerprints reachable from start through the edges that do not wake the reviewer,
    start included. An edge does not wake the reviewer when it is accepted and the reviewer is its author, or when
    it is accepted, content_types is not None and the edge has no type in content_types."""
```

- It is reachability in a graph over fingerprints, with a visited set. A revert (X to Y, then Y to X) is a cycle, and
  is legal.
- It is pure, and lives in `state.py`.

The state function takes it:

```python
def review_state(file, fingerprint, at_limit, carried):
    """carried is the frozenset that carried_from returns for the file, or an empty set when file is None."""
    reads_now = file is not None and fingerprint == current_of(file)   # see below
    if file is None or (not reads_now and (file.failures or fingerprint not in carried)):
        return (LIMIT if at_limit() else REVIEW), False
    if not file.failures:
        return PASSED, not reads_now
    ...LIMIT, DECLINED, FIX as today
```

- `current_of(file)` is the fingerprint the file's failures stand for: `after` when the file has a valid `after`,
  else `fingerprint`. Failures written with a change of the work are thus bound to the work after the change, and
  the producer is asked to fix them. `open_failures` uses the same rule.
- Failures do not carry over: a file with failures carries nothing.
- `Review` gets `carried: bool`: True when the state is `PASSED` through edges.

## The limit

A carried review uses none of the limit. `ReviewFile.repeats(before)` is also true when neither file has failures
and the file's fingerprint is reachable from the earlier file's fingerprint through edges that do not wake the
reviewer. So a reviewer of many producers, which writes a file for each, does not count a producer it carried over
when its next round writes that producer's new fingerprint.

A round counts toward the limit for a producer only when its file has failures or records a change of the reviewer,
or when every file of the round repeats. A passed file of a changed producer does not count: upstream edits and a
person's rulings change a producer, and each passed review of them used up the limit before.

## What a project reads

- `Producer.review_states()` returns the `Review` of the producer with each of its reviewers.
- `Reviewer.review_states()` returns the `Review` of each producer it reviews.
- `winslow.review.review_passed(folder, producer_key, fingerprint, edges, content_types)` is the same rule without a
  task instance, for a project that reads a reviewer's folder by path. `producer_edges(folders, producer_key,
  accepts, content_types, logger=None)` reads the edges from the folders of the reviewers. It takes the declared
  types to refuse an undeclared type.
- The `review_files` read gives, for a producer, its edges: author, round, types, before, after, accepted.
  `ProducerReview` in the model gets them, over the local, websocket and MCP clients.
- Migration note in the changelog: a project that compares fingerprints in the files itself reads the state through
  these functions instead, or it sees a carried review as not passed.

## The window

The edge runs from the fingerprint the review read to the fingerprint after the change. A change by another party
during the review is inside the edge. A producer that implements `accepts_change` over the real content sees that
change, and refuses an edge that holds more than its types allow. A producer that does not implement it accepts such
an edge. The docs say this, and say to implement `accepts_change` where other parties change the work during a
review.

## Docs

`docs/review-cycle.md`:

- A new section "A change can name its type", after "A change asks every reviewer again": types, the file fields,
  edges, `accepts_change`, the window.
- "A change asks every reviewer again" gets its rule: a reviewer that changes the work and names the type of its
  change is not asked again for it.
- "The review files" gets `changes` and `after`. "The methods" gets `review_states`, `review_passed`,
  `producer_edges`. "Read the files from a client" gets the edges.

Rules of `AGENTS.md` hold: the working path only, positive statements, each fact once.

## Tests

- A workflow with no types behaves as today, file for file (the existing suite passes unchanged).
- Reviewer A makes a `wording` change: B (`fact`) and A stay `PASSED` with `carried`; C (`None`) is asked. No round
  is written for A or B.
- The same change of type `fact`: B is asked.
- A typed change, then an untyped change by the producer: every reviewer is asked.
- Two typed changes in a row by two reviewers: a third reviewer of neither type carries over both.
- Two reviewers make typed changes from the same `before`: the edges do not join, and a third reviewer is asked.
- A revert cycle: a reviewer carries over it, and the search ends.
- `accepts_change` returns False, and raises: the edge is untyped, and is asked once per process.
- An undeclared type, a malformed `changes`, `changes` without `after`: no edge, a warning.
- `write_review` with `changes` writes `after`; with an undeclared type it raises.
- Failures with `changes` and `after`: the producer is asked to fix (open failures bound to `after`), and its fix
  wakes every reviewer.
- A reviewer of many producers carries one over and writes its next round: that producer's limit count does not
  rise.
- Removing a reviewer's folder wakes the reviewers that carried over its edges.
- Declaration checks: a `content_types` type no producer declares raises.
- `review_files` serves the edges over the local, websocket and MCP clients.

## Out of scope

- A recheck that reads only the diff since the last passed round.
- A limit counted from the producer's last own change, in place of the whole life of the review.
