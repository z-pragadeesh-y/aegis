"""Pytest suite for atomic approvals, no host fallback, rule validation, and hardened Docker sandbox."""

import json
import os
import shutil
import subprocess
import threading
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from agents.detective import DetectiveDiagnosis
from agents.remediator import RemediatorAction
from agents.verifier import VerifierResult
import orchestrator.main as orch_main
import orchestrator.store as orch_store
import policy_gateway.main as gw_main
import sandbox.executor as executor
import target_system.faults as faults
import target_system.stub_metrics as stub_metrics

TEST_KEY = "aegis-batch3-safety-key-7d1e"
TEST_SERVICE_KEY = "aegis-batch3-service-key-8e2f"


@pytest.fixture
def safety_clients(isolated_env, monkeypatch):
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", TEST_KEY)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", TEST_SERVICE_KEY)
    with (
        TestClient(gw_main.app) as gw_client,
        TestClient(orch_main.app) as orch_client,
    ):
        yield {
            "gw": gw_client,
            "orch": orch_client,
            "env": isolated_env,
        }


def test_create_incident_requires_aegis_key(safety_clients, monkeypatch):
    orch_client = safety_clients["orch"]
    valid_hdrs = {"X-Aegis-Key": TEST_KEY}
    req_body = {"incident_id": "inc-unauth-1", "description": "Test auth"}

    for env_val, hdrs in [
        (TEST_KEY, {}),
        (TEST_KEY, {"X-Aegis-Key": ""}),
        (TEST_KEY, {"X-Aegis-Key": "wrong-key"}),
        (None, valid_hdrs),
        ("", valid_hdrs),
    ]:
        if env_val is None:
            monkeypatch.delenv("AEGIS_APPROVAL_KEY", raising=False)
        else:
            monkeypatch.setenv("AEGIS_APPROVAL_KEY", env_val)
        resp = orch_client.post("/incidents", json=req_body, headers=hdrs)
        assert resp.status_code == 401

    assert "inc-unauth-1" not in orch_main.incidents_db
    assert orch_store.load_incident_state("inc-unauth-1") is None


