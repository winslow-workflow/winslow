"""A task names the agent that does its work: agent_name, with {parameter}
placeholders that take the values of the parameters of each instance. A
placeholder that names no parameter stops the workflow at startup."""

import textwrap

import pytest

from winslow.client.local import LocalSessionClient
from winslow.constants import Mode
from winslow.exceptions import MisconfigurationError
from winslow.session import Session

from harness import build_workflow, workflow_repo

TASKS = """
from winslow import Parameter, Task


class Check(Task):
    def check(self):
        return True


class WriteChapter(Check):
    chapter = Parameter(values=("1", "2"))
    agent_name = "chapter-writer-{chapter}"


class Translate(Check):
    pair = Parameter.from_tuple([("en", "fr"), ("en", "de")], names=("source", "target"))
    agent_name = "translator-{source}-{target}"


class Illustrate(Check):
    # One agent for every chapter.
    chapter = Parameter(values=("1", "2"))
    agent_name = "illustrator"


class Publish(Check):
    pass
"""

BROKEN = {
    "unknown": """
        class Draft(Check):
            chapter = Parameter(values=("1",))
            agent_name = "writer-{part}"
    """,
    "positional": """
        class Draft(Check):
            agent_name = "writer-{}"
    """,
    "attribute": """
        class Draft(Check):
            chapter = Parameter(values=("1",))
            agent_name = "writer-{chapter.title}"
    """,
    "unbalanced": """
        class Draft(Check):
            agent_name = "writer-{chapter"
    """,
    "not_a_string": """
        class Draft(Check):
            agent_name = 7
    """,
}

PREAMBLE = """
from winslow import Parameter, Task


class Check(Task):
    def check(self):
        return True
"""


def _write(path, source):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source))


def _workflow_source(name):
    return f"""
    from winslow import Workflow

    class {name.title().replace("_", "")}(Workflow):
        pass
    """


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    _write(root / "workflows" / "agents" / "workflow.py", _workflow_source("agents"))
    _write(root / "workflows" / "agents" / "tasks" / "tasks.py", TASKS)
    for name, tasks in BROKEN.items():
        _write(root / "workflows" / name / "workflow.py", _workflow_source(name))
        _write(
            root / "workflows" / name / "tasks" / "tasks.py",
            PREAMBLE + textwrap.dedent(tasks),
        )
    with workflow_repo(root) as directory:
        yield directory


def agent_names(workflow):
    return {str(task): task.get_agent_name() for task in workflow.tasks}


def test_a_placeholder_takes_the_value_of_its_parameter(project):
    names = agent_names(build_workflow(project, "agents", Mode.TUI))

    assert names["write-chapter (1)"] == "chapter-writer-1"
    assert names["write-chapter (2)"] == "chapter-writer-2"


def test_the_parts_of_a_compound_parameter_are_placeholders(project):
    names = agent_names(build_workflow(project, "agents", Mode.TUI))

    assert names["translate (en, fr)"] == "translator-en-fr"
    assert names["translate (en, de)"] == "translator-en-de"


def test_a_name_without_placeholders_is_one_agent_for_every_instance(project):
    names = agent_names(build_workflow(project, "agents", Mode.TUI))

    assert names["illustrate (1)"] == names["illustrate (2)"] == "illustrator"
    assert names["publish"] is None


def test_the_roster_serves_the_agent_name(project):
    workflow = build_workflow(project, "agents", Mode.TUI)
    session = Session(workflow)
    workflow.check_pipeline_eligibility()

    roster = {
        info.label: info.agent_name for info in LocalSessionClient(session).roster()
    }

    assert roster["write-chapter (1)"] == "chapter-writer-1"
    assert roster["publish"] is None


@pytest.mark.parametrize(
    "workflow, named",
    [
        (
            "unknown",
            r"Draft: agent_name 'writer-\{part\}' has the placeholders \['part'\]",
        ),
        ("positional", r"has a placeholder that is not a parameter name"),
        ("attribute", r"has a placeholder that is not a parameter name"),
        ("unbalanced", r"is not a valid template"),
        ("not-a-string", r"Draft: agent_name 7 is not a string"),
    ],
)
def test_an_agent_name_that_does_not_map_stops_the_workflow(project, workflow, named):
    with pytest.raises(MisconfigurationError, match=named):
        build_workflow(project, workflow, Mode.TUI)


def test_the_error_lists_the_parameters_to_use(project):
    with pytest.raises(
        MisconfigurationError, match=r"use its parameters \['chapter'\]"
    ):
        build_workflow(project, "unknown", Mode.TUI)


def session_client(project):
    workflow = build_workflow(project, "agents", Mode.TUI)
    session = Session(workflow)
    workflow.check_pipeline_eligibility()
    return workflow, LocalSessionClient(session)


def labels(workflow, keys):
    by_key = {task.identity_key: str(task) for task in workflow.tasks}
    return sorted(by_key[key] for key in keys)


def test_the_agent_filter_selects_tasks_by_agent_name(project):
    workflow, client = session_client(project)

    assert labels(workflow, client.apply_filter("!a chapter-writer")) == [
        "write-chapter (1)",
        "write-chapter (2)",
    ]
    assert labels(workflow, client.apply_filter("!agent chapter-writer-2")) == [
        "write-chapter (2)"
    ]
    assert labels(workflow, client.apply_filter("!a TRANSLATOR-EN-FR")) == [
        "translate (en, fr)"
    ]


def test_a_negated_agent_filter_keeps_the_tasks_without_an_agent(project):
    workflow, client = session_client(project)

    selected = labels(workflow, client.apply_filter("!a ~writer"))

    assert "publish" in selected
    assert not any(label.startswith("write-chapter") for label in selected)


def test_the_history_search_accepts_the_agent_filter(project):
    workflow, client = session_client(project)
    tasks = {str(task): task for task in workflow.tasks}
    ack = client.check_tasks(
        keys=(tasks["write-chapter (1)"].identity_key, tasks["publish"].identity_key)
    )
    workflow.runner.get_batch(ack.batch_uuid).wait()

    keys = client.apply_filter("!a chapter-writer", scope="history")

    assert keys == (tasks["write-chapter (1)"].identity_key,)
