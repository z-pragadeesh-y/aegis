"""Pytest suite for approval key authentication, token redaction, and CORS."""

import json
import os
import threading
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from agents.detective import DetectiveDiagnosis
from agents.remediator import RemediatorAction
from agents.verifier import VerifierResult
import orchestrator.main as orch_main
import policy_gateway.main as gw_main
import sandbox.executor as sandbox_exec
import target_system.api as target_api

TEST_KEY = "aegis-test-approval-secret-9f2c"
TEST_SERVICE_KEY = "aegis-test-service-secret-3c8a"


def _assert_no_token_leak(obj, secret_token: str, context_label: str) -> None:
    serialized = json.dumps(obj)
    assert secret_token not in serialized, f"Leaked literal token in {context_label}: {serialized}"

    def _walk(node, path="root"):
        if isinstance(node, dict):
            assert "approval_token" not in node, f"'approval_token' key present at {path} in {context_label}"
            if path.endswith(".policy_verdict") or "audit_log" in context_label:
                assert "token" not in node, f"'token' key present at {path} in {context_label}"
            for k, v in node.items():
                _walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")

    _walk(obj)


@pytest.fixture
def clients(isolated_env):
    with (
        TestClient(gw_main.app) as gw_client,
        TestClient(orch_main.app) as orch_client,
        TestClient(target_api.app) as target_client,
    ):
        yield {
            "gw": gw_client,
            "orch": orch_client,
            "target": target_client,
            "env": isolated_env,
        }


def test_unset_and_empty_key_fail_closed(clients, monkeypatch):
    gw_client = clients["gw"]
    orch_client = clients["orch"]
    target_client = clients["target"]
    temp_state = clients["env"]["state_path"]

    for env_mode, env_val in [("UNSET", None), ("EMPTY", "")]:
        if env_val is None:
            monkeypatch.delenv("AEGIS_APPROVAL_KEY", raising=False)
            monkeypatch.delenv("AEGIS_SERVICE_KEY", raising=False)
        else:
            monkeypatch.setenv("AEGIS_APPROVAL_KEY", env_val)
            monkeypatch.setenv("AEGIS_SERVICE_KEY", env_val)

        for hdrs in [{}, {"X-Aegis-Key": ""}, {"X-Aegis-Key": TEST_KEY}, {"X-Aegis-Key": TEST_SERVICE_KEY}]:
            assert gw_client.post(
                "/evaluate",
                json={"action_type": "restart_service", "payload": {"target": "orders"}},
                headers=hdrs,
            ).status_code == 401, env_mode
            assert gw_client.post("/confirm/nonexistent", headers=hdrs).status_code == 401, env_mode
            assert orch_client.post("/incidents/nonexistent/confirm", headers=hdrs).status_code == 401, env_mode
            assert orch_client.get("/llm-call-counters", headers=hdrs).status_code == 401, env_mode
            assert target_client.post("/faults/memory_pressure?incident_id=unset-check", headers=hdrs).status_code == 401, env_mode
            assert target_client.post("/reset?incident_id=unset-check", headers=hdrs).status_code == 401, env_mode
            assert target_client.get("/metrics/unset-check", headers=hdrs).status_code == 401, env_mode

    assert not os.path.exists(temp_state), "Rejected fault/reset calls mutated temp state file"


