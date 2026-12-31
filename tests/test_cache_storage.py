import json
import logging
import time

from argparse import Namespace

import pytest

from winslow.cache import (
    CACHE_LOGGER_NAME,
    BaseStorage,
    ComposedStorage,
    EntryState,
    ErrorOrigin,
    GlobalCache,
    JsonFileStorage,
    MemoryStorage,
    StorageRecord,
    WorkflowCache,
    compose,
    entry,
)
from winslow.exceptions import (
    MisconfigurationError,
    SerializationError,
    StorageError,
)


@pytest.fixture
def tmp_json_storage(tmp_path):
    class TmpJsonStorage(JsonFileStorage):
        base_directory = tmp_path

    return TmpJsonStorage


def load_pairs():
    return (("a", 1), ("b", 2))


def load_oslo():
    return {"oslo": 1}


def load_a():
    return {"a": 1}


def load_names():
    return ("a", "b")


def load_never():
    return {"never": True}


def load_one():
    return 1


def load_seven():
    return 7


def build_cache(storage, loader, loads=None):
    """One cache class with one entry, on the given storage. `loads` records
    the loader calls. The namespace is the stamp a real workflow provides."""

    class Built(WorkflowCache):
        name = "built"
        storage_class = storage

        @entry
        def values(self):
            if loads is not None:
                loads.append("values")
            return loader()

    return Built(Namespace(cache_namespace="wf-00000000"))


def test_json_write_normalizes_from_the_first_read(tmp_json_storage):
    cache = build_cache(tmp_json_storage, load_pairs)
    # The JSON round trip is served immediately, never only after a restart.
    assert cache.values == [["a", 1], ["b", 2]]


def test_json_layout_and_warm_start(tmp_path, tmp_json_storage):
    loads = []
    first = build_cache(tmp_json_storage, load_oslo, loads)
    assert first.values == {"oslo": 1}

    payload = json.loads(
        (tmp_path / "workflows" / "wf-00000000" / "built" / "values.json").read_text()
    )
    assert payload["value"] == {"oslo": 1}

    # A fresh instance reads the file: the loader does not run again.
    second = build_cache(tmp_json_storage, load_oslo, loads)
    assert second.values == {"oslo": 1}
    assert loads == ["values"]


def test_json_rejects_a_non_serializable_value(tmp_json_storage):
    cache = build_cache(tmp_json_storage, object)
    with pytest.raises(SerializationError, match="'built', entry 'values'"):
        cache.values


def test_a_corrupt_file_reads_as_cold(tmp_path, tmp_json_storage):
    loads = []
    build_cache(tmp_json_storage, load_a, loads).values
    (tmp_path / "workflows" / "wf-00000000" / "built" / "values.json").write_text(
        "not json"
    )

    assert build_cache(tmp_json_storage, load_a, loads).values == {"a": 1}
    assert loads == ["values", "values"]


def test_compose_promotes_and_serves_from_memory(tmp_path, tmp_json_storage):
    loads = []
    storage = compose(MemoryStorage, tmp_json_storage)

    writer = build_cache(storage, load_a, loads)
    assert writer.values == {"a": 1}  # computes, write-through to both tiers

    reader = build_cache(storage, load_a, loads)
    assert reader.values == {"a": 1}  # file hit, promoted into memory

    (tmp_path / "workflows" / "wf-00000000" / "built" / "values.json").unlink()
    assert reader.values == {"a": 1}  # the memory tier serves alone

    assert loads == ["values"]


def test_promotion_keeps_the_write_time(tmp_path, tmp_json_storage):
    directory = tmp_path / "workflows" / "wf-00000000" / "built"
    directory.mkdir(parents=True)
    (directory / "values.json").write_text(
        json.dumps({"written_at": 123.0, "value": {"a": 1}})
    )

    cache = build_cache(compose(MemoryStorage, tmp_json_storage), load_a)
    assert cache.values == {"a": 1}

    memory_tier = cache._storage._tiers[0]
    assert memory_tier.read("values").written_at == 123.0


def test_compose_writes_the_normalized_value_into_every_tier(tmp_json_storage):
    cache = build_cache(compose(MemoryStorage, tmp_json_storage), load_names)
    assert cache.values == ["a", "b"]
    # Bottom-up write: the memory tier holds the JSON round trip too.
    assert cache._storage._tiers[0].read("values").value == ["a", "b"]


def test_invalidate_clears_every_writable_tier(tmp_path, tmp_json_storage):
    loads = []
    cache = build_cache(compose(MemoryStorage, tmp_json_storage), load_a, loads)
    cache.values

    cache.invalidate("values")

    assert not (
        tmp_path / "workflows" / "wf-00000000" / "built" / "values.json"
    ).exists()
    assert cache.values == {"a": 1}
    assert loads == ["values", "values"]


def test_a_read_only_tier_is_skipped_by_write_and_delete():
    class SourceStorage(BaseStorage):
        """A backoff source with only a read: calling write or delete would
        raise NotImplementedError, so a skip is proven by the absence of an
        error."""

        read_only = True

        def __init__(self, cache_name, namespace):
            super().__init__(cache_name, namespace)
            self.reads = 0

        def read(self, key):
            self.reads += 1
            return StorageRecord(value={"seed": True}, written_at=time.time())

    cache = build_cache(compose(MemoryStorage, SourceStorage), load_never)

    assert cache.values == {"seed": True}  # served by the source, not the loader
    cache.invalidate("values")  # clears the memory tier only
    assert cache.values == {"seed": True}  # re-read through the source

    source = cache._storage._tiers[1]
    assert source.reads == 2


