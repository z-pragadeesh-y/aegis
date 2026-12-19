"""Tests for Batch 7: Action schema, DockerTarget remediation, independent verification, rollback, and orchestrator wiring."""

import json
import os
import shutil
import time
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from qdrant_client import QdrantClient

from agents.detective import DetectiveDiagnosis
from agents.remediator import RemediatorAction
from lab.actions import execute_lab_action, validate_action_request
from lab.common import IMAGE_V1, IMAGE_V2, SERVICE_HOST_PORTS, get_service_container
from lab.reset import reset_lab, stop_lab
from lab.verify import verify_recovery_and_maybe_rollback
import memory_engine.memory as memory_mod
import orchestrator.main as orch_main
import policy_gateway.main as gw_main
from target import DockerTarget, get_target


def _require_docker():
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not installed; skipping Docker remediation tests")
    try:
        import docker

        cli = docker.from_env()
        cli.ping()
        return cli
    except Exception as exc:
        pytest.skip(f"Docker daemon not available; skipping Docker remediation tests ({exc})")


def test_action_schema_and_label_guard_rejects_loadgen_and_unknown_targets(monkeypatch):
    for good in ("web", "orders", "store"):
        act_r = RemediatorAction(
            action_type="restart_service",
            target=good,
            reasoning="Restart impaired service",
        )
        assert act_r.target == good
        assert act_r.params == {}

        act_t = RemediatorAction(
            action_type="throttle_process",
            target=good,
            reasoning="Throttle CPU saturated container",
            params={"cpus": 0.2},
        )
        assert act_t.target == good
        assert act_t.params == {"cpus": 0.2}

    for bad in ("loadgen", "unknown", "postgres", ""):
        with pytest.raises((ValidationError, ValueError)):
            RemediatorAction(action_type="restart_service", target=bad, reasoning="bad target")
        with pytest.raises(ValueError, match="rejected"):
            validate_action_request("restart_service", bad)

    # Host executor must refuse to touch any container missing verified lab compose labels
    fake_foreign = type("ForeignContainer", (), {"name": "unrelated-web", "labels": {"com.docker.compose.project": "other"}, "reload": lambda self: None})()
    fake_cli = type("FakeCli", (), {"close": lambda self: None})()
    with (
        patch("lab.actions.get_docker_client", return_value=fake_cli),
        patch("lab.actions.get_service_container", return_value=fake_foreign),
    ):
        with pytest.raises(RuntimeError, match="Safety block"):
            execute_lab_action("restart_service", "web")


def test_independent_verifier_requires_sustained_stability_not_single_probe(monkeypatch):
    # First snapshot healthy, second snapshot degraded -> must report unstable (not recovered)
    healthy_snap = {
        "status": "healthy",
        "error_rate": 0.0,
        "services": {
            "web": {"running": True, "network_connected": True, "health_ok": True, "oom_killed": False, "error_rate": 0.0},
            "orders": {"running": True, "network_connected": True, "health_ok": True, "oom_killed": False, "error_rate": 0.0, "cpu_percent": 5.0},
            "store": {"running": True, "network_connected": True, "health_ok": True, "oom_killed": False, "error_rate": 0.0},
            "loadgen": {"running": True, "error_rate": 0.0},
        },
    }
    flapped_snap = {
        "status": "degraded",
        "error_rate": 0.6,
        "services": {
            "web": {"running": True, "network_connected": True, "health_ok": True, "oom_killed": False, "error_rate": 0.6},
            "orders": {"running": True, "network_connected": True, "health_ok": True, "oom_killed": False, "error_rate": 0.6, "cpu_percent": 5.0},
            "store": {"running": True, "network_connected": True, "health_ok": True, "oom_killed": False, "error_rate": 0.0},
            "loadgen": {"running": True, "error_rate": 0.6},
        },
    }
    snaps = iter([healthy_snap, flapped_snap, flapped_snap])
    before = dict(flapped_snap)
    fake_now = {"t": 100.0}

    def fake_sleep(sec):
        fake_now["t"] += max(float(sec), 0.5)

    with (
        patch("lab.verify.observe_lab", side_effect=lambda since_ts=None: next(snaps)),
        patch("lab.verify._quick_web_probe", return_value={"health_ok": True, "checkout_ok": True}),
        patch("lab.verify.time.perf_counter", side_effect=lambda: fake_now["t"]),
        patch("lab.verify.time.sleep", side_effect=fake_sleep),
    ):
        res = verify_recovery_and_maybe_rollback(
            exec_res={"reversible": False, "rollback_note": "Irreversible restart"},
            before_metrics=before,
            stability_seconds=2.0,
        )
    assert res["outcome"] == "unstable"
    assert res["resolved"] is False
    assert res["samples_checked"] == 2
    assert res["rolled_back"] is False


