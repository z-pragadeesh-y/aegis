"""Pytest suite for UI Part 1 backend endpoints: /target/snapshot, /target/reset, reversible & expiry fields, and /reject lifecycle."""

import json
import os
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from agents.detective import DetectiveDiagnosis, EvidenceItem
from agents.remediator import RemediatorAction
import orchestrator.main as orch_main
import orchestrator.store as orch_store
import policy_gateway.main as gw_main
import target_system.faults as sim_faults

OP_KEY = "aegis-ui1-operator-key-11aa"
SVC_KEY = "aegis-ui1-service-key-22bb"


def _load_saved_lab_fixtures():
    p = os.path.join(os.path.dirname(__file__), "fixtures", "lab_snapshots.json")
    with open(p, "r", encoding="utf-8") as fh:
        return json.load(fh)


def test_target_snapshot_and_reset_require_key_strip_loadgen_and_ground_truth(isolated_env, monkeypatch):
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", OP_KEY)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", SVC_KEY)
    op_hdrs = {"X-Aegis-Key": OP_KEY}
    svc_hdrs = {"X-Aegis-Key": SVC_KEY}
    fixtures = _load_saved_lab_fixtures()

    raw_snap = json.loads(json.dumps(fixtures["slow_dependency"]))
    raw_snap["fault"] = "slow_dependency"
    raw_snap["active_fault"] = "slow_dependency"
    raw_snap["incident_id"] = "secret-inc-99"
    raw_snap["services"]["orders"]["fault"] = "leaked_subfault"

    fake_docker_backend = SimpleNamespace(
        backend_name="docker",
        observe=lambda incident_id="default": raw_snap,
        available_faults=lambda: ["memory_leak", "cpu_burn", "slow_dependency", "dependency_crash", "network_partition", "bad_deploy"],
        inject_fault=lambda ft, service=None, severity=1.0: {"status": "injected", "target": service or "orders", "inject_seconds": 0.4},
        reset=lambda: {"status": "healthy", "recover_seconds": 1.2},
    )

    with TestClient(orch_main.app) as orch_c:
        # Auth enforcement
        for bad in ({}, {"X-Aegis-Key": "wrong"}, {"X-Aegis-Key": SVC_KEY}):
            assert orch_c.get("/target/snapshot", headers=bad).status_code == 401
            assert orch_c.post("/target/reset", headers=bad).status_code == 401

        with patch("orchestrator.main.get_target", return_value=fake_docker_backend):
            r_snap = orch_c.get("/target/snapshot", headers=op_hdrs)
            assert r_snap.status_code == 200
            body = r_snap.json()
            assert body["target_mode"] == "docker"
            assert body["topology"]["services"] == ["web", "orders", "store"]
            assert body["topology"]["call_chain"] == "web -> orders -> store"
            assert "loadgen" not in body["topology"]["services"]
            assert "loadgen" not in body["topology"]["dependencies"]
            assert set(body["snapshot"]["services"].keys()) == {"web", "orders", "store"}

            snap_serialized = json.dumps(body["snapshot"])
            topo_serialized = json.dumps(body["topology"])
            for forbidden in ("loadgen", "secret-inc-99", "leaked_subfault", "slow_dependency"):
                assert forbidden not in snap_serialized
                assert forbidden not in topo_serialized

            r_inj = orch_c.post("/target/faults/cpu_burn?service=store&severity=1.2", headers=op_hdrs)
            assert r_inj.status_code == 200
            assert r_inj.json()["target_service"] == "store"

            r_reset = orch_c.post("/target/reset", headers=op_hdrs)
            assert r_reset.status_code == 200
            assert r_reset.json()["status"] == "reset"
            assert r_reset.json()["target_mode"] == "docker"

        # Sim mode check: fault injected via sim backend never leaks fault name in /target/snapshot
        monkeypatch.setenv("AEGIS_TARGET", "sim")
        sim_faults.inject_memory_pressure("secret-sim-inc-1")
        r_sim = orch_c.get("/target/snapshot", headers=op_hdrs)
        assert r_sim.status_code == 200
        sim_body = r_sim.json()
        assert sim_body["target_mode"] == "sim"
        assert "fault" not in sim_body["snapshot"]
        assert "memory_pressure" not in json.dumps(sim_body["snapshot"])
        assert "secret-sim-inc-1" not in json.dumps(sim_body["snapshot"])
        assert svc_hdrs["X-Aegis-Key"] not in json.dumps(sim_body)


