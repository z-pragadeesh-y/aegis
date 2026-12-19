"""Pytest suite for Batch 10 persistence, restart recovery, audit hash chain, and read/WS auth."""

import json
import sqlite3
import subprocess
import sys
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from agents.detective import DetectiveDiagnosis, EvidenceItem
from agents.remediator import RemediatorAction
import orchestrator.main as orch_main
import orchestrator.store as orch_store
import policy_gateway.main as gw_main
import sandbox.executor as executor
import target_system.faults as faults


def _route_gw(gw_client):
    def routed_post(url, *args, **kwargs):
        hdrs = kwargs.get("headers") or {}
        if url.endswith("/evaluate"):
            return gw_client.post("/evaluate", json=kwargs.get("json"), headers=hdrs)
        if "/confirm/" in url:
            return gw_client.post(f"/confirm/{url.split('/confirm/', 1)[1]}", headers=hdrs)
        raise AssertionError(f"Unexpected URL: {url}")
    return routed_post


def _mock_agents():
    diag = DetectiveDiagnosis(
        root_cause_service="orders",
        root_cause="Database connection pool exhaustion causing timeouts",
        evidence=[EvidenceItem(service="orders", source="metric", quote_or_field="cpu_percent", why="elevated")],
        affected_services=["orders", "web"],
        confidence="high",
        alternatives=[],
        verified_evidence_count=1,
    )
    act = RemediatorAction(action_type="restart_service", target="orders", reasoning="Reset connections")
    return diag, act


def _poll_until(orch_client, inc_id, hdrs, target_statuses, timeout=15.0):
    deadline = time.time() + timeout
    st = {}
    while time.time() < deadline:
        r = orch_client.get(f"/incidents/{inc_id}", headers=hdrs)
        assert r.status_code == 200, f"GET /incidents/{inc_id} failed: {r.status_code} {r.text}"
        st = r.json()
        if st.get("status") in target_statuses:
            return st
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for {target_statuses}; last state={st}")


