"""Resolve the dependency graphs of the story "How dependencies resolve" with the
real graph, run the delivery workflow with the real headless runner, and write
both to graph.json. Each case keeps the output of the real CLI,
`winslow show --initialize --with-deps`, and the lookup tables of its task
registry. Each run keeps the status writes of the runner in order, with the
reason of each block, and the log lines of the runner.

Run it from the root of the repository: uv run python book/trace/dependencies.py
"""

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from importlib.metadata import version
from itertools import combinations
from pathlib import Path

from winslow.orchestrator import Orchestrator, OrchestratorConfig
from winslow.runner.base import BaseRunner
from winslow.task import Task
from winslow.ui.icons import TASK_ICONS

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
EXAMPLES = ROOT / "examples"
OUTPUT = HERE.parent / "content" / "dependencies" / "graph.json"
# id, the directory of the workflows, the workflow, its options
CASES = (
    ("delivery", EXAMPLES, "delivery", []),
    ("delivery-legacy", EXAMPLES, "delivery", ["--legacy"]),
    ("release", HERE, "release", []),
    ("cycle", HERE, "cycle", []),
    ("stale-name", HERE, "stale-name", []),
)
# The variations of a headless run of delivery. With "fails", the run of one task raises an error.
RUN_OPTIONS = ("legacy", "fails", "filter")
FAILING_TASK = "ingest-payments"
FAILURE = "the payments API timed out"
FILTER = "transform"
# The sources of TaskRegistry.get_registration_context, in its order.
LOOKUPS = ("name", "class name", "group")
# A line of the CLI output: "<date> <time> UTC - INFO - <text>".
LOG_PREFIX = re.compile(r"^\S+ \S+ UTC - \w+ - ")
OUTPUT_LINE = re.compile(r"^(\t*\d+\. |\t+Dependencies:|Error: )")
# The eligibility pass of a run writes these statuses before the first task starts.
ELIGIBILITY = {"INITIALIZED", "CHECKING_ELIGIBILITY", "READY_TO_PROCESS", "SKIPPED"}


def cli_output(directory, workflow, options):
    """The lines that the real CLI prints for the workflow, without the log prefix."""
    winslow = Path(sys.executable).with_name("winslow")
    argv = [str(winslow), "show", "--initialize", "--workflow", workflow, "--with-deps", *options]
    done = subprocess.run(argv, cwd=directory, capture_output=True, text=True)
    lines = [LOG_PREFIX.sub("", line) for line in (done.stdout + done.stderr).splitlines()]
    return [line.replace(f"{ROOT}/", "") for line in lines if OUTPUT_LINE.match(line)]


def declaration(entry, owner, registry):
    """One entry of a dependencies attribute: its form and the task names it matches."""
    if isinstance(entry, type) and issubclass(entry, Task):
        return {"text": entry.__name__, "forms": ["class"], "matches": [entry.get_name()]}
    if entry.lower() == "self":
        return {"text": entry, "forms": ["self"], "matches": [owner.get_name()]}
    sources = [source for source, _, _ in registry.get_registration_context()]
    forms = [form for form, source in zip(LOOKUPS, sources) if entry in source]
    matches = sorted(kls.get_name() for kls in registry.filter_by_string(entry))
    return {"text": entry, "forms": forms, "matches": matches}


def tables(registry):
    """The lookup tables of the registry: each key with the task names that it holds."""
    def names(value):
        classes = value if isinstance(value, (set, frozenset, list, tuple)) else [value]
        return sorted(kls.get_name() for kls in classes)

    sources = [source for source, _, _ in registry.get_registration_context()]
    return {
        form: [[key, names(value)] for key, value in sorted(source.items())]
        for form, source in zip(LOOKUPS, sources)
    }


def class_info(kls, registry):
    return {
        "name": kls.get_name(),
        "class": kls.__name__,
        "base": kls.__bases__[0].__name__,
        "groups": sorted(kls.get_groups()),
        "declared": [declaration(entry, kls, registry) for entry in kls._get_dependency_context()],
        "premier": kls.is_premier,
        "terminal": kls.is_terminal,
    }


def task_info(task, order, steps, registry):
    """A resolved task: its declarations, the dependencies that the graph kept and
    the candidates that it dropped, with the reason. step is the position of its
    execution order among the groups of a run (see HeadlessRunner._priority_groups)."""
    info = class_info(type(task), registry)
    deps = [str(dep) for dep in task.dependent_tasks]
    matched = {name for entry in info["declared"] for name in entry["matches"]}
    candidates = [t for t in order if t.get_name() in matched and str(t) not in deps]
    dropped = [
        {"name": str(t), "reason": "ineligible" if not t._check_eligibility() else "depends_on"}
        for t in candidates
    ]
    return {
        **info,
        "eligible": task._check_eligibility(),
        "priority": task.priority,
        "step": steps.index(task.execution_order),
        "index": order.index(task) + 1,
        "deps": deps,
        "dropped": dropped,
    }