def test_incident_reversible_flag_approval_expiry_and_reject_flow_survives_restart(isolated_env, monkeypatch):
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", OP_KEY)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", SVC_KEY)
    monkeypatch.setenv("AEGIS_TARGET", "sim")
    monkeypatch.setenv("AEGIS_SANDBOX_MODE", "host")
    op_hdrs = {"X-Aegis-Key": OP_KEY}

    # Check reversible flag mapping across all 7 actions directly on IncidentState
    expected_rev = {
        "throttle_process": True,
        "reroute_traffic": True,
        "trigger_circuit_breaker": True,
        "rollback_deploy": True,
        "restart_service": False,
        "restart_instance": False,
        "replace_instance": False,
    }
    for act, is_rev in expected_rev.items():
        st_obj = orch_main.IncidentState(
            incident_id=f"rev-{act}",
            description="check",
            status=orch_main.IncidentStatus.awaiting_approval,
            proposed_action={"action_type": act, "target": "orders", "reasoning": "r"},
        )
        assert st_obj.reversible is is_rev

    inc_id = "inc-ui1-reject-1"
    sim_faults.inject_cpu_pressure(inc_id)
    diag = DetectiveDiagnosis(
        root_cause_service="orders",
        root_cause="CPU contention",
        evidence=[EvidenceItem(service="system", source="metric", quote_or_field="cpu_percent", why="high")],
        affected_services=["orders"],
        confidence="high",
        alternatives=[],
        verified_evidence_count=1,
    )
    act = RemediatorAction(action_type="throttle_process", target="orders", reasoning="Throttle runaway worker")

    captured_tokens = []
    with TestClient(gw_main.app) as gw_c1, TestClient(orch_main.app) as orch_c1:
        def routed_post(url, *a, **kw):
            h = kw.get("headers") or {}
            if url.endswith("/evaluate"):
                r = gw_c1.post("/evaluate", json=kw.get("json"), headers=h)
                if r.json().get("token"):
                    captured_tokens.append(r.json()["token"])
                return r
            if "/confirm/" in url:
                return gw_c1.post(f"/confirm/{url.split('/confirm/', 1)[1]}", headers=h)
            if "/reject/" in url:
                return gw_c1.post(f"/reject/{url.split('/reject/', 1)[1]}", headers=h)
            raise AssertionError(url)

        with (
            patch("orchestrator.main.memory_recall", return_value=None),
            patch("orchestrator.main.analyze_incident", return_value=diag),
            patch("orchestrator.main.propose_remediation", return_value=act),
            patch("orchestrator.main.httpx.post", side_effect=routed_post),
            patch("agents.remediator.httpx.post", side_effect=routed_post),
        ):
            assert orch_c1.post(
                "/incidents",
                json={"incident_id": inc_id, "description": "Orders CPU alert"},
                headers=op_hdrs,
            ).status_code == 200

            st_await = {}
            dl = time.time() + 15.0
            while time.time() < dl:
                st_await = orch_c1.get(f"/incidents/{inc_id}", headers=op_hdrs).json()
                if st_await.get("status") == "awaiting_approval":
                    break
                time.sleep(0.05)

            assert st_await["status"] == "awaiting_approval"
            assert st_await["approval_expires_at"] is not None
            assert st_await["reversible"] is True
            assert len(captured_tokens) == 1
            raw_tok = captured_tokens[0]
            assert raw_tok not in json.dumps(st_await)

            # Reject requires operator key
            for bad in ({}, {"X-Aegis-Key": "wrong"}, {"X-Aegis-Key": SVC_KEY}):
                assert orch_c1.post(f"/incidents/{inc_id}/reject", headers=bad).status_code == 401

            r_rej = orch_c1.post(f"/incidents/{inc_id}/reject", headers=op_hdrs)
            assert r_rej.status_code == 200
            rej_data = r_rej.json()
            assert rej_data["status"] == "rejected"
            assert raw_tok not in json.dumps(rej_data)

            # Token purged server-side & marked rejected
            app_rec = orch_store.get_approval_record(inc_id)
            assert app_rec is not None and app_rec["status"] == "rejected" and app_rec["token"] == ""

            # Audit log recorded 'rejected' and hash chain remains valid
            audit_rows = gw_c1.get("/audit-log", headers=op_hdrs).json()
            assert any(r["verdict"] == "rejected" for r in audit_rows)
            verify_res = gw_c1.get("/audit-log/verify", headers=op_hdrs).json()
            assert verify_res["valid"] is True

            # Subsequent confirm or double-reject must return 409
            assert orch_c1.post(f"/incidents/{inc_id}/confirm", headers=op_hdrs).status_code == 409
            assert orch_c1.post(f"/incidents/{inc_id}/reject", headers=op_hdrs).status_code == 409

    # Simulate restart on same SQLite DBs: rejected state and confirm=409 survive
    orch_main.incidents_db.clear()
    with TestClient(gw_main.app) as gw_c2, TestClient(orch_main.app) as orch_c2:
        st_after = orch_c2.get(f"/incidents/{inc_id}", headers=op_hdrs).json()
        assert st_after["status"] == "rejected"
        assert orch_c2.post(f"/incidents/{inc_id}/confirm", headers=op_hdrs).status_code == 409
        assert gw_c2.post(f"/confirm/{raw_tok}", headers=op_hdrs).json()["result"] == "not_found"
        assert gw_c2.get("/audit-log/verify", headers=op_hdrs).json()["valid"] is True

        # Check gateway DB used=1 directly
        conn = sqlite3.connect(isolated_env["db_path"])
        used_flag = conn.execute(
            "SELECT used FROM gateway_tokens WHERE token_hash = ?",
            (gw_main.hash_token(raw_tok),),
        ).fetchone()[0]
        conn.close()
        assert int(used_flag) == 1