def test_concurrent_confirm_atomic_and_gateway_tokens_threadsafe(safety_clients):
    gw_client = safety_clients["gw"]
    orch_client = safety_clients["orch"]
    valid_hdrs = {"X-Aegis-Key": TEST_KEY}

    exec_counter = {"count": 0}
    gw_confirm_counter = {"count": 0}
    exec_lock = threading.Lock()

    def routed_post(url, *args, **kwargs):
        hdrs = kwargs.get("headers") or {}
        if url.endswith("/evaluate"):
            return gw_client.post("/evaluate", json=kwargs.get("json"), headers=hdrs)
        if "/confirm/" in url:
            tok = url.split("/confirm/", 1)[1]
            with exec_lock:
                gw_confirm_counter["count"] += 1
            time.sleep(0.1)
            return gw_client.post(f"/confirm/{tok}", headers=hdrs)
        raise AssertionError(f"Unexpected httpx.post URL: {url}")

    def fake_sandbox_run(action_type: str, incident_id: str = "default"):
        with exec_lock:
            exec_counter["count"] += 1
        time.sleep(0.05)
        return {"success": True, "mode": "host", "exit_code": 0, "error": None}

    inc_race = "inc-race-confirm-1"
    faults.inject_cpu_pressure(inc_race)

    with (
        patch("orchestrator.main.memory_recall", return_value=None),
        patch("orchestrator.main.memory_remember", return_value={"point_id": "m1"}),
        patch("orchestrator.main.analyze_incident", return_value=DetectiveDiagnosis(root_cause="CPU", confidence=0.9)),
        patch(
            "orchestrator.main.propose_remediation",
            return_value=RemediatorAction(action_type="throttle_process", target="orders", reasoning="r"),
        ),
        patch(
            "orchestrator.main.verify_remediation",
            return_value=VerifierResult(resolved=True, summary="ok", confidence=0.95),
        ),
        patch("orchestrator.main.generate_postmortem", return_value="postmortem"),
        patch("orchestrator.main.execute_action_in_sandbox", side_effect=fake_sandbox_run),
        patch("orchestrator.main.httpx.post", side_effect=routed_post),
        patch("agents.remediator.httpx.post", side_effect=routed_post),
    ):
        r_create = orch_client.post(
            "/incidents",
            json={"incident_id": inc_race, "description": "CPU spike"},
            headers=valid_hdrs,
        )
        assert r_create.status_code == 200

        deadline = time.time() + 10.0
        while time.time() < deadline:
            st = orch_client.get(f"/incidents/{inc_race}", headers=valid_hdrs).json()
            if st.get("status") == "awaiting_approval":
                break
            time.sleep(0.02)
        assert orch_client.get(f"/incidents/{inc_race}", headers=valid_hdrs).json().get("status") == "awaiting_approval"

        barrier = threading.Barrier(5)
        race_results = []
        race_lock = threading.Lock()

        def worker():
            barrier.wait()
            resp = orch_client.post(f"/incidents/{inc_race}/confirm", headers=valid_hdrs)
            with race_lock:
                race_results.append((resp.status_code, resp.json()))

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        ok_resps = [r for r in race_results if r[0] == 200]
        conflict_resps = [r for r in race_results if r[0] == 409]
        assert len(ok_resps) == 1
        assert len(conflict_resps) == 4
        assert ok_resps[0][1]["status"] != "awaiting_approval"

        deadline_done = time.time() + 10.0
        final_state = None
        while time.time() < deadline_done:
            cur = orch_client.get(f"/incidents/{inc_race}", headers=valid_hdrs).json()
            if cur.get("status") == "done":
                final_state = cur
                break
            time.sleep(0.02)
        assert final_state is not None

        seq_resp = orch_client.post(f"/incidents/{inc_race}/confirm", headers=valid_hdrs)
        assert seq_resp.status_code == 409
        assert orch_client.get(f"/incidents/{inc_race}", headers=valid_hdrs).json() == final_state
        assert exec_counter["count"] == 1
        assert gw_confirm_counter["count"] == 1

    ev = gw_client.post(
        "/evaluate",
        json={"action_type": "restart_service", "payload": {}},
        headers={"X-Aegis-Key": TEST_SERVICE_KEY},
    ).json()
    gw_tok = ev["token"]
    gw_barrier = threading.Barrier(8)
    gw_outcomes = []
    gw_lock = threading.Lock()

    def gw_worker():
        gw_barrier.wait()
        r = gw_client.post(f"/confirm/{gw_tok}", headers=valid_hdrs).json()["result"]
        with gw_lock:
            gw_outcomes.append(r)

    gw_threads = [threading.Thread(target=gw_worker) for _ in range(8)]
    for t in gw_threads:
        t.start()
    for t in gw_threads:
        t.join(timeout=5.0)

    assert gw_outcomes.count("approved") == 1
    assert gw_outcomes.count("not_found") == 7