def test_same_named_caches_keep_separate_files(tmp_path, tmp_json_storage):
    """The scope namespace keeps same-named caches apart, and the workflows/
    segment keeps even a workflow named "global" out of the global scope."""

    class GlobalStations(GlobalCache):
        name = "stations"
        storage_class = tmp_json_storage

        @entry
        def values(self):
            return "process"

    class WorkflowStations(WorkflowCache):
        name = "stations"
        storage_class = tmp_json_storage

        @entry
        def values(self):
            return self.workflow_config.cache_namespace

    assert GlobalStations(Namespace()).values == "process"
    etl = WorkflowStations(Namespace(cache_namespace="etl-1a2b3c4d"))
    assert etl.values == "etl-1a2b3c4d"
    assert WorkflowStations(Namespace(cache_namespace="global")).values == "global"

    layout = sorted(
        p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.json")
    )
    assert layout == [
        "global/stations/values.json",
        "workflows/etl-1a2b3c4d/stations/values.json",
        "workflows/global/stations/values.json",
    ]


def test_compose_validates_its_tiers():
    with pytest.raises(MisconfigurationError, match="at least one"):
        compose()
    assert compose(MemoryStorage) is MemoryStorage
    # A real class, never a partial: a partial as a class attribute binds the
    # instance on Python 3.14 and corrupts the constructor call.
    assert issubclass(compose(MemoryStorage, JsonFileStorage), ComposedStorage)


def test_builtin_backends_share_the_base_contract():
    """BaseStorage states the seam: the built-ins subclass it, and it carries
    the constructor and the read_only default."""
    for kls in (MemoryStorage, JsonFileStorage, ComposedStorage):
        assert issubclass(kls, BaseStorage)
    backend = MemoryStorage("built", "wf-00000000")
    assert (backend.cache_name, backend.namespace) == ("built", "wf-00000000")
    assert backend.read_only is False


def test_file_storage_rejects_a_path_escaping_namespace(tmp_json_storage):
    """The storage validates its own path components: a forged stamp must not
    write or delete outside the cache root."""
    for namespace in ("../../outside", "/abs", "a\\b", "workflows//x", ".."):
        with pytest.raises(MisconfigurationError, match="illegal storage path"):
            tmp_json_storage("stations", namespace)
    # The two framework shapes pass.
    tmp_json_storage("stations", "global")
    tmp_json_storage("stations", "workflows/etl-eu-3f9a1c2b")


class FailingStorage(MemoryStorage):
    """A backend with a lost connection: every operation raises."""

    def read(self, key):
        raise ConnectionError("backend down")

    def write(self, key, record):
        raise ConnectionError("backend down")

    def delete(self, key):
        raise ConnectionError("backend down")


class FailingDeleteStorage(MemoryStorage):
    """A backend that stores and serves, but cannot delete."""

    def delete(self, key):
        raise ConnectionError("backend down")


def test_a_failing_storage_is_loud():
    """The read paths never contain a storage error: a read and a peek raise
    the backend's own exception. A failing drop quarantines instead."""
    cache = build_cache(FailingStorage, load_one)
    with pytest.raises(ConnectionError, match="backend down"):
        cache.values
    with pytest.raises(ConnectionError, match="backend down"):
        cache.peek("values")
    cache.invalidate("values")  # contained: the entry is quarantined
    with pytest.raises(ConnectionError, match="backend down"):
        cache.values  # the backend is still down, so the read stays loud


def test_a_failed_drop_quarantines_and_a_recompute_heals(
    tmp_path, tmp_json_storage, caplog
):
    loads = []
    cache = build_cache(
        compose(FailingDeleteStorage, tmp_json_storage), load_seven, loads
    )
    assert cache.values == 7
    path = tmp_path / "workflows" / "wf-00000000" / "built" / "values.json"
    assert path.exists()

    with caplog.at_level(logging.ERROR, logger=CACHE_LOGGER_NAME):
        cache.invalidate("values")

    # The file tier deleted; the failing tier logged with the traceback.
    assert not path.exists()
    (record,) = [r for r in caplog.records if "the drop of 'values'" in r.message]
    assert record.exc_info[0] is StorageError

    # The kept record is quarantined, never served: it stays observable with
    # its error context, and the next read recomputes.
    (info,) = cache.inspect()
    assert info.state is EntryState.ERRORED
    assert info.error.origin is ErrorOrigin.DELETE
    assert info.error.tier == "FailingDeleteStorage"
    # The context names the tier's exception type, not only its text.
    assert "ConnectionError: backend down" in info.error.message
    assert cache.peek("values").value == 7
    assert cache.values == 7
    assert loads == ["values", "values"]

    # The write overwrote every writable tier: the entry healed.
    (info,) = cache.inspect()
    assert info.state is EntryState.WARM
    assert info.error is None


def test_a_failing_tier_read_propagates_from_compose():
    """Compose adds no read containment: the first raising tier is loud, so a
    healthy lower tier never papers over a broken upper one."""
    cache = build_cache(compose(FailingStorage, MemoryStorage), load_one)
    with pytest.raises(ConnectionError, match="backend down"):
        cache.values