def test_missing_and_wrong_key_rejected_without_forwarding(clients, monkeypatch):
    gw_client = clients["gw"]
    orch_client = clients["orch"]
    target_client = clients["target"]
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", TEST_KEY)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", TEST_SERVICE_KEY)

    eval_r = gw_client.post(
        "/evaluate",
        json={"action_type": "rollback_deploy", "payload": {"target": "orders"}},
        headers={"X-Aegis-Key": TEST_SERVICE_KEY},
    )
    assert eval_r.status_code == 200
    direct_tok = eval_r.json()["token"]
    assert direct_tok

    forwarded = []

    def routed_post(url, *args, **kwargs):
        forwarded.append(url)
        return gw_client.post("/confirm/unexpected")

    wrong_diff_len = "wrong-key"
    wrong_same_len = "X" + TEST_KEY[1:]
    with patch("orchestrator.main.httpx.post", side_effect=routed_post):
        for bad_hdrs in [
            {},
            {"X-Aegis-Key": ""},
            {"X-Aegis-Key": wrong_diff_len},
            {"X-Aegis-Key": wrong_same_len},
            {"X-Aegis-Key": TEST_SERVICE_KEY},
        ]:
            assert gw_client.post(f"/confirm/{direct_tok}", headers=bad_hdrs).status_code == 401
            assert orch_client.post("/incidents/any-inc/confirm", headers=bad_hdrs).status_code == 401
            assert orch_client.get("/llm-call-counters", headers=bad_hdrs).status_code == 401
            assert orch_client.get("/incidents", headers=bad_hdrs).status_code == 401
            assert gw_client.get("/audit-log", headers=bad_hdrs).status_code == 401

        for bad_svc_hdrs in [
            {},
            {"X-Aegis-Key": ""},
            {"X-Aegis-Key": wrong_diff_len},
            {"X-Aegis-Key": TEST_KEY},
        ]:
            assert gw_client.post(
                "/evaluate",
                json={"action_type": "rollback_deploy", "payload": {"target": "orders"}},
                headers=bad_svc_hdrs,
            ).status_code == 401
            assert target_client.post("/faults/cpu_pressure?incident_id=bad", headers=bad_svc_hdrs).status_code == 401
            assert target_client.post("/reset?incident_id=bad", headers=bad_svc_hdrs).status_code == 401
            assert target_client.get("/metrics/bad", headers=bad_svc_hdrs).status_code == 401

    assert len(forwarded) == 0
    with gw_main.get_db_connection() as conn:
        row = conn.execute(
            "SELECT used FROM gateway_tokens WHERE token_hash = ?",
            (gw_main.hash_token(direct_tok),),
        ).fetchone()
    assert row is not None and int(row["used"]) == 0


def test_valid_key_accepted_on_target_and_gateway(clients, monkeypatch):
    gw_client = clients["gw"]
    orch_client = clients["orch"]
    target_client = clients["target"]
    temp_state = clients["env"]["state_path"]
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", TEST_KEY)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", TEST_SERVICE_KEY)
    valid_hdrs = {"X-Aegis-Key": TEST_KEY}
    svc_hdrs = {"X-Aegis-Key": TEST_SERVICE_KEY}

    eval_r = gw_client.post(
        "/evaluate",
        json={"action_type": "rollback_deploy", "payload": {"target": "orders"}},
        headers=svc_hdrs,
    )
    assert eval_r.status_code == 200
    tok = eval_r.json()["token"]

    fault_ok = target_client.post("/faults/cpu_pressure?incident_id=auth-e2e-inc-1", headers=svc_hdrs)
    assert fault_ok.status_code == 200
    assert fault_ok.json()["metrics"]["status"] == "degraded"
    assert os.path.exists(temp_state)

    metrics_ok = target_client.get("/metrics/auth-e2e-inc-1", headers=svc_hdrs)
    assert metrics_ok.status_code == 200
    assert metrics_ok.json()["status"] == "degraded"

    assert orch_client.get("/llm-call-counters", headers=valid_hdrs).status_code == 200

    # Orchestrator proxy endpoints require operator key and forward service key
    def proxy_post(url, *args, **kwargs):
        hdrs = kwargs.get("headers") or {}
        if "/faults/" in url:
            ftype = url.split("/faults/", 1)[1].split("?", 1)[0]
            inc_q = (kwargs.get("params") or {}).get("incident_id", "default")
            return target_client.post(f"/faults/{ftype}?incident_id={inc_q}", headers=hdrs)
        if url.endswith("/reset"):
            inc_q = (kwargs.get("params") or {}).get("incident_id", "default")
            return target_client.post(f"/reset?incident_id={inc_q}", headers=hdrs)
        raise AssertionError(f"Unexpected URL: {url}")

    assert orch_client.post("/target/faults/memory_pressure?incident_id=proxy-inc", headers=svc_hdrs).status_code == 401
    with patch("orchestrator.main.httpx.post", side_effect=proxy_post):
        proxy_fault = orch_client.post("/target/faults/memory_pressure?incident_id=proxy-inc", headers=valid_hdrs)
        assert proxy_fault.status_code == 200
        assert proxy_fault.json()["metrics"]["status"] == "degraded"
        proxy_reset = orch_client.post("/target/reset?incident_id=proxy-inc", headers=valid_hdrs)
        assert proxy_reset.status_code == 200
        assert proxy_reset.json()["metrics"]["status"] == "healthy"

    gw_ok = gw_client.post(f"/confirm/{tok}", headers=valid_hdrs)
    assert gw_ok.status_code == 200
    assert gw_ok.json()["result"] == "approved"

    reset_ok = target_client.post("/reset?incident_id=temp-reset-check", headers=svc_hdrs)
    assert reset_ok.status_code == 200
    assert reset_ok.json()["metrics"]["status"] == "healthy"


