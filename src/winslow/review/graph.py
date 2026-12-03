"""The review cycle of a workflow as JSON data: the producers, the reviewers
in pipeline order, their content types, and the reviewers that each type of
change wakes (see docs/review-graph.md).

The graph comes from the declarations of the tasks. It reads no review file
and calls no hook of the reviews."""

import math

from winslow.util import safe_repr

from .mixins import Producer, Reviewer
from .state import Edge, wakes

SCHEMA_VERSION = 1

# The key of the row of wakes for an untyped change.
UNTYPED = "untyped"


def json_value(value):
    """Return the value as JSON data. A list or a tuple keeps its items. A
    float that is not finite, and a value of another type, become the safe
    repr of the value."""
    if isinstance(value, float) and not math.isfinite(value):
        return safe_repr(value)
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    return safe_repr(value)


def review_graph(workflow, values):
    """Return the review graph of the initialized workflow as a dict of JSON
    data. values is the dict of the workflow options. Only the eligible tasks
    count, as in link_reviews."""
    tasks = [task for task in workflow.tasks if task._check_eligibility()]
    producers = [t for t in tasks if isinstance(t, Producer)]
    keys = {task.identity_key for task in producers}
    return {
        "schema_version": SCHEMA_VERSION,
        "workflow": workflow.get_name(),
        "values": {name: json_value(value) for name, value in values.items()},
        "producers": [_producer(task) for task in producers],
        "reviewers": [
            _reviewer(task, keys) for task in tasks if isinstance(task, Reviewer)
        ],
    }


def wakes_by_type(producer):
    """Return {type: reviewer keys} for each declared type of the producer,
    and the row UNTYPED. Each row holds the reviewers in pipeline order that
    review.state.wakes() wakes for a change of that type. The change has no
    author, so no reviewer is left out as its author."""
    changes = {
        name: _change(frozenset((name,)), accepted=True)
        for name in sorted(producer.get_content_types())
    }
    # wakes() treats a refused edge as an untyped change.
    changes[UNTYPED] = _change(frozenset(), accepted=False)
    return {
        name: [
            reviewer.identity_key
            for reviewer in producer.reviewers
            if wakes(edge, reviewer.identity_key, reviewer.get_content_types())
        ]
        for name, edge in changes.items()
    }


def _change(types, accepted):
    return Edge(author="", round=0, types=types, before="", after="", accepted=accepted)


def _task(task):
    return {
        "key": task.identity_key,
        "task": task.instance_name,
        "groups": sorted(task.get_groups()),
        "agent_name": task.get_agent_name(),
        "parameters": {
            name: json_value(value) for name, value in task._parameters_dict.items()
        },
    }


def _producer(task):
    return {
        **_task(task),
        "declares": sorted(task.get_content_types()),
        "waits_for": _waits_for(task),
        "constraints": _constraints(task),
        "reviewers": [reviewer.identity_key for reviewer in task.reviewers],
        "wakes": wakes_by_type(task),
    }


def _reviewer(task, producer_keys):
    """Return the entry of the reviewer. reviewed holds only the producers in
    producer_keys, the producers of the graph."""
    content_types = task.get_content_types()
    return {
        **_task(task),
        "content_types": None if content_types is None else sorted(content_types),
        "max_reviews": task.get_max_reviews(),
        "reviewed": [
            producer.identity_key
            for producer in task.reviewed_tasks
            if producer.identity_key in producer_keys
        ],
        "waits_for": _waits_for(task),
        "constraints": _constraints(task),
    }


def _waits_for(task):
    """Return the keys of the direct dependencies in pipeline order, without
    the premier and the terminal tasks, as in TaskInfo.dependencies."""
    return [
        dep.identity_key
        for dep in task.dependent_tasks
        if not (dep.is_premier or dep.is_terminal)
    ]


def _constraints(task):
    """Return {list name: constraint class names} of each list of the task
    that is not empty, for example {"checkability": ["BriefAgreed"]}."""
    return {
        ctype.name.lower(): [type(constraint).__name__ for constraint in constraints]
        for ctype, constraints in task._constraint_instances.items()
        if constraints
    }
