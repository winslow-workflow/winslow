import pytest

from winslow.conf import settings
from winslow.constants import Mode
from winslow.orchestrator import OrchestratorConfig
from winslow.review import files as review_files
from winslow.review import mixins as review_mixins
from winslow.state import FileStateStore

from harness import E2E_REPO, build_workflow, workflow_repo


@pytest.fixture(autouse=True)
def isolated_state_dir(tmp_path, monkeypatch):
    """Point every state read and write at a per-test directory. The app
    otherwise reads and mutates the real state dir under the CWD."""
    monkeypatch.setattr(settings, "STATE_DIR", str(tmp_path / "state"))


@pytest.fixture(autouse=True)
def no_hub(monkeypatch):
    """Drop the hub of the person, so no test publishes to it."""
    for name in ("PATH", "KEY_ID", "SECRET"):
        monkeypatch.delenv(f"WINSLOW_HUB_{name}", raising=False)


@pytest.fixture(autouse=True)
def no_state_write_retries(monkeypatch):
    """Drop a failed state write at once. A test that fails a write on purpose
    otherwise waits the retry delays of a deployment."""
    monkeypatch.setattr(settings, "STATE_WRITE_RETRY_DELAYS", ())


@pytest.fixture(autouse=True)
def fresh_review_caches(monkeypatch):
    """Start each test with empty review caches. They live for the process,
    and the tests share identity keys and fingerprints."""
    monkeypatch.setattr(review_files, "_INDEX", {})
    monkeypatch.setattr(review_files, "_WARNED", set())
    monkeypatch.setattr(review_mixins, "_ACCEPTED", {})
    monkeypatch.setattr(review_mixins, "_ACCEPTED_LOCKS", {})


@pytest.fixture
def state_store(tmp_path):
    class TmpStateStore(FileStateStore):
        base_directory = tmp_path / "state"

    return TmpStateStore(OrchestratorConfig())


@pytest.fixture(scope="session")
def e2e_repo():
    with workflow_repo(E2E_REPO) as directory:
        yield directory


@pytest.fixture(params=[Mode.HEADLESS, Mode.TUI], ids=["headless", "interactive"])
def mode(request):
    return request.param


@pytest.fixture
def workflow(e2e_repo, mode):
    return build_workflow(e2e_repo, "my-workflow", mode)


@pytest.fixture
def params_workflow(e2e_repo, mode):
    return build_workflow(e2e_repo, "my-params", mode)


@pytest.fixture
def constraints_workflow(e2e_repo, mode):
    return build_workflow(e2e_repo, "my-constraints", mode)
