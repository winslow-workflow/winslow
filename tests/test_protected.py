"""@protected masks a value in every view, and the task reads the real one."""

import json
from argparse import Namespace
from dataclasses import asdict
from functools import cached_property

import pytest

from winslow import Task, protected, transient_property
from winslow.cache import WorkflowCache, entry
from winslow.cache.recording import CacheReadRecorder
from winslow.decorators import NOT_MATERIALIZED, snapshot_transients
from winslow.exceptions import MisconfigurationError
from winslow.model import CacheInfo, CacheValueView, TaskInfo
from winslow.protection import MASKED, protected_names

SECRET = "FAKE-SECRET"


class Publish(Task):
    calls = []

    @protected
    @property
    def headers(self):
        self.calls.append("headers")
        return {"Authorization": SECRET}

    @property
    @protected
    def inner_headers(self):
        return SECRET

    @protected
    @cached_property
    def session_token(self):
        return SECRET

    @protected
    @transient_property
    def lease(self):
        return SECRET

    @property
    def region(self):
        return "emea"

    def run(self):
        pass


class OverridesGetter(Publish):
    @property
    def headers(self):
        return SECRET


class OverridesValue(Publish):
    headers = SECRET


def attributes(info):
    return {row[-2]: row[-1] for _, _, rows in info.attributes for row in rows}


def test_the_task_reads_the_real_value():
    task = Publish(workflow_config=None)

    assert task.headers == {"Authorization": SECRET}
    assert (task.inner_headers, task.session_token) == (SECRET, SECRET)


@pytest.mark.parametrize("task_class", [Publish, OverridesGetter, OverridesValue])
@pytest.mark.parametrize("evaluate", [False, True])
def test_a_task_view_masks_a_protected_value(task_class, evaluate):
    task = task_class(workflow_config=None)
    task.session_token
    Publish.calls.clear()

    info = TaskInfo.from_task(task, full=True, evaluate=evaluate)

    shown = attributes(info)
    assert shown["headers"] == shown["inner_headers"] == MASKED
    assert shown["session_token"] == MASKED
    assert SECRET not in json.dumps(shown)
    assert Publish.calls == []
    if evaluate:
        assert shown["region"] == "emea"


def test_a_transient_snapshot_masks_a_protected_value():
    task = Publish(workflow_config=None)

    assert snapshot_transients(task, {"lease": SECRET}) == {"lease": MASKED}
    assert snapshot_transients(task, {}) == {"lease": NOT_MATERIALIZED}


def test_every_cache_view_masks_a_protected_entry():
    class Tokens(WorkflowCache):
        @protected
        @entry(display_style=str)
        def access(self):
            return SECRET

    cache = Tokens(Namespace())
    assert cache.access == SECRET
    recorder = CacheReadRecorder()
    recorder.record(cache, "access", cache.peek("access"))
    (snapshot,) = recorder.sweep()

    views = [
        snapshot,
        CacheInfo.from_cache(cache),
        CacheValueView.from_entry(cache, "access"),
    ]
    assert all(MASKED in str(asdict(view)) for view in views)
    assert all(SECRET not in str(asdict(view)) for view in views)


def test_a_member_with_no_function_is_refused():
    with pytest.raises(MisconfigurationError, match="cannot protect a str"):
        protected("value")


@pytest.mark.parametrize(
    "wrapper",
    [property, cached_property, transient_property, entry, entry(ttl=60)],
    ids=["property", "cached_property", "transient_property", "entry", "entry_options"],
)
@pytest.mark.parametrize("protected_on_top", [True, False], ids=["top", "bottom"])
def test_the_decorator_order_does_not_matter(wrapper, protected_on_top):
    def value(self):
        return SECRET

    member = (
        protected(wrapper(value)) if protected_on_top else wrapper(protected(value))
    )

    assert protected_names(type("Owner", (), {"value": member})) == {"value"}


def test_an_undecorated_member_is_not_protected():
    assert "region" not in protected_names(Publish)
