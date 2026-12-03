"""`winslow show --reviews`: the review cycle of a workflow as JSON. The graph
comes from the declarations, each row of wakes is the answer of wakes(), and
the command writes nothing."""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from winslow import Orchestrator
from winslow.exceptions import MisconfigurationError
from winslow.orchestrator import OrchestratorConfig
from winslow.review import Edge, carried_from

from harness import workflow_repo

RECORDED = Path(__file__).parent / "review_graph.json"

WORKFLOW = """
from winslow import ConfigOption, Workflow


class Graph(Workflow):
    story = ConfigOption(required=True, help_text="The story to build.")
"""

TASKS = """
import logging
import subprocess
import sys

from pathlib import Path

from winslow import Constraint, Parameter, Producer, Reviewer, Task, fingerprint


class FetchSources(Task):
    def check(self):
        return True


class BriefAgreed(Constraint):
    def apply(self, task):
        return True


class WriteText(Producer, Task):
    section = Parameter(values=("050",))
    groups = "section-writer"
    agent_name = "section-writer-{section}"
    content_types = ("wording", "fact")
    dependencies = FetchSources
    checkability_constraints = [BriefAgreed]

    def is_eligible(self):
        # The build logs and prints. Both must stay off stdout.
        logging.getLogger("winslow").info("checking the eligibility of the text")
        print("a print of the workflow")
        subprocess.run([sys.executable, "-c", "print('a print of a subprocess')"])
        return True

    def check(self):
        return True

    def review_fingerprint(self):
        return fingerprint(Path("work") / f"text-{self.section}.md")


class CheckFacts(Reviewer, Task):
    section = Parameter(values=("050",))
    groups = "fact-checker"
    agent_name = "fact-checker-{section}"
    dependencies = WriteText
    content_types = "fact"
    max_reviews = 12
    checkability_constraints = [BriefAgreed]


class CheckLayout(Reviewer, Task):
    # It reviews only an untyped change.
    dependencies = WriteText
    content_types = ()


class EditStory(Reviewer, Task):
    # It reviews each change.
    dependencies = [WriteText, CheckFacts]
"""


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    _write(root / "workflows" / "graph" / "workflow.py", WORKFLOW)
    _write(root / "workflows" / "graph" / "tasks" / "texts.py", TASKS)
    with workflow_repo(root) as directory:
        monkeypatch.chdir(directory)
        yield Path(directory)


def show(directory, *argv):
    """Run `winslow show` in this process and return the orchestrator result."""
    config, unknown = Orchestrator.get_base_parser().parse_known_args(
        ["show", *argv], namespace=OrchestratorConfig()
    )
    return Orchestrator(config, directory=str(directory), unknown_args=unknown).start()


def built(directory):
    """Return the graph workflow, initialized as `winslow show --reviews`
    builds it."""
    config = Orchestrator.get_base_parser().parse_args(
        ["show", "--workflow", "graph"], namespace=OrchestratorConfig()
    )
    orchestrator = Orchestrator(config, directory=str(directory))
    orchestrator.workflow_registry.collect_classes(str(directory))
    workflow_kls = orchestrator.workflow_registry["graph"]
    args = workflow_kls.get_parser().parse_args(["--story", "genpei-war"])
    workflow = workflow_kls(config, args, root_dir=str(directory))
    workflow.initialize_tasks()
    return workflow


def graph_of(directory, capsys):
    show(directory, "--reviews", "--workflow", "graph", "--story", "genpei-war")
    return json.loads(capsys.readouterr().out)


def test_the_graph_matches_the_recorded_file(project, capsys):
    graph = graph_of(project, capsys)

    assert graph == json.loads(RECORDED.read_text())
    reviewers = {r["task"]: r["content_types"] for r in graph["reviewers"]}
    assert reviewers == {
        "check-facts": ["fact"],
        "check-layout": [],
        "edit-story": None,
    }


def test_each_row_of_wakes_is_the_answer_of_wakes(project, capsys):
    graph = graph_of(project, capsys)
    workflow = built(project)
    tasks = {task.identity_key: task for task in workflow.tasks}

    # A reviewer is in a row when a change of that type by another task does
    # not carry its review over (see carried_from, which reads wakes()).
    for producer in graph["producers"]:
        changes = {name: (name,) for name in producer["declares"]}
        assert set(producer["wakes"]) == {*changes, "untyped"}
        for name, row in producer["wakes"].items():
            types, accepted = (changes[name], True) if name in changes else ((), False)
            edge = Edge("another-task", 1, frozenset(types), "a", "b", accepted)
            asked = [
                key
                for key in producer["reviewers"]
                if "b"
                not in carried_from([edge], key, tasks[key].get_content_types(), "a")
            ]
            assert row == asked
    rows = graph["producers"][0]["wakes"]
    assert [len(rows[name]) for name in ("fact", "wording", "untyped")] == [2, 1, 3]


def test_reviews_need_one_workflow(project):
    with pytest.raises(MisconfigurationError, match="pass --workflow"):
        show(project, "--reviews")


def test_reviews_refuse_clear_cache(project):
    with pytest.raises(MisconfigurationError, match="remove --clear-cache"):
        show(project, "--reviews", "--workflow", "graph", "--clear-cache")


def _tree(root):
    """Return {path: bytes} of each file under root, without the bytecode."""
    return {
        path: path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def test_the_cli_writes_nothing_and_prints_json_alone(project):
    workflow = built(project)
    (project / "work").mkdir()
    (project / "work" / "text-050.md").write_text("the text")
    for reviewer in workflow.tasks:
        if hasattr(reviewer, "write_review"):
            reviewer.write_review({}, reviewer.get_fingerprints())
    (project / ".winslow" / "local" / "state").mkdir(parents=True, exist_ok=True)
    reviews = project / ".winslow" / "local" / "reviews"
    assert len(list(reviews.rglob("*.yaml"))) == 3
    before = _tree(project)

    result = subprocess.run(
        [sys.executable, "-m", "winslow.cli", "show", "--reviews"]
        + ["--workflow", "graph", "--story", "genpei-war"],
        cwd=project,
        capture_output=True,
        text=True,
        env={**os.environ, "WINSLOW_ENV": "local"},
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == json.loads(RECORDED.read_text())
    assert "checking the eligibility of the text" in result.stderr
    assert "a print of the workflow" in result.stderr
    assert "a print of a subprocess" in result.stderr
    assert _tree(project) == before