def test_orchestrator_forwards_key_and_redacts_tokens_across_all_channels(clients, monkeypatch):
    gw_client = clients["gw"]
    orch_client = clients["orch"]
    target_client = clients["target"]
    temp_state = clients["env"]["state_path"]
    temp_lock = clients["env"]["lock_path"]
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", TEST_KEY)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", TEST_SERVICE_KEY)

    valid_hdrs = {"X-Aegis-Key": TEST_KEY}
    svc_hdrs = {"X-Aegis-Key": TEST_SERVICE_KEY}
    wrong_same_len = "X" + TEST_KEY[1:]
    inc_id = "auth-e2e-inc-ws"

    fault_r = target_client.post(f"/faults/cpu_pressure?incident_id={inc_id}", headers=svc_hdrs)
    assert fault_r.status_code == 200

    forwarded_confirm_calls = []
    forwarded_eval_headers = []
    captured_eval_tokens = []

    def routed_httpx_post(url, *args, **kwargs):
        headers = kwargs.get("headers") or {}
        json_body = kwargs.get("json")
        if url.endswith("/evaluate"):
            forwarded_eval_headers.append(dict(headers))
            resp = gw_client.post("/evaluate", json=json_body, headers=headers)
            body = resp.json()
            if body.get("token"):
                captured_eval_tokens.append(body["token"])
            return resp
        if "/confirm/" in url:
            token_part = url.split("/confirm/", 1)[1]
            forwarded_confirm_calls.append({"token": token_part, "headers": dict(headers)})
            return gw_client.post(f"/confirm/{token_part}", headers=headers)
        raise AssertionError(f"Unexpected httpx.post URL: {url}")

    def temp_sandbox_exec(action_type: str, incident_id: str = "default"):
        sandbox_exec.apply_action_to_state_file(
            action_type=action_type,
            state_file=temp_state,
            lock_file=temp_lock,
            incident_id=incident_id,
        )
        return {"success": True, "exit_code": 0, "error": None}

    fake_diag = DetectiveDiagnosis(root_cause="Simulated CPU spike", confidence=0.95)
    fake_action = RemediatorAction(
        action_type="throttle_process",
        target="orders",
        reasoning="Throttle runaway worker process safely",
    )
    fake_ver = VerifierResult(resolved=True, summary="Metrics healthy", confidence=0.98)

    ws_global_msgs = []
    ws_inc_msgs = []
    ws_errors = []
    gws_ready = threading.Event()
    iws_ready = threading.Event()

    def global_ws_reader():
        try:
            with orch_client.websocket_connect("/ws/incidents") as ws:
                ws.send_json({"x_aegis_key": TEST_KEY})
                ws_global_msgs.append(ws.receive_json())
                gws_ready.set()
                while True:
                    msg = ws.receive_json()
                    ws_global_msgs.append(msg)
                    if msg.get("incident_id") == inc_id and msg.get("status") == "done":
                        break
        except Exception as exc:
            gws_ready.set()
            ws_errors.append(f"global_ws: {exc}")

    def inc_ws_reader():
        try:
            with orch_client.websocket_connect(f"/ws/incidents/{inc_id}") as ws:
                ws.send_json({"x_aegis_key": TEST_KEY})
                iws_ready.set()
                while True:
                    msg = ws.receive_json()
                    ws_inc_msgs.append(msg)
                    if msg.get("status") == "done":
                        break
        except Exception as exc:
            iws_ready.set()
            ws_errors.append(f"inc_ws: {exc}")

    with (
        patch("orchestrator.main.memory_recall", return_value=None),
        patch("orchestrator.main.memory_remember", return_value={"point_id": "mock"}),
        patch("orchestrator.main.analyze_incident", return_value=fake_diag),
        patch("orchestrator.main.propose_remediation", return_value=fake_action),
        patch("orchestrator.main.verify_remediation", return_value=fake_ver),
        patch("orchestrator.main.generate_postmortem", return_value="Resolved cleanly without token."),
        patch("orchestrator.main.execute_action_in_sandbox", side_effect=temp_sandbox_exec),
        patch("orchestrator.main.httpx.post", side_effect=routed_httpx_post),
        patch("agents.remediator.httpx.post", side_effect=routed_httpx_post),
    ):
        t_gws = threading.Thread(target=global_ws_reader, daemon=True)
        t_iws = threading.Thread(target=inc_ws_reader, daemon=True)
        t_gws.start()
        t_iws.start()
        assert gws_ready.wait(timeout=5.0)
        assert iws_ready.wait(timeout=5.0)
        time.sleep(0.1)

        create_resp = orch_client.post(
            "/incidents",
            json={
                "incident_id": inc_id,
                "description": "CPU spike on checkout-api",
                "desired_action_type": "restart_service",
            },
            headers=valid_hdrs,
        )
        assert create_resp.status_code == 200

        deadline = time.time() + 10.0
        awaiting_data = None
        while time.time() < deadline:
            st_resp = orch_client.get(f"/incidents/{inc_id}", headers=valid_hdrs)
            assert st_resp.status_code == 200
            d = st_resp.json()
            if d.get("status") == "awaiting_approval":
                awaiting_data = d
                break
            time.sleep(0.05)

        assert awaiting_data is not None
        assert len(captured_eval_tokens) == 1
        secret_tok = captured_eval_tokens[0]
        import orchestrator.store as orch_store
        app_rec = orch_store.get_approval_record(inc_id)
        assert app_rec is not None and app_rec["token"] == secret_tok and app_rec["status"] == "pending"

        with orch_client.websocket_connect("/ws/incidents") as ws_g_mid:
            ws_g_mid.send_json({"x_aegis_key": TEST_KEY})
            ws_global_msgs.append(ws_g_mid.receive_json())
        with orch_client.websocket_connect(f"/ws/incidents/{inc_id}") as ws_i_mid:
            ws_i_mid.send_json({"x_aegis_key": TEST_KEY})
            ws_inc_msgs.append(ws_i_mid.receive_json())

        _assert_no_token_leak(create_resp.json(), secret_tok, "POST /incidents")
        _assert_no_token_leak(awaiting_data, secret_tok, f"GET /incidents/{inc_id} (awaiting)")
        _assert_no_token_leak(orch_client.get("/incidents", headers=valid_hdrs).json(), secret_tok, "GET /incidents (awaiting)")
        _assert_no_token_leak(gw_client.get("/audit-log", headers=valid_hdrs).json(), secret_tok, "GET /audit-log (awaiting)")

        bad_conf = orch_client.post(f"/incidents/{inc_id}/confirm", headers={"X-Aegis-Key": wrong_same_len})
        assert bad_conf.status_code == 401
        assert len(forwarded_confirm_calls) == 0
        assert orch_client.get(f"/incidents/{inc_id}", headers=valid_hdrs).json().get("status") == "awaiting_approval"

        ok_conf = orch_client.post(f"/incidents/{inc_id}/confirm", headers=valid_hdrs)
        assert ok_conf.status_code == 200
        _assert_no_token_leak(ok_conf.json(), secret_tok, f"POST /incidents/{inc_id}/confirm")
        assert len(forwarded_confirm_calls) == 1
        assert forwarded_confirm_calls[0]["token"] == secret_tok
        assert forwarded_confirm_calls[0]["headers"].get("X-Aegis-Key") == TEST_KEY

        deadline_done = time.time() + 10.0
        done_data = None
        while time.time() < deadline_done:
            d = orch_client.get(f"/incidents/{inc_id}", headers=valid_hdrs).json()
            if d.get("status") == "done":
                done_data = d
                break
            time.sleep(0.05)

        assert done_data is not None
        assert forwarded_eval_headers and forwarded_eval_headers[0].get("X-Aegis-Key") == TEST_SERVICE_KEY
        purged_app = orch_store.get_approval_record(inc_id)
        assert purged_app is not None and purged_app["status"] == "used" and purged_app["token"] == ""
        t_gws.join(timeout=5.0)
        t_iws.join(timeout=5.0)
        assert not t_gws.is_alive() and not t_iws.is_alive()
        assert not ws_errors

        with orch_client.websocket_connect("/ws/incidents") as ws_g_done:
            ws_g_done.send_json({"x_aegis_key": TEST_KEY})
            ws_global_msgs.append(ws_g_done.receive_json())
        with orch_client.websocket_connect(f"/ws/incidents/{inc_id}") as ws_i_done:
            ws_i_done.send_json({"x_aegis_key": TEST_KEY})
            ws_inc_msgs.append(ws_i_done.receive_json())

        _assert_no_token_leak(done_data, secret_tok, f"GET /incidents/{inc_id} (done)")
        _assert_no_token_leak(orch_client.get("/incidents", headers=valid_hdrs).json(), secret_tok, "GET /incidents (done)")
        _assert_no_token_leak(gw_client.get("/audit-log", headers=valid_hdrs).json(), secret_tok, "GET /audit-log (done)")
        assert len(ws_global_msgs) >= 3
        assert len(ws_inc_msgs) >= 4
        for idx, m in enumerate(ws_global_msgs):
            _assert_no_token_leak(m, secret_tok, f"WS /ws/incidents msg[{idx}]")
        for idx, m in enumerate(ws_inc_msgs):
            _assert_no_token_leak(m, secret_tok, f"WS /ws/incidents/{inc_id} msg[{idx}]")


def test_cors_restricted_to_local_dashboard_origin(clients, monkeypatch):
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", TEST_KEY)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", TEST_SERVICE_KEY)
    hdrs_evil = {"Origin": "https://evil.example.com", "X-Aegis-Key": TEST_KEY}
    hdrs_good = {"Origin": "http://localhost:5173", "X-Aegis-Key": TEST_KEY}
    svc_evil = {"Origin": "https://evil.example.com", "X-Aegis-Key": TEST_SERVICE_KEY}
    svc_good = {"Origin": "http://localhost:5173", "X-Aegis-Key": TEST_SERVICE_KEY}
    for name, client, path, h_evil, h_good in [
        ("gateway", clients["gw"], "/audit-log", hdrs_evil, hdrs_good),
        ("orchestrator", clients["orch"], "/incidents", hdrs_evil, hdrs_good),
        ("target_system", clients["target"], "/metrics/default", svc_evil, svc_good),
    ]:
        evil = client.get(path, headers=h_evil)
        assert "access-control-allow-origin" not in evil.headers, name
        good = client.get(path, headers=h_good)
        assert good.headers.get("access-control-allow-origin") == "http://localhost:5173", name
