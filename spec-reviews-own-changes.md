# Spec: a reviewer is not asked again for its own change

Status: proposed, revised after review (21 Dec 2026). It builds on `spec-review-types.md`: the fingerprint, the
states, the rounds, the types and the edges stay. It adds one attribute and one getter to a reviewer, lets a
reviewer declare a change that has no type, and changes one rule of `wakes`.

## Problem

A reviewer that changes the work of a producer is asked to review that change itself.

Winslow already prevents this in one case: a change the reviewer declares with types, on a producer that declares
types, that the producer accepts, and where no other author has an edge from the same fingerprint. `wakes` returns
False for the author of such an edge. Every other change of a reviewer asks it again:

- a change of a producer that declares no `content_types`, which has no edges at all;
- a change the reviewer made and did not declare.

In the open history book, the producers of the `plan` workflow declare no types. On the Southern fronts story
(49 pages, 20 Dec 2026), at the review of the claims:

- Section 020 took four rounds. Rounds 2 and 3 had no failures, and three changes of the reviewer each. Round 4
  read those three changes alone and passed.
- Section 050 took five rounds, at about $1 a round, with no failure after round 2.
- In each such round the reviewer read a new sample of claims that had passed, changed some, and so asked itself
  again. The review ends only when a round happens to change nothing.

The owner's rule, 20 Dec 2026: a reviewer should not trigger itself.

## Goal

- By default, a change that a reviewer declares as its own does not ask that reviewer again, whether the producer
  declares types or not.
- A reviewer can ask for a review of its own changes with one attribute.
- A change still asks every other reviewer, by the rules of the types, as today.
- A producer can still refuse a change, and a refused change asks every reviewer, its author too.
- A change that nobody declares asks every reviewer, as today. Winslow never guesses whose change it is.

## The attribute

```python
class Reviewer:
    # Self review cycles can cause unnecessary loops. Enable it only when a
    # task explicitly needs this behavior.
    reviews_own_changes = False

    def get_reviews_own_changes(self):
        return self.reviews_own_changes
```

- It follows `max_reviews` and `get_max_reviews`, on the same class: a class attribute, and an instance method
  that returns it.