def test_docker_mode_no_fallback_timeout_cleanup_and_hash_rebuild(safety_clients, monkeypatch):
    tmp_path = safety_clients["env"]["tmp_path"]
    inc_nodock = "inc-nodock-fail"
    faults.inject_memory_pressure(inc_nodock)
    before_nodock = stub_metrics.read_state(inc_nodock)

    monkeypatch.delenv("AEGIS_SANDBOX_MODE", raising=False)
    with patch("docker.from_env", side_effect=RuntimeError("daemon down")):
        fail_res = executor.execute_action_in_sandbox("restart_service", incident_id=inc_nodock)
    assert fail_res["success"] is False and fail_res["mode"] == "docker"
    assert stub_metrics.read_state(inc_nodock) == before_nodock

    class _FakeContainer:
        def __init__(self):
            self.removed = False

        def wait(self, timeout=10):
            raise TimeoutError("wait timed out")

        def remove(self, force=False):
            self.removed = force

    fake_container = _FakeContainer()
    fake_client = type(
        "FakeClient",
        (),
        {
            "ping": lambda self: True,
            "images": type(
                "Imgs",
                (),
                {
                    "get": lambda self, tag: type(
                        "Img",
                        (),
                        {"labels": {executor.SANDBOX_HASH_LABEL: executor.compute_sandbox_hash()}},
                    )()
                },
            )(),
            "containers": type("Cons", (), {"run": lambda self, **kw: fake_container})(),
        },
    )()

    monkeypatch.setenv("AEGIS_SANDBOX_MODE", "docker")
    with patch("docker.from_env", return_value=fake_client):
        to_res = executor.execute_action_in_sandbox("restart_service", incident_id=inc_nodock)
    assert to_res["success"] is False and to_res["mode"] == "docker"
    assert fake_container.removed is True
    assert stub_metrics.read_state(inc_nodock) == before_nodock

    st_mode_log = orch_main.IncidentState(
        incident_id=inc_nodock,
        description="Mode log test",
        status=orch_main.IncidentStatus.awaiting_approval,
        proposed_action={"action_type": "restart_service", "target": "orders", "reasoning": "r"},
    )
    with patch("docker.from_env", side_effect=RuntimeError("daemon down")):
        orch_main.execute_remediation_and_verify(st_mode_log)
    assert st_mode_log.status == orch_main.IncidentStatus.failed
    assert any("mode=docker" in e for e in st_mode_log.event_log)

    inc_host = "inc-host-log"
    faults.inject_memory_pressure(inc_host)
    st_host_log = orch_main.IncidentState(
        incident_id=inc_host,
        description="Host mode log test",
        status=orch_main.IncidentStatus.awaiting_approval,
        proposed_action={"action_type": "restart_service", "target": "orders", "reasoning": "r"},
    )
    monkeypatch.setenv("AEGIS_SANDBOX_MODE", "host")
    with (
        patch(
            "orchestrator.main.verify_remediation",
            return_value=VerifierResult(resolved=True, summary="ok", confidence=0.95),
        ),
        patch("orchestrator.main.generate_postmortem", return_value="pm"),
        patch("orchestrator.main.memory_remember", return_value={"point_id": "m2"}),
    ):
        orch_main.execute_remediation_and_verify(st_host_log)
    assert st_host_log.status == orch_main.IncidentStatus.done
    assert any("mode=host" in e for e in st_host_log.event_log)

    temp_sbx = tmp_path / "sbx_ctx"
    temp_sbx.mkdir(parents=True, exist_ok=True)
    shutil.copy2(os.path.join(executor.SANDBOX_DIR, "Dockerfile"), str(temp_sbx / "Dockerfile"))
    shutil.copy2(os.path.join(executor.SANDBOX_DIR, "execute_action.py"), str(temp_sbx / "execute_action.py"))
    h1 = executor.compute_sandbox_hash(str(temp_sbx))
    with open(str(temp_sbx / "execute_action.py"), "a", encoding="utf-8") as af:
        af.write("\n# hash change trigger\n")
    h2 = executor.compute_sandbox_hash(str(temp_sbx))
    assert h1 != h2

    build_calls = []
    mock_img_client = type(
        "ImgClient",
        (),
        {
            "images": type(
                "ICol",
                (),
                {
                    "get": lambda self, tag: type("Img", (), {"labels": {executor.SANDBOX_HASH_LABEL: h1}})(),
                    "build": lambda self, **kw: build_calls.append(kw),
                },
            )()
        },
    )()
    assert executor.ensure_sandbox_image(mock_img_client, sandbox_dir=str(temp_sbx), image_tag="test:tag") is True
    assert len(build_calls) == 1 and build_calls[0]["labels"][executor.SANDBOX_HASH_LABEL] == h2


def test_gateway_rules_validation_and_runtime_eval_error_deny(safety_clients, monkeypatch):
    gw_client = safety_clients["gw"]
    tmp_path = safety_clients["env"]["tmp_path"]

    bad_cases = {
        "missing.yaml": None,
        "bad_syntax.yaml": "rules:\n  - id: [unclosed",
        "not_list.yaml": "rules: 123\n",
        "empty_rules.yaml": "rules: []\n",
        "bad_verdict.yaml": "rules:\n  - id: r1\n    condition: 'action.type == \"x\"'\n    verdict: allow-all\n",
        "bad_ast.yaml": "rules:\n  - id: r1\n    condition: '__import__(\"os\").system(\"calc\")'\n    verdict: deny\n",
        "dup_id.yaml": (
            "rules:\n"
            "  - id: dup\n    condition: 'action.type == \"a\"'\n    verdict: deny\n"
            "  - id: dup\n    condition: 'action.type == \"b\"'\n    verdict: deny\n"
        ),
    }
    for fname, content in bad_cases.items():
        fpath = tmp_path / fname
        if content is not None:
            fpath.write_text(content, encoding="utf-8")
        with pytest.raises(Exception):
            gw_main.load_rules(str(fpath))

    with patch.object(gw_main, "RULES_FILE_PATH", str(tmp_path / "bad_ast.yaml")):
        with pytest.raises(Exception):
            with TestClient(gw_main.app):
                pass

    monkeypatch.setattr(
        gw_main,
        "RULES",
        [
            {"id": "broken-runtime-rule", "condition": "action.type in 123", "verdict": "auto-approve"},
            {"id": "readonly-auto-approve", "condition": "action.type in ['read_logs']", "verdict": "auto-approve"},
        ],
    )
    err_eval = gw_client.post(
        "/evaluate",
        json={"action_type": "read_logs", "payload": {}},
        headers={"X-Aegis-Key": TEST_SERVICE_KEY},
    ).json()
    assert err_eval["verdict"] == "deny"
    assert "rule-eval-error" in err_eval["deciding_rule"]


