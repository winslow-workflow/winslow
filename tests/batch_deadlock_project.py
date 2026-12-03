"""A workflow project for the batch claim deadlock test, written into a temp
folder. It mirrors the shape of a section of a book: two producers, one of
which depends on the other, and one reviewer for each.

    write-texts  <-  find-images
        ^                ^
    check-texts      check-images

Each check calls the hook of its task in HOOKS, if the test set one, so the
test can hold a check open and order the threads with events."""

import textwrap
from pathlib import Path

# {(task class name, "check" or "run"): callable(task)}. The test fills it and
# clears it. A check hook returns the result of the check.
HOOKS = {}

WORKFLOW = """
from winslow import Workflow


class Section(Workflow):
    pass
"""

TASKS = """
from winslow import Producer, Reviewer, Task

from batch_deadlock_project import HOOKS


def hook(task, step="check"):
    callback = HOOKS.get((type(task).__name__, step))
    return True if callback is None else callback(task)


class WriteTexts(Producer, Task):
    def review_fingerprint(self):
        return "texts"

    def check(self):
        return hook(self)


class FindImages(Producer, Task):
    dependencies = WriteTexts

    def review_fingerprint(self):
        return "images"

    def check(self):
        return hook(self)


class CheckTexts(Reviewer, Task):
    dependencies = WriteTexts

    def check(self):
        return hook(self)


class CheckImages(Reviewer, Task):
    dependencies = FindImages

    def check(self):
        return hook(self)
"""


RUN = """

    def run(self):
        hook(self, "run")
"""


def write_project(root, runs=False):
    """Write the project into root and return root. With runs, each task has a
    run, which calls its run hook; without, each task only checks, like the
    tasks of an agent."""
    root = Path(root)
    tasks = TASKS
    if runs:
        tasks = tasks.replace(
            "        return hook(self)\n", "        return hook(self)\n" + RUN
        )
    for path, source in (
        (root / "workflows" / "section" / "workflow.py", WORKFLOW),
        (root / "workflows" / "section" / "tasks" / "section.py", tasks),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source))
    return root