def workflow_for(directory, workflow_name, argv, options):
    config = Orchestrator.get_base_parser().parse_args(
        ["run", "--mode", "headless", "--workflow", workflow_name, *argv], namespace=OrchestratorConfig()
    )
    orchestrator = Orchestrator(config, directory=str(directory), unknown_args=options)
    orchestrator.workflow_registry.collect_classes(str(directory))
    # The workflow options are parsed as a headless run parses them.
    workflow_class = orchestrator.workflow_registry[workflow_name]
    return workflow_class(config, orchestrator._parse_workflow_args(workflow_class), root_dir=str(directory))


def resolve(directory, workflow_name, options):
    workflow = workflow_for(directory, workflow_name, [], options)
    try:
        workflow.initialize_tasks()
    except Exception as error:
        classes = [class_info(kls, workflow.registry) for kls in workflow.registry.classes]
        names = {c["class"]: c["name"] for c in classes}
        cycle = [names.get(n, n) for n in re.findall(r"< (\S+) >", str(error))]
        failure = {"type": type(error).__name__, "message": str(error), "cycle": cycle}
        return {"tables": tables(workflow.registry), "tasks": classes, "error": failure}
    order = list(workflow.tasks)
    steps = sorted({t.execution_order for t in order})
    return {
        "tables": tables(workflow.registry),
        "tasks": [task_info(t, order, steps, workflow.registry) for t in order],
        "error": None,
    }


class Recorder(logging.Handler):
    """Keeps the log lines of the runner, except the line of each status write. at
    is the number of status writes before the line."""

    def __init__(self, writes):
        super().__init__(logging.INFO)
        self.writes = writes
        self.lines = []

    def emit(self, record):
        message = record.getMessage()
        if record.name == "winslow" and " updated to " not in message:
            self.lines.append({"at": len(self.writes), "text": message})


@contextmanager
def recording():
    """Record each status write of the runner with its reason, and the log lines of the runner."""
    writes, set_status = [], BaseRunner.set_status
    recorder = Recorder(writes)

    def record(runner, task, status, batch_uuid, *args, message="", **kwargs):
        writes.append({"task": str(task), "status": status.name, "message": message})
        return set_status(runner, task, status, batch_uuid, *args, message=message, **kwargs)

    logger = logging.getLogger("winslow")
    saved = logger.handlers, logger.level, logger.propagate
    BaseRunner.set_status = record
    logger.handlers, logger.level, logger.propagate = [recorder], logging.INFO, False
    try:
        yield writes, recorder.lines
    finally:
        BaseRunner.set_status = set_status
        logger.handlers, logger.level, logger.propagate = saved


@contextmanager
def fresh_folder():
    start = Path.cwd()
    with tempfile.TemporaryDirectory() as folder:
        os.chdir(folder)
        try:
            yield
        finally:
            os.chdir(start)


def raise_failure(self):
    raise RuntimeError(FAILURE)


def run(chosen):
    """One headless run of delivery from an empty state folder."""
    options = ["--legacy"] if "legacy" in chosen else []
    argv = ["--filter", FILTER] if "filter" in chosen else []
    workflow = workflow_for(EXAMPLES, "delivery", argv, options)
    with fresh_folder(), recording() as (writes, lines):
        workflow.initialize_tasks()
        names = [str(t) for t in workflow.tasks]
        batch = [str(t) for t in workflow.get_filtered_tasks()]
        failing = [type(t) for t in workflow.tasks if "fails" in chosen and str(t) == FAILING_TASK]
        for kls in failing:
            kls.run = raise_failure
        try:
            workflow.headless_run()
        finally:
            for kls in failing:
                del kls.run
    start = next(i for i, w in enumerate(writes) if w["status"] not in ELIGIBILITY)
    final = {name: next((w["status"] for w in reversed(writes) if w["task"] == name), "INITIALIZED") for name in names}
    return {
        "id": "+".join(chosen) or "plain",
        "case": "delivery-legacy" if "legacy" in chosen else "delivery",
        "argv": [*options, *argv],
        "batch": batch,
        "fails": FAILING_TASK if "fails" in chosen else None,
        "failure": FAILURE if "fails" in chosen else None,
        "writes": writes,
        "start": start,
        "final": final,
        "log": lines,
    }


def main():
    logging.getLogger().setLevel(logging.CRITICAL)
    cases = [
        {"id": case, "workflow": name, "options": options, **resolve(directory, name, options),
         "cli": cli_output(directory, name, options)}
        for case, directory, name, options in CASES
    ]
    chosen = [list(c) for n in range(len(RUN_OPTIONS) + 1) for c in combinations(RUN_OPTIONS, n)]
    runs = [run(c) for c in chosen]
    icons = {status.name: icon for status, icon in TASK_ICONS.items()}
    data = {"winslow": version("winslow"), "icons": icons, "cases": cases, "runs": runs}
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(data, indent=2) + "\n")
    print(f"{OUTPUT}: {len(cases)} cases, {len(runs)} runs")


if __name__ == "__main__":
    main()
