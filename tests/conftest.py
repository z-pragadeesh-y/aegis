"""Shared pytest hooks and fixtures isolating DB, runtime state, Qdrant memory, and .env across all tests."""

import gc
import os
import shutil
import sys
import tempfile

import pytest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

_BOOT_TMPDIR = None
_ORIG_ENV = {}


def pytest_configure(config):
    """Redirect SQLITE_DB_PATH and disable load_dotenv BEFORE any test module is imported."""
    global _BOOT_TMPDIR, _ORIG_ENV
    _BOOT_TMPDIR = tempfile.mkdtemp(prefix="aegis_pytest_boot_")
    for k in (
        "SQLITE_DB_PATH",
        "ORCHESTRATOR_DB_PATH",
        "AEGIS_APPROVAL_KEY",
        "AEGIS_SERVICE_KEY",
        "AEGIS_SANDBOX_MODE",
        "QDRANT_URL",
        "AEGIS_MODELS",
        "AEGIS_VERIFIER_LLM",
        "AEGIS_TARGET",
    ):
        _ORIG_ENV[k] = os.environ.get(k)
    os.environ["SQLITE_DB_PATH"] = os.path.join(_BOOT_TMPDIR, "boot_audit.db")
    os.environ["ORCHESTRATOR_DB_PATH"] = os.path.join(_BOOT_TMPDIR, "boot_orchestrator.db")
    os.environ.pop("AEGIS_APPROVAL_KEY", None)
    os.environ.pop("AEGIS_SERVICE_KEY", None)
    os.environ.pop("AEGIS_MODELS", None)
    os.environ.pop("AEGIS_VERIFIER_LLM", None)
    os.environ.pop("AEGIS_TARGET", None)

    import dotenv

    config._orig_load_dotenv = dotenv.load_dotenv
    dotenv.load_dotenv = lambda *args, **kwargs: False


def pytest_unconfigure(config):
    """Restore environment and remove temporary boot directory."""
    import dotenv

    if hasattr(config, "_orig_load_dotenv"):
        dotenv.load_dotenv = config._orig_load_dotenv
    gc.collect()
    for k, v in _ORIG_ENV.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    if _BOOT_TMPDIR and os.path.exists(_BOOT_TMPDIR):
        shutil.rmtree(_BOOT_TMPDIR, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def prewarm_embedding_model():
    """Pre-load local embedding model once per pytest session so unit tests do not time out."""
    import memory_engine.memory as memory_mod

    memory_mod.get_embedding_model()


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Per-test isolation of audit SQLite DB, runtime state.json, approval tokens, and incidents_db."""
    import policy_gateway.main as gw_main
    import orchestrator.main as orch_main
    import orchestrator.store as orch_store
    import target_system.stub_metrics as stub_metrics
    import sandbox.executor as executor
    import sandbox.execute_action as execute_action
    import agents.llm as llm_mod

    llm_mod.reset_llm_state()

    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    temp_db = str(tmp_path / "test_audit.db")
    temp_orch_db = str(tmp_path / "test_orchestrator.db")
    temp_state = str(runtime_dir / "state.json")
    temp_lock = temp_state + ".lock"

    monkeypatch.setenv("SQLITE_DB_PATH", temp_db)
    monkeypatch.setenv("ORCHESTRATOR_DB_PATH", temp_orch_db)
    monkeypatch.setattr(gw_main, "DB_PATH", temp_db)
    gw_main.init_db()
    monkeypatch.setattr(gw_main, "RULES", gw_main.load_rules())

    monkeypatch.setattr(orch_store, "DB_PATH", temp_orch_db)
    orch_store.init_orchestrator_db(temp_orch_db)

    monkeypatch.setattr(stub_metrics, "STATE_FILE_PATH", temp_state)
    monkeypatch.setattr(stub_metrics, "LOCK_FILE_PATH", temp_lock)
    monkeypatch.setattr(executor, "STATE_HOST_PATH", temp_state)
    monkeypatch.setattr(execute_action, "STATE_FILE", temp_state)
    monkeypatch.setattr(execute_action, "LOCK_FILE", temp_lock)

    orch_main.incidents_db.clear()

    return {
        "tmp_path": tmp_path,
        "runtime_dir": runtime_dir,
        "db_path": temp_db,
        "orch_db_path": temp_orch_db,
        "state_path": temp_state,
        "lock_path": temp_lock,
    }
