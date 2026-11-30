"""A workflow project for the review cycle tests, written into a temp folder.

A relative review_path then starts at that folder (the project root), so the
review files of a test never reach the repository. The tasks follow the
example of the review cycle spec."""

import textwrap
from pathlib import Path

WORKFLOW = """
from winslow import Workflow


class Review(Workflow):
    # A review cycle task ignores it. Publish, a plain task, keeps it.
    check_ttl = 3600
"""

TASKS = """
import json
from pathlib import Path

from winslow import Parameter, ReviewCycle, ReviewRole, Task


def work_file(task, name):
    return Path(task.root_dir) / "work" / name


class ProducerGate:
    def can_check(self):
        failures, limit = self.get_failures(), self.get_max_reviews()
        at_limit = self.get_current_review_count() >= limit
        self.block_if(
            failures and at_limit,
            f"{limit} reviews, the last has failures",
            context={"failures": failures},
        )
        return True


class ReviewerGate:
    def can_check(self):
        failures, limit = self.get_failures(), self.get_max_reviews()
        at_limit = self.get_current_review_count() >= limit
        message = (
            f"{limit} reviews, the last has failures"
            if at_limit
            else f"{len(failures)} failures to fix"
        )
        self.block_if(failures, message, context={"failures": failures})
        return True


# -- a pair with no run: the work happens outside Winslow ----------------------


class WriteClaims(ProducerGate, ReviewCycle, Task):
    review_role = ReviewRole.PRODUCER
    review_path = "reviews/claims"

    def check(self):
        failures = self.get_failures()
        if failures:
            self.require_action(
                f"the review has {len(failures)} failures",
                context={"failures": failures},
            )
        return work_file(self, "claims.txt").exists()


class ReviewClaims(ReviewerGate, ReviewCycle, Task):
    review_role = ReviewRole.REVIEWER
    review_path = "reviews/claims"
    dependencies = WriteClaims

    def check(self):
        if self.review_is_wanted():
            self.require_action("the work is not reviewed as it stands")
        return True


# -- a pair with an overridden limit -------------------------------------------


class WriteSummary(WriteClaims):
    review_path = "reviews/summary"

    def get_max_reviews(self):
        return 1


class ReviewSummary(ReviewClaims):
    review_path = "reviews/summary"
    dependencies = WriteSummary

    def get_max_reviews(self):
        return 1


# -- a pair with a run ---------------------------------------------------------


class DraftReport(ProducerGate, ReviewCycle, Task):
    review_role = ReviewRole.PRODUCER
    review_path = "reviews/report"

    def check(self):
        # A task with a run returns False, so Winslow runs it again.
        return not self.get_failures() and work_file(self, "report.txt").exists()

    def run(self):
        report = work_file(self, "report.txt")
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(f"draft after review {self.get_current_review_count()}")
        if self.get_failures():
            self.mark_actioned()


class ReviewReport(ReviewerGate, ReviewCycle, Task):
    review_role = ReviewRole.REVIEWER
    review_path = "reviews/report"
    dependencies = DraftReport

    def check(self):
        return not self.review_is_wanted()

    def run(self):
        # The test plants the failures of the next review in this file.
        planned = work_file(self, "report-failures.json")
        self.write_review(json.loads(planned.read_text()) if planned.exists() else [])


# -- a pair with parameters ----------------------------------------------------


class WriteChapter(ProducerGate, ReviewCycle, Task):
    review_role = ReviewRole.PRODUCER
    chapter = Parameter(values=("1", "2"))

    def get_review_path(self):
        return f"reviews/chapter-{self.chapter}"

    def check(self):
        failures = self.get_failures()
        if failures:
            self.require_action(
                f"chapter {self.chapter} has {len(failures)} failures",
                context={"failures": failures},
            )
        return True


class ReviewChapter(ReviewerGate, ReviewCycle, Task):
    review_role = ReviewRole.REVIEWER
    chapter = Parameter(values=("1", "2"))
    dependencies = WriteChapter

    def get_review_path(self):
        return f"reviews/chapter-{self.chapter}"

    def depends_on(self, task):
        return task.chapter == self.chapter

    def check(self):
        if self.review_is_wanted():
            self.require_action("the chapter is not reviewed as it stands")
        return True


# -- a pair whose producer is skipped ------------------------------------------


class RetiredDraft(ReviewCycle, Task):
    review_role = ReviewRole.PRODUCER
    review_path = "reviews/retired"

    def is_eligible(self):
        return False

    def check(self):
        return True


class ReviewRetired(ReviewerGate, ReviewCycle, Task):
    review_role = ReviewRole.REVIEWER
    review_path = "reviews/retired"
    dependencies = RetiredDraft

    def check(self):
        return not self.review_is_wanted()


# -- a plain task, which keeps the check TTL of the workflow -------------------


class Publish(Task):
    def check(self):
        return True
"""

# Each broken workflow holds one declaration that the startup checks refuse.
BROKEN = {
    "no_role": """
        from winslow import ReviewCycle, Task

        class Unassigned(ReviewCycle, Task):
            review_path = "reviews/x"

            def check(self):
                return True
    """,
    "ttl_set": """
        from winslow import ReviewCycle, ReviewRole, Task

        class Trusted(ReviewCycle, Task):
            review_role = ReviewRole.PRODUCER
            review_path = "reviews/x"
            check_ttl = 60

            def check(self):
                return True
    """,
    "split": """
        from winslow import ReviewCycle, ReviewRole, Task

        class Writer(ReviewCycle, Task):
            review_role = ReviewRole.PRODUCER
            review_path = "reviews/writer"

            def check(self):
                return True

        class Checker(ReviewCycle, Task):
            review_role = ReviewRole.REVIEWER
            review_path = "reviews/checker"
            dependencies = Writer

            def check(self):
                return True
    """,
    "no_path": """
        from winslow import ReviewCycle, ReviewRole, Task

        class Nowhere(ReviewCycle, Task):
            review_role = ReviewRole.PRODUCER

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
    _write(root / "workflows" / "review" / "tasks" / "cycle.py", TASKS)
    for name, tasks in BROKEN.items():
        _write(
            root / "workflows" / name / "workflow.py",
            f"""
            from winslow import Workflow

            class {name.title().replace("_", "")}(Workflow):
                pass
            """,
        )
        _write(root / "workflows" / name / "tasks" / "cycle.py", tasks)
    return root
