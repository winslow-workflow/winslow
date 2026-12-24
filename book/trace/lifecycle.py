"""Run the two tasks of the story through the real runner, in each combination of
the run options and the start state, and write the status ladders to flow.json.
CheckReport has only a check. WriteReport also has a run. The engine of the book
draws only these recorded paths.

Run it from the root of the repository: uv run python book/trace/lifecycle.py
"""

import json
import logging
import os
import tempfile
from contextlib import contextmanager
from importlib.metadata import version
from itertools import combinations
from pathlib import Path

from winslow.orchestrator import Orchestrator, OrchestratorConfig
from winslow.ui.icons import TASK_ICONS

HERE = Path(__file__).resolve().parent
OUTPUT = HERE.parent / "content" / "task-lifecycle" / "flow.json"
WORKFLOW = "lifecycle"
FLAGS = ("force_run", "force_success", "dry_run")
# "done": the report exists before the run, as if an earlier run wrote it.
WORLDS = ("empty", "done")
# The option of the workflow that makes each task eligible (see Lifecycle).
TASKS = {"WriteReport": [], "CheckReport": ["--check-only"]}


def flag_sets():
    return [list(c) for n in range(len(FLAGS) + 1) for c in combinations(FLAGS, n)]


def config_for(flags):
    options = [f"--{flag.replace('_', '-')}" for flag in flags]
    argv = ["run", "--mode", "headless", "--workflow", WORKFLOW, *options]
    return Orchestrator.get_base_parser().parse_args(argv, namespace=OrchestratorConfig())


@contextmanager
def world_of(state):
    """A fresh working directory that holds the report when the state is done."""
    start = Path.cwd()
    with tempfile.TemporaryDirectory() as folder:
        os.chdir(folder)
        try:
            if state == "done":
                Path("report.txt").write_text("sales: 42\n")
            yield Path(folder)
        finally:
            os.chdir(start)


def trace(workflow_class, task, flags, state):
    workflow_args = workflow_class.get_parser().parse_args(TASKS[task])
    with world_of(state) as folder:
        workflow = workflow_class(config_for(flags), workflow_args, root_dir=str(HERE))
        workflow.initialize_tasks()
        workflow.headless_run()
        report = (folder / "report.txt").exists()
    # The other task is ineligible. Its writes are left out.
    (traced,) = [t for t in workflow.tasks if type(t).__name__ == task]
    return {
        "task": task,
        "noop": traced.is_noop,
        "flags": flags,
        "world": state,
        "statuses": [status.name for key, status in workflow.store.writes if key == traced.identity_key],
        "report": report,
    }


def main():
    logging.disable(logging.CRITICAL)
    orchestrator = Orchestrator(config_for([]), directory=str(HERE))
    orchestrator.workflow_registry.collect_classes(str(HERE))
    workflow_class = orchestrator.workflow_registry[WORKFLOW]
    runs = [trace(workflow_class, task, flags, state) for task in TASKS for flags in flag_sets() for state in WORLDS]
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    # The status icons of the UIs give the colours of the statuses in the book.
    icons = {status.name: icon for status, icon in TASK_ICONS.items()}
    data = {"winslow": version("winslow"), "icons": icons, "runs": runs}
    OUTPUT.write_text(json.dumps(data, indent=2) + "\n")
    print(f"{OUTPUT}: {len(runs)} runs")


if __name__ == "__main__":
    main()