def test_restart_recovery_confirmable_and_replay_rejected(isolated_env, monkeypatch):
    test_key = "aegis-b10-restart-key"
    svc_key = "aegis-b10-restart-svc-key"
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", test_key)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", svc_key)
    monkeypatch.setenv("AEGIS_TARGET", "sim")
    monkeypatch.setenv("AEGIS_SANDBOX_MODE", "host")
    hdrs = {"X-Aegis-Key": test_key}
    diag, act = _mock_agents()
    inc_id = "inc-b10-restart-1"
    faults.inject_memory_pressure(inc_id)

    raw_token = None
    # Session 1: create incident up to awaiting_approval, verify server-side token & hashed gateway storage
    with TestClient(gw_main.app) as gw_c1, TestClient(orch_main.app) as orch_c1:
        routed = _route_gw(gw_c1)
        with (
            patch("orchestrator.main.memory_recall", return_value=None),
            patch("orchestrator.main.analyze_incident", return_value=diag),
            patch("orchestrator.main.propose_remediation", return_value=act),
            patch("orchestrator.main.generate_postmortem", return_value="Resolved cleanly."),
            patch("orchestrator.main.memory_remember"),
            patch("orchestrator.main.httpx.post", side_effect=routed),
            patch("agents.remediator.httpx.post", side_effect=routed),
        ):
            r = orch_c1.post(
                "/incidents",
                json={"incident_id": inc_id, "description": "Memory pressure checkout alert"},
                headers=hdrs,
            )
            assert r.status_code == 200
            st1 = _poll_until(orch_c1, inc_id, hdrs, ("awaiting_approval", "failed"))
            assert st1["status"] == "awaiting_approval"

            app_rec = orch_store.get_approval_record(inc_id)
            assert app_rec is not None
            assert app_rec["status"] == "pending"
            raw_token = app_rec["token"]
            assert raw_token and raw_token not in json.dumps(st1)

            # Gateway DB stores SHA-256 hash only, never raw token
            conn = sqlite3.connect(isolated_env["db_path"])
            gw_rows = conn.execute("SELECT token_hash, used FROM gateway_tokens").fetchall()
            audit_tokens = conn.execute("SELECT token FROM audit_log WHERE token IS NOT NULL").fetchall()
            conn.close()
            assert len(gw_rows) == 1
            assert gw_rows[0][0] == gw_main.hash_token(raw_token)
            assert gw_rows[0][0] != raw_token
            assert gw_rows[0][1] == 0
            assert all(row[0] != raw_token for row in audit_tokens)

    # Clear in-memory caches as if OS processes restarted cleanly
    orch_main.incidents_db.clear()

    # Session 2: rebuild apps against SAME SQLite DBs; pending approval survives & confirms cleanly
    with TestClient(gw_main.app) as gw_c2, TestClient(orch_main.app) as orch_c2:
        routed2 = _route_gw(gw_c2)
        exec_calls = []
        orig_exec = executor.execute_action_in_sandbox

        def spy_exec(*args, **kwargs):
            exec_calls.append((args, kwargs))
            return orig_exec(*args, **kwargs)

        with (
            patch("orchestrator.main.generate_postmortem", return_value="Resolved after restart."),
            patch("orchestrator.main.memory_remember"),
            patch("orchestrator.main.execute_action_in_sandbox", side_effect=spy_exec),
            patch("orchestrator.main.httpx.post", side_effect=routed2),
        ):
            r_list = orch_c2.get("/incidents", headers=hdrs)
            assert r_list.status_code == 200
            assert any(item["incident_id"] == inc_id for item in r_list.json())
            assert raw_token not in r_list.text

            r_conf = orch_c2.post(f"/incidents/{inc_id}/confirm", headers=hdrs)
            assert r_conf.status_code == 200
            st_done = _poll_until(orch_c2, inc_id, hdrs, ("done", "failed"))
            assert st_done["status"] == "done"
            assert len(exec_calls) == 1
            used_app = orch_store.get_approval_record(inc_id)
            assert used_app is not None and used_app["status"] == "used" and used_app["token"] == ""

            # Concurrent/repeat confirm rejected 409
            assert orch_c2.post(f"/incidents/{inc_id}/confirm", headers=hdrs).status_code == 409

    # Session 3: simulate another restart and verify replay protection holds across restarts
    orch_main.incidents_db.clear()
    with TestClient(gw_main.app) as gw_c3, TestClient(orch_main.app) as orch_c3:
        replay_gw = gw_c3.post(f"/confirm/{raw_token}", headers=hdrs)
        assert replay_gw.status_code == 200
        assert replay_gw.json()["result"] == "not_found"

        replay_orch = orch_c3.post(f"/incidents/{inc_id}/confirm", headers=hdrs)
        assert replay_orch.status_code == 409


def test_approval_expiry_transitions_incident_and_blocks_confirm(isolated_env, monkeypatch):
    test_key = "aegis-b10-expiry-key"
    svc_key = "aegis-b10-expiry-svc-key"
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", test_key)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", svc_key)
    monkeypatch.setenv("AEGIS_TARGET", "sim")
    monkeypatch.setattr(gw_main, "APPROVAL_TOKEN_TTL_SECONDS", 0.15)
    hdrs = {"X-Aegis-Key": test_key}
    diag, act = _mock_agents()
    inc_id = "inc-b10-expiry-1"
    faults.inject_memory_pressure(inc_id)

    with TestClient(gw_main.app) as gw_c1, TestClient(orch_main.app) as orch_c1:
        routed = _route_gw(gw_c1)
        with (
            patch("orchestrator.main.memory_recall", return_value=None),
            patch("orchestrator.main.analyze_incident", return_value=diag),
            patch("orchestrator.main.propose_remediation", return_value=act),
            patch("orchestrator.main.httpx.post", side_effect=routed),
            patch("agents.remediator.httpx.post", side_effect=routed),
        ):
            assert orch_c1.post(
                "/incidents",
                json={"incident_id": inc_id, "description": "Expiring approval incident"},
                headers=hdrs,
            ).status_code == 200
            st = _poll_until(orch_c1, inc_id, hdrs, ("awaiting_approval", "failed"))
            assert st["status"] == "awaiting_approval"
            token = orch_store.get_approval_record(inc_id)["token"]

        time.sleep(0.25)

    # Restart after TTL expires: recovery marks approval + incident expired
    orch_main.incidents_db.clear()
    with TestClient(gw_main.app) as gw_c2, TestClient(orch_main.app) as orch_c2:
        st_exp = orch_c2.get(f"/incidents/{inc_id}", headers=hdrs).json()
        assert st_exp["status"] == "expired"
        exp_app = orch_store.get_approval_record(inc_id)
        assert exp_app["status"] == "expired"
        assert exp_app["token"] == ""

        r_conf = orch_c2.post(f"/incidents/{inc_id}/confirm", headers=hdrs)
        assert r_conf.status_code == 409

        r_gw = gw_c2.post(f"/confirm/{token}", headers=hdrs)
        assert r_gw.status_code == 200
        assert r_gw.json()["result"] == "expired"