- Winslow calls the getter only.
- The getter has no docstring: it has no reason to give that its name does not.
- `check_reviews` raises `MisconfigurationError` where the class attribute is not a bool.
- The review graph does not give it, and its schema stays at version 1: the feature is used internally (the
  owner's ruling, 21 Dec 2026).

## A change with no type

Today a review file records a change with two fields that come together: `changes`, a list of one or more types,
and `after`, the fingerprint after the change.

New rule: **a change may have no type.** In the file that is `after` with no `changes`, or with an empty list.

```yaml
failures: []
actioned: false
fingerprint: "a81f30aa"      # the work the reviewer read
after: "b81f30aa"            # the work after the change of the reviewer
```

The reviewer declares it. Winslow does not record `after` by itself: at the time of the write it cannot tell the
reviewer's change from a change by the producer, by a person or by a task that ran again, and a wrong record would
pass work that nobody read.

- `write_review(failures, fingerprints, changes)`: a key that is present in `changes` declares a change of that
  producer and writes `after`. Its value is the list of types, and an empty list is a change with no type. Today
  an empty list is dropped. A key that is absent declares nothing, as today.
- By hand: the agent reads the fingerprint again after its edits, from `review_files`, and writes it as `after`.
  `review_files` serves it already; no field is added.
- `ReviewFile.records_change` is True for a file with `after`, with or without types. So the failures of such a
  file stand for the work at `after`.
- `changes` with types and no `after` stays a fault of the file, as today. So does a type the producer does not
  declare.

## Edges

- A file that records a change makes an `Edge`, also for a producer with no `content_types`. `Producer._edges` no
  longer returns `()` for such a producer.
- An edge of a change with no type has `types = frozenset()`.
- `accepts_change` is asked for every edge. For a change with no type it gets `frozenset()`, which no override
  gets today. The default accepts.
- The rule "two authors from one fingerprint are refused" holds for these edges too.

## `wakes`

```python
def wakes(edge, reviewer_key, content_types, reviews_own_changes=False):
    if not edge.accepted:
        return True
    if edge.author == reviewer_key:
        return reviews_own_changes
    return not edge.types or content_types is None or bool(edge.types & content_types)
```

Two rules change:

- The author of an accepted edge is asked again only where `get_reviews_own_changes()` is True. Today it is never
  asked.
- An edge with no type asks every other reviewer, also one that declares `content_types`. Without `not edge.types`
  the empty set would match no type, and a change with no type would wake nobody.

`wakes`, `carried_from` and `review_passed` are public, and the history repo calls `review_passed`. Each takes the
new value as a last parameter with the default False. `Reviewer._carried` passes the value of the getter.

## What changes for a workflow

| Case | Today | With this spec |
|---|---|---|
| Typed change, accepted, passed file, default reviewer | author not asked | the same |
| Typed change, accepted, passed file, `reviews_own_changes = True` | author not asked | author asked |
| Change with failures in the same round, typed producer | producer fixes | the same, whatever the attribute |
| Declared change with no type, producer with no types, passed file | cannot be declared | author not asked |
| Declared change with failures, producer with no types | failures stand for the old work, and the producer never sees them | failures stand for the work at `after`: producer fixes |
| Change that nobody declares | everyone asked | the same |
| Change the producer refuses | everyone asked | the same |

The fourth row is the fix. The fifth is a fault of today that the new rule also ends.

## What changes on upgrade

- **A file that holds `after` and no `changes`.** Today Winslow warns and ignores it. Now it is a declared change
  with no type: its author passes where it was asked, its failures stand for `after`, and its round counts toward
  the limit.
- **The limit.** The rule is unchanged: a round whose file records a change counts toward `max_reviews`. For a
  producer with no types such a round could not be written through `write_review` before, so these rounds count
  for the first time. With `reviews_own_changes = True` a reviewer that changes the work in every round therefore
  ends at `max_reviews`.
- **`accepts_change`.** An override gets `frozenset()` for the first time.
- `spec-review-types.md` promised that a workflow which declares no type behaves as today, file for file. That no
  longer holds for a file with `after`. The changelog says so.

Minor version: 0.11.0 to 0.12.0.

## Out of scope

- Two reviewers that change the work in turn and wake each other. The types answer that.
- A reviewer that changes the work and declares nothing. Every reviewer is asked, as today.
- A producer's fix that lies in a file it may not change. See the history repo.

## Work

1. `mixins.py`: `Reviewer.reviews_own_changes`, `get_reviews_own_changes`, `_carried`; `write_review` and
   `_check_changes` for a key with an empty list; `Producer._edges` for a producer with no types.
2. `relation.py`: the check that the attribute is a bool.
3. `files.py`: `records_change`, `_change_problem`, `_makes_edge`, `producer_edges` (`frozenset(file.changes)`
   where `changes` is None), `review_passed`, the warning text and `FILE_FORM`.
4. `state.py`: `wakes`, `carried_from`, and the docstring of `review_state` where it names an undeclared change.
5. `graph.py`: no change. The edges of its `wakes_by_type` have no author, so the value has no effect there.
6. `tests/test_reviews.py` and `tests/test_review_graph.py`: one test for each row of the table; a typed reviewer
   woken by a change with no type; two reviewers that declare from one fingerprint; a file with `after` alone on a
   typed producer. The tests of an undeclared change during a review stay as they are and must still pass.
7. `docs/review-cycle.md`, and `docs/review-graph.md` where a sentence would be false: the working path only, as
   `AGENTS.md` says. `CHANGELOG.md`, with the section "What changes on upgrade".
8. In the history repo, after the release: the reviewers of `plan` and `pre-plan` write `after`;
   `story/reviews.py` gives edges for a producer with no types; the line of `agents/reviews.md` on those two
   workflows goes.
