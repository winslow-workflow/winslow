"""A workflow project for the review tests, written into a temp folder.

The tests run in that folder and point REVIEWS_DIR into it, so the review files
of a test never reach the repository."""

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

from winslow import Parameter, Producer, Reviewer, Task, fingerprint


def work_file(name):
    # The tests run in the project folder.
    return Path("work") / name


# -- two chapters, reviewed for facts and for style ----------------------------


class FetchSources(Task):
    def check(self):
        return True


class WriteOutline(Producer, Task):
    groups = "drafts"

    def can_check(self):
        # The gate of the task itself, which runs after the reviews.
        self.block_if(work_file("outline.hold").exists(), "the outline is on hold")
        return True

    def check(self):
        return True

    def review_fingerprint(self):
        return fingerprint(work_file("outline.md"))


class WriteChapter(Producer, Task):
    chapter = Parameter(values=("1", "2"))

    def check(self):
        return work_file(f"chapter-{self.chapter}.md").exists()

    def review_fingerprint(self):
        return fingerprint(work_file(f"chapter-{self.chapter}.md"))


class CheckFacts(Reviewer, Task):
    # It reads the outline and the sources, and reviews only the chapters.
    dependencies = [WriteChapter, WriteOutline, FetchSources]

    def should_review(self, task):
        return isinstance(task, WriteChapter)


class CheckStyle(Reviewer, Task):
    dependencies = WriteChapter
    max_reviews = 2


class CheckOutline(Reviewer, Task):
    dependencies = WriteOutline


class AuditOutline(Reviewer, Task):
    # It names its producer through a group, and runs after another reviewer.
    # Its name sorts first, but the pipeline places it after CheckOutline.
    dependencies = ["drafts", CheckOutline]


class LegacyCheck(Reviewer, Task):
    # A skipped reviewer with no producer: the startup checks skip it.
    dependencies = FetchSources

    def is_eligible(self):
        return False


class ShadowCheck(Reviewer, Task):
    # A skipped reviewer: it reviews nothing.
    dependencies = WriteChapter

    def is_eligible(self):
        return False


# -- a producer and a reviewer with a run --------------------------------------


class DraftReport(Producer, Task):
    def review_fingerprint(self):
        return fingerprint(work_file("report.txt"))

    def check(self):
        return work_file("report.txt").exists()

    def run(self):
        report = work_file("report.txt")
        report.parent.mkdir(parents=True, exist_ok=True)
        # Each run adds a line, so each draft has its own fingerprint.
        previous = report.read_text() if report.exists() else ""
        report.write_text(previous + "a new draft\\n")


class ReviewReport(Reviewer, Task):
    dependencies = DraftReport

    def run(self):
        # The test plants the failures of the next review in this file.
        planned = work_file("report-failures.json")
        failures = json.loads(planned.read_text()) if planned.exists() else []
        fingerprints = self.get_fingerprints()
        # The test plants words that this reviewer puts into the report itself.
        reworded = work_file("report-reworded.txt")
        if reworded.exists():
            reworded.replace(work_file("report.txt"))
        self.write_review({key: failures for key in fingerprints}, fingerprints)


class Ship(Task):
    # A plain task after a reviewer. A run of it probes the reviewer alone.
    dependencies = ReviewReport

    def check(self):
        return work_file("shipped.txt").exists()

    def run(self):
        work_file("shipped.txt").write_text("shipped")


# -- a reviewer whose producer is skipped --------------------------------------


class RetiredDraft(Producer, Task):
    # A skipped producer: the startup checks do not ask for its fingerprint.
    def is_eligible(self):
        return False

    def check(self):
        return True


class ReviewRetired(Reviewer, Task):
    dependencies = RetiredDraft


# -- two sections with typed changes ------------------------------------------


class WriteSection(Producer, Task):
    section = Parameter(values=("1", "2"))
    content_types = ("fact", "wording")

    def check(self):
        return work_file(f"section-{self.section}.md").exists()

    def review_fingerprint(self):
        return fingerprint(work_file(f"section-{self.section}.md"))

    def accepts_change(self, types, before, after):
        # The test plants the answer in a file. Each question adds a line.
        asked = work_file("accepts-asked.txt")
        previous = asked.read_text() if asked.exists() else ""
        asked.write_text(previous + "asked\\n")
        planned = work_file("accepts.txt")
        answer = planned.read_text() if planned.exists() else "yes"
        if answer == "raise":
            raise ValueError("the snapshot is missing")
        return answer == "yes"


class ReviewTexts(Reviewer, Task):
    dependencies = WriteSection
    content_types = ("fact", "wording")


class CheckSectionFacts(Reviewer, Task):
    dependencies = WriteSection
    content_types = ("fact",)


class EditSections(Reviewer, Task):
    # content_types is None: each change asks it.
    dependencies = WriteSection


class AuditSections(Reviewer, Task):
    # An empty content_types: only an untyped change asks it.
    dependencies = WriteSection
    content_types = ()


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
            def review_fingerprint(self):
                return "draft"

            def check(self):
                return True

        class SelfReviewing(Producer, Reviewer, Task):
            dependencies = Draft

            def review_fingerprint(self):
                return "draft"

            def check(self):
                return True
    """,
    "ttl_set": """
        from winslow import Producer, Task

        class Trusted(Producer, Task):
            check_ttl = 60

            def review_fingerprint(self):
                return "trusted"

            def check(self):
                return True
    """,
    "premier_producer": """
        from winslow import Producer, Task

        class Setup(Producer, Task):
            is_premier = True

            def review_fingerprint(self):
                return "setup"

            def check(self):
                return True
    """,
    "no_fingerprint": """
        from winslow import Producer, Reviewer, Task

        class Draft(Producer, Task):
            def check(self):
                return True

        class CheckDraft(Reviewer, Task):
            dependencies = Draft

            def check(self):
                return True
    """,
    "wrong_order": """
        from winslow import Producer, Reviewer, Task

        class Draft(Task, Producer):
            def review_fingerprint(self):
                return "draft"

            def check(self):
                return True

        class CheckDraft(Reviewer, Task):
            dependencies = Draft
    """,
    "unknown_review_type": """
        from winslow import Producer, Reviewer, Task

        class Draft(Producer, Task):
            content_types = ("wording",)

            def review_fingerprint(self):
                return "draft"

            def check(self):
                return True

        class CheckDraft(Reviewer, Task):
            dependencies = Draft
            content_types = ("fact",)
    """,
    "content_types_empty_name": """
        from winslow import Producer, Task

        class Draft(Producer, Task):
            content_types = ["wording", ""]

            def review_fingerprint(self):
                return "draft"

            def check(self):
                return True
    """,
    "own_changes_not_bool": """
        from winslow import Producer, Reviewer, Task

        class Draft(Producer, Task):
            def review_fingerprint(self):
                return "draft"

            def check(self):
                return True

        class CheckDraft(Reviewer, Task):
            dependencies = Draft
            reviews_own_changes = "yes"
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