@pytest.fixture(scope="module")
def remediation_lab():
    cli = _require_docker()
    try:
        reset_lab(timeout_sec=60.0)
        yield cli
    finally:
        try:
            stop_lab()
        except Exception:
            pass
        cli.close()


@pytest.mark.docker
def test_six_faults_recovery_wrong_action_and_rollback(remediation_lab, monkeypatch):
    monkeypatch.setenv("AEGIS_TARGET", "docker")
    monkeypatch.setenv("AEGIS_STABILITY_SECONDS", "4")
    target = get_target()
    assert isinstance(target, DockerTarget)

    # Reject loadgen/unknown even on DockerTarget directly
    with pytest.raises(ValueError, match="rejected"):
        target.execute_action("restart_service", "loadgen")

    recovery_plan = [
        ("memory_leak", "restart_service", "orders", {}),
        ("cpu_burn", "throttle_process", "orders", {"cpus": 0.20}),
        ("slow_dependency", "restart_service", "store", {}),
        ("dependency_crash", "restart_instance", "store", {}),
        ("network_partition", "reroute_traffic", "orders", {}),
        ("bad_deploy", "rollback_deploy", "orders", {}),
    ]

    summary = []
    for fault_name, action_name, tgt_svc, params in recovery_plan:
        target.inject_fault(fault_name, severity=1.0)
        before = target.observe()
        assert before["status"] == "degraded", f"{fault_name} did not degrade lab"

        exec_res = target.execute_action(action_name, tgt_svc, params=params)
        assert exec_res["success"] is True

        ver = target.verify_and_maybe_rollback(exec_res=exec_res, before_metrics=before, stability_seconds=4.0)
        assert ver["outcome"] == "recovered", f"{fault_name} + {action_name} failed: {ver}"
        assert ver["resolved"] is True
        assert ver["samples_checked"] >= 2
        assert (ver["time_to_recover_seconds"] or 0.0) > 0.0

        summary.append(
            {
                "fault": fault_name,
                "action": f"{action_name}({tgt_svc})",
                "outcome": ver["outcome"],
                "time_s": ver["time_to_recover_seconds"],
                "reversible": ver["reversible"],
            }
        )
        # cpu_burn lowers NanoCpus on orders and leaves busy worker threads in orders; reset clean before next fault
        if fault_name == "cpu_burn":
            reset_lab(timeout_sec=60.0)

    print("\nBATCH7_RECOVERY_SUMMARY=" + json.dumps(summary))

    # Wrong irreversible action on bad_deploy -> not_recovered and explicitly non-undoable
    target.inject_fault("bad_deploy", severity=1.0)
    before_bad = target.observe()
    wrong_irrev = target.execute_action("restart_service", "web")
    assert wrong_irrev["reversible"] is False
    ver_irrev = target.verify_and_maybe_rollback(wrong_irrev, before_bad, stability_seconds=4.0)
    assert ver_irrev["outcome"] == "not_recovered"
    assert ver_irrev["rolled_back"] is False
    assert "cannot be undone" in (ver_irrev.get("rollback_note") or "").lower()
    reset_lab(timeout_sec=60.0)

    # Wrong reversible action making state WORSE than before -> automatic rolled_back + snapshot restored
    target.inject_fault("cpu_burn", severity=1.0)
    before_cpu = target.observe()
    assert before_cpu["services"]["orders"]["error_rate"] < 0.1
    wrong_rev = target.execute_action("trigger_circuit_breaker", "orders", params={"enabled": True})
    assert wrong_rev["reversible"] is True
    ver_rb = target.verify_and_maybe_rollback(wrong_rev, before_cpu, stability_seconds=4.0)
    assert ver_rb["outcome"] == "rolled_back", f"Expected rollback, got: {ver_rb}"
    assert ver_rb["rolled_back"] is True
    assert ver_rb["worse_than_before"] is True
    assert ver_rb["rollback_detail"]["restored"] is True
    health_orders = httpx.get(f"http://127.0.0.1:{SERVICE_HOST_PORTS['orders']}/health", timeout=2.0).json()
    assert health_orders["circuit_breaker"] is False
    print("BATCH7_ROLLBACK_EXAMPLE=" + json.dumps({k: ver_rb[k] for k in ("outcome", "before_error_rate", "after_error_rate", "rolled_back", "rollback_detail")}))
    reset_lab(timeout_sec=60.0)