def test_real_docker_hardened_sandbox_execution(safety_clients, monkeypatch):
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not installed; skipping real Docker sandbox test")
    try:
        import docker
        import docker.models.containers as docker_containers

        real_client = docker.from_env()
        real_client.ping()
    except Exception as exc:
        pytest.skip(f"Docker daemon not available; skipping real Docker sandbox test ({exc})")

    monkeypatch.setenv("AEGIS_SANDBOX_MODE", "docker")
    temp_runtime = str(safety_clients["env"]["runtime_dir"])

    executor.ensure_sandbox_image(real_client, sandbox_dir=executor.SANDBOX_DIR, image_tag=executor.IMAGE_TAG)

    docker_inc = "inc-real-docker-1"
    faults.inject_memory_pressure(docker_inc)
    if os.name != "nt":
        # Non-root container UID 10001 writes /data/state.json and lock file on Linux hosts
        os.chmod(temp_runtime, 0o777)
        for p in os.listdir(temp_runtime):
            os.chmod(os.path.join(temp_runtime, p), 0o666)
    before_docker = stub_metrics.read_state(docker_inc)

    inspected_snapshots = []
    orig_containers_run = docker_containers.ContainerCollection.run

    class _ContainerProxy:
        def __init__(self, inner):
            self._inner = inner

        def wait(self, timeout=10):
            res = self._inner.wait(timeout=timeout)
            raw = subprocess.check_output(["docker", "inspect", self._inner.id], text=True)
            inspected_snapshots.append((self._inner.id, json.loads(raw)[0]))
            return res

        def remove(self, force=False):
            return self._inner.remove(force=force)

    def spy_run(collection_self, *args, **kwargs):
        c = orig_containers_run(collection_self, *args, **kwargs)
        return _ContainerProxy(c)

    with (
        patch("docker.from_env", return_value=real_client),
        patch.object(docker_containers.ContainerCollection, "run", autospec=True, side_effect=spy_run),
    ):
        miss_res = executor.execute_action_in_sandbox("throttle_process", incident_id=docker_inc)
        assert miss_res["success"] is True and miss_res["mode"] == "docker"
        assert stub_metrics.read_state(docker_inc) == before_docker

        hit_res = executor.execute_action_in_sandbox("restart_service", incident_id=docker_inc)
        assert hit_res["success"] is True and hit_res["mode"] == "docker"
        after_docker = stub_metrics.read_state(docker_inc)
        assert after_docker["status"] == "healthy"
        assert after_docker["fault"] is None
        assert after_docker["log_lines"] == stub_metrics.HEALTHY_LOG_LINES

    assert len(inspected_snapshots) == 2
    cid, info = inspected_snapshots[-1]

    remaining = subprocess.check_output(
        ["docker", "ps", "-a", "--filter", f"id={cid}", "--format", "{{.ID}}"],
        text=True,
    ).strip()
    assert remaining == ""

    cfg = info["Config"]
    hcfg = info["HostConfig"]
    mounts = info["Mounts"]

    assert cfg["User"] == "10001:10001"
    assert hcfg["Memory"] == 128 * 1024 * 1024
    assert hcfg["NanoCpus"] == 500_000_000
    assert hcfg["PidsLimit"] == 64
    assert hcfg["CapDrop"] == ["ALL"]
    assert "no-new-privileges:true" in (hcfg.get("SecurityOpt") or [])
    assert hcfg["ReadonlyRootfs"] is True
    assert cfg["NetworkDisabled"] is True
    assert len(mounts) == 1
    src_norm = os.path.normcase(mounts[0]["Source"])
    expected_norm = os.path.normcase(os.path.abspath(temp_runtime))
    tmp_token = os.path.normcase(os.path.basename(str(safety_clients["env"]["tmp_path"])))
    assert src_norm == expected_norm or (tmp_token in src_norm and src_norm.endswith("runtime"))
    assert mounts[0]["Destination"] == "/data"
    assert mounts[0]["RW"] is True
