"""A workflow project for the review tests, written into a temp folder.

The tests run in that folder and point REVIEWS_DIR into it, so the review files
of a test never reach the repository. The gates follow the review spec."""

import textwrap
from pathlib import Path

WORKFLOW = """
from winslow import Workflow


class Review(Workflow):
    # A review task ignores it. Publish, a plain task, keeps it.
    check_ttl = 3600
"""

TASKS = """
import json
from pathlib import Path

from winslow import Parameter, Producer, Reviewer, Task


def work_file(name):
    # The tests run in the project folder.
    return Path("work") / name


class ProducerGates:
    def can_check(self):
        at_limit = self.failures_at_limit()
        self.block_if(at_limit, "a reviewer reached its limit", context={"failures": at_limit})
        return True

    def check(self):
        failures = self.review_failures()
        if failures:
            self.require_action("the reviews have failures", context={"failures": failures})
        return self.work_done()


class ReviewerGates:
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
            self.require_action("the work is not reviewed as it stands")
        return True


# -- two chapters, reviewed for facts and for style ----------------------------


class FetchSources(Task):
    def check(self):
        return True


class WriteOutline(ProducerGates, Producer, Task):
    groups = "drafts"

    def work_done(self):
        return True


class WriteChapter(ProducerGates, Producer, Task):
    chapter = Parameter(values=("1", "2"))

    def work_done(self):
        return work_file(f"chapter-{self.chapter}.md").exists()


class CheckFacts(ReviewerGates, Reviewer, Task):
    # It reads the outline and the sources, and reviews only the chapters.
    dependencies = [WriteChapter, WriteOutline, FetchSources]

    def reviews(self, task):
        return isinstance(task, WriteChapter)


class CheckStyle(ReviewerGates, Reviewer, Task):
    dependencies = WriteChapter
    max_reviews = 2


class CheckOutline(ReviewerGates, Reviewer, Task):
    dependencies = WriteOutline


class AuditOutline(ReviewerGates, Reviewer, Task):
    # It names its producer through a group, and runs after another reviewer.
    # Its name sorts first, but the pipeline places it after CheckOutline.
    dependencies = ["drafts", CheckOutline]


class LegacyCheck(ReviewerGates, Reviewer, Task):
    # A skipped reviewer with no producer: the startup checks skip it.
    dependencies = FetchSources

    def is_eligible(self):
        return False


class ShadowCheck(ReviewerGates, Reviewer, Task):
    # A skipped reviewer: it reviews nothing.
    dependencies = WriteChapter

    def is_eligible(self):
        return False


# -- a producer and a reviewer with a run --------------------------------------


class DraftReport(Producer, Task):
    def check(self):
        # A task with a run returns False, so Winslow runs it again.
        return not self.review_failures() and work_file("report.txt").exists()

    def run(self):
        report = work_file("report.txt")
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("a new draft")
        if self.review_failures():
            self.mark_actioned()


class ReviewReport(ReviewerGates, Reviewer, Task):
    dependencies = DraftReport

    def check(self):
        return not self.review_is_wanted()

    def run(self):
        # The test plants the failures of the next review in this file.
        planned = work_file("report-failures.json")
        failures = json.loads(planned.read_text()) if planned.exists() else []
        seen = self.actioned_counts()
        self.write_review({key: failures for key in self.get_reviewed_keys()}, seen)


# -- a reviewer whose producer is skipped --------------------------------------


class RetiredDraft(Producer, Task):
    def is_eligible(self):
        return False

    def check(self):
        return True


class ReviewRetired(ReviewerGates, Reviewer, Task):
    dependencies = RetiredDraft


# -- a plain task, which keeps the check TTL of the workflow -------------------


class Publish(Task):
    def check(self):
        return True
"""

# Each broken workflow holds one declaration that the startup checks refuse.
BROKEN = {
    "both_mixins": """
        from winslow import Producer, Reviewer, Task

        class Draft(Producer, Task):
            def check(self):
                return True

        class SelfReviewing(Producer, Reviewer, Task):
            dependencies = Draft

            def check(self):
                return True
    """,
    "ttl_set": """
        from winslow import Producer, Task

        class Trusted(Producer, Task):
            check_ttl = 60

            def check(self):
                return True
    """,
    "premier_producer": """
        from winslow import Producer, Task

        class Setup(Producer, Task):
            is_premier = True

            def check(self):
                return True
    """,
    "forgotten_mixin": """
        from winslow import Reviewer, Task

        class Draft(Task):
            def check(self):
                return True

        class CheckDraft(Reviewer, Task):
            dependencies = Draft

            def check(self):
                return True
    """,
}


def _write(path, source):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source))


def write_project(root):
    """Write the review project into root and return root."""
    root = Path(root)
    _write(root / "workflows" / "review" / "workflow.py", WORKFLOW)
    _write(root / "workflows" / "review" / "tasks" / "reviews.py", TASKS)
    for name, tasks in BROKEN.items():
        _write(
            root / "workflows" / name / "workflow.py",
            f"""
            from winslow import Workflow

            class {name.title().replace("_", "")}(Workflow):
                pass
            """,
        )
        _write(root / "workflows" / name / "tasks" / "reviews.py", tasks)
    return root