def test_interrupted_incident_recovery_and_idempotency(isolated_env, monkeypatch):
    test_key = "aegis-b10-interrupt-key"
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", test_key)
    monkeypatch.setenv("AEGIS_TARGET", "sim")
    hdrs = {"X-Aegis-Key": test_key}
    inc_id = "inc-b10-mid-crash"
    faults.inject_memory_pressure(inc_id)

    orch_store.init_orchestrator_db()
    orch_store.save_incident_state(
        {
            "incident_id": inc_id,
            "description": "Mid-execution simulated crash",
            "status": "executing_action",
            "event_log": ["[2026-01-01T00:00:00Z] Starting sandboxed execution: restart_service"],
            "proposed_action": {"action_type": "restart_service", "target": "orders", "reasoning": "test"},
            "created_at": "2026-01-01T00:00:00Z",
        }
    )

    re_exec_calls = []
    with (
        patch("orchestrator.main.execute_action_in_sandbox", side_effect=lambda *a, **k: re_exec_calls.append(a)),
        TestClient(orch_main.app) as orch_c,
    ):
        assert re_exec_calls == [], "Interrupted incident must never auto-re-execute on restart"
        r = orch_c.get(f"/incidents/{inc_id}", headers=hdrs)
        assert r.status_code == 200
        st = r.json()
        assert st["status"] == "interrupted"
        assert st["interrupted_from"] == "executing_action"
        assert st["metrics"] is not None
        assert orch_c.post(f"/incidents/{inc_id}/confirm", headers=hdrs).status_code == 409

    # DB-level idempotency key blocks duplicate execution acquisition
    first = orch_store.acquire_execution_record(inc_id, "restart_service", "orders", {})
    second = orch_store.acquire_execution_record(inc_id, "restart_service", "orders", {})
    assert isinstance(first, str) and first
    assert second is None