@pytest.mark.docker
def test_orchestrator_wired_docker_target_end_to_end(remediation_lab, isolated_env, monkeypatch):
    test_key = "aegis-batch7-orch-key"
    svc_key = "aegis-batch7-orch-svc-key"
    monkeypatch.setenv("AEGIS_TARGET", "docker")
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", test_key)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", svc_key)
    monkeypatch.setenv("AEGIS_STABILITY_SECONDS", "4")

    qdir = isolated_env["tmp_path"] / "b7_qdrant"
    qdir.mkdir(parents=True, exist_ok=True)
    temp_qc = QdrantClient(path=str(qdir))
    memory_mod.ensure_collection_exists(temp_qc)
    monkeypatch.setattr(memory_mod, "_qdrant_client_instance", temp_qc)
    monkeypatch.setattr(memory_mod, "get_qdrant_client", lambda force_new=False: temp_qc)

    observed_by_detective = []

    def scripted_detective(metrics):
        observed_by_detective.append(metrics)
        return DetectiveDiagnosis(
            root_cause="Orders service release v2 throwing KeyError 500s",
            confidence=0.95,
        )

    target = get_target("docker")
    target.inject_fault("bad_deploy", severity=1.0)

    try:
        with (
            TestClient(gw_main.app) as gw_client,
            TestClient(orch_main.app) as orch_client,
        ):
            def routed_post(url, *args, **kwargs):
                hdrs = kwargs.get("headers") or {}
                if url.endswith("/evaluate"):
                    return gw_client.post("/evaluate", json=kwargs.get("json"), headers=hdrs)
                if "/confirm/" in url:
                    tok = url.split("/confirm/", 1)[1]
                    return gw_client.post(f"/confirm/{tok}", headers=hdrs)
                raise AssertionError(f"Unexpected httpx.post URL: {url}")

            with (
                patch("orchestrator.main.analyze_incident", side_effect=scripted_detective),
                patch(
                    "orchestrator.main.propose_remediation",
                    return_value=RemediatorAction(
                        action_type="rollback_deploy",
                        target="orders",
                        reasoning="Roll back faulty v2 release on orders to v1",
                    ),
                ),
                patch("orchestrator.main.generate_postmortem", return_value="Rolled back orders to v1; verified stable."),
                patch("orchestrator.main.httpx.post", side_effect=routed_post),
                patch("agents.remediator.httpx.post", side_effect=routed_post),
            ):
                hdrs = {"X-Aegis-Key": test_key}
                inc_id = "inc-b7-docker-e2e"
                r = orch_client.post("/incidents", json={"incident_id": inc_id, "description": "Orders error spike"}, headers=hdrs)
                assert r.status_code == 200

                deadline = time.time() + 30.0
                st = {}
                while time.time() < deadline:
                    st = orch_client.get(f"/incidents/{inc_id}", headers=hdrs).json()
                    if st.get("status") in ("awaiting_approval", "failed", "done"):
                        break
                    time.sleep(0.1)
                assert st.get("status") == "awaiting_approval", f"Got pre-confirm state: {st}"
                assert observed_by_detective and "services" in observed_by_detective[0]
                assert "bad_deploy" not in json.dumps(observed_by_detective[0]).lower()

                assert orch_client.post(f"/incidents/{inc_id}/confirm", headers=hdrs).status_code == 200

                final_st = {}
                deadline2 = time.time() + 45.0
                while time.time() < deadline2:
                    final_st = orch_client.get(f"/incidents/{inc_id}", headers=hdrs).json()
                    if final_st.get("status") in ("done", "failed"):
                        break
                    time.sleep(0.2)
                assert final_st.get("status") == "done", f"Expected done, got: {final_st}"
                assert final_st["verification"]["outcome"] == "recovered"
                assert final_st["verification"]["samples_checked"] >= 2
                orders_ctr = get_service_container(remediation_lab, "orders")
                orders_ctr.reload()
                assert IMAGE_V1 in (orders_ctr.image.tags or [])
    finally:
        temp_qc.close()