def test_audit_hash_chain_migration_verify_and_tamper_detection(isolated_env, monkeypatch):
    test_key = "aegis-b10-audit-key"
    svc_key = "aegis-b10-audit-svc-key"
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", test_key)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", svc_key)
    hdrs = {"X-Aegis-Key": test_key}
    svc_hdrs = {"X-Aegis-Key": svc_key}
    gw_db = isolated_env["db_path"]

    # Create a legacy audit_log table (pre-Batch 10, no prev_hash / row_hash columns)
    conn = sqlite3.connect(gw_db)
    conn.execute("DROP TABLE IF EXISTS audit_log")
    conn.execute(
        """
        CREATE TABLE audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            action_type TEXT NOT NULL,
            action_payload TEXT NOT NULL,
            verdict TEXT NOT NULL,
            token TEXT,
            result TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO audit_log (timestamp, action_type, action_payload, verdict, token, result) VALUES (?, ?, ?, ?, ?, ?)",
        ("2026-01-01T00:00:00Z", "restart_service", "{}", "needs-approval", "legacy-raw-tok", "evaluated"),
    )
    conn.execute(
        "INSERT INTO audit_log (timestamp, action_type, action_payload, verdict, token, result) VALUES (?, ?, ?, ?, ?, ?)",
        ("2026-01-01T00:00:01Z", "restart_service", "{}", "approved", "legacy-raw-tok", "confirmed"),
    )
    conn.commit()
    conn.close()

    with TestClient(gw_main.app) as gw_c:
        ev = gw_c.post("/evaluate", json={"action_type": "restart_service", "payload": {"target": "orders"}}, headers=svc_hdrs)
        assert ev.status_code == 200
        tok = ev.json()["token"]
        cf = gw_c.post(f"/confirm/{tok}", headers=hdrs)
        assert cf.status_code == 200

        v_ok = gw_c.get("/audit-log/verify", headers=hdrs)
        assert v_ok.status_code == 200
        assert v_ok.json()["valid"] is True
        assert v_ok.json()["first_broken_id"] is None
        assert v_ok.json()["checked_rows"] == 4

        cli_ok = subprocess.run(
            [sys.executable, "-m", "policy_gateway.verify_audit", "--db", gw_db],
            capture_output=True,
            text=True,
        )
        assert cli_ok.returncode == 0, cli_ok.stdout + cli_ok.stderr
        cli_ok_json = json.loads(cli_ok.stdout)
        assert cli_ok_json["valid"] is True
        assert cli_ok_json["checked_rows"] == 4

        # Tamper with row 2's verdict in SQLite directly
        conn = sqlite3.connect(gw_db)
        conn.execute("UPDATE audit_log SET verdict = 'allow' WHERE id = 2")
        conn.commit()
        conn.close()

        v_bad = gw_c.get("/audit-log/verify", headers=hdrs)
        assert v_bad.status_code == 200
        assert v_bad.json()["valid"] is False
        assert v_bad.json()["first_broken_id"] == 2

        cli_bad = subprocess.run(
            [sys.executable, "-m", "policy_gateway.verify_audit", "--db", gw_db],
            capture_output=True,
            text=True,
        )
        assert cli_bad.returncode == 1
        cli_bad_json = json.loads(cli_bad.stdout)
        assert cli_bad_json["valid"] is False
        assert cli_bad_json["first_broken_id"] == 2


def test_read_endpoints_and_websockets_auth(isolated_env, monkeypatch):
    test_key = "aegis-b10-readauth-key"
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", test_key)
    valid_hdrs = {"X-Aegis-Key": test_key}
    bad_hdrs = {"X-Aegis-Key": "wrong-key"}

    orch_store.init_orchestrator_db()
    orch_store.save_incident_state(
        {
            "incident_id": "inc-b10-auth-read",
            "description": "Read auth test incident",
            "status": "awaiting_approval",
            "approval_token": "never-leak-this-token",
            "event_log": ["ok"],
        }
    )

    with TestClient(gw_main.app) as gw_c, TestClient(orch_main.app) as orch_c:
        # HTTP read endpoints reject missing & wrong key
        for url in ("/incidents", "/incidents/inc-b10-auth-read"):
            assert orch_c.get(url).status_code == 401
            assert orch_c.get(url, headers=bad_hdrs).status_code == 401
            ok = orch_c.get(url, headers=valid_hdrs)
            assert ok.status_code == 200
            assert "never-leak-this-token" not in ok.text

        for url in ("/audit-log", "/audit-log/verify"):
            assert gw_c.get(url).status_code == 401
            assert gw_c.get(url, headers=bad_hdrs).status_code == 401
            assert gw_c.get(url, headers=valid_hdrs).status_code == 200

        # WebSockets reject wrong Origin, URL query keys, and bad first-message key
        for ws_path in ("/ws/incidents", "/ws/incidents/inc-b10-auth-read"):
            with pytest.raises(WebSocketDisconnect):
                with orch_c.websocket_connect(ws_path, headers={"Origin": "https://evil.example.com"}) as ws:
                    ws.receive_text()

            with pytest.raises(WebSocketDisconnect):
                with orch_c.websocket_connect(f"{ws_path}?key={test_key}", headers={"Origin": "http://localhost:5173"}) as ws:
                    ws.receive_text()

            with pytest.raises(WebSocketDisconnect):
                with orch_c.websocket_connect(ws_path, headers={"Origin": "http://localhost:5173"}) as ws:
                    ws.send_text(json.dumps({"x_aegis_key": "wrong-key"}))
                    ws.receive_text()

            with orch_c.websocket_connect(ws_path, headers={"Origin": "http://localhost:5173"}) as ws:
                ws.send_text(json.dumps({"x_aegis_key": test_key}))
                init_msg = json.loads(ws.receive_text())
                assert init_msg["event_type"] == "init"
                assert "never-leak-this-token" not in json.dumps(init_msg)

        # Fail closed when env var unset
        monkeypatch.delenv("AEGIS_APPROVAL_KEY", raising=False)
        assert orch_c.get("/incidents", headers=valid_hdrs).status_code == 401
        assert gw_c.get("/audit-log", headers=valid_hdrs).status_code == 401
