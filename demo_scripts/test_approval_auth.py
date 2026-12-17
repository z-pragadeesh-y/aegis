import os
import sys
import gc
import json
import time
import tempfile
import threading
from unittest.mock import patch

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


def assert_no_token_leak(obj, secret_token: str, context_label: str):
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


def run_approval_auth_tests():
    print("=== Aegis Approval Auth & Token Redaction Test Suite ===")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        temp_db = os.path.join(tmpdir, "test_audit.db")
        temp_state = os.path.join(tmpdir, "test_state.json")
        temp_lock = temp_state + ".lock"

        orig_approval_key = os.environ.get("AEGIS_APPROVAL_KEY")
        orig_sqlite_path = os.environ.get("SQLITE_DB_PATH")
        os.environ["SQLITE_DB_PATH"] = temp_db
        os.environ.pop("AEGIS_APPROVAL_KEY", None)

        try:
            # Prevent reading real .env during isolated test run
            with patch("dotenv.load_dotenv", return_value=False):
                from fastapi.testclient import TestClient
                import policy_gateway.main as gw_main
                import orchestrator.main as orch_main
                import target_system.api as target_api
                import target_system.stub_metrics as stub_metrics
                import sandbox.executor as sandbox_exec
                from agents.detective import DetectiveDiagnosis
                from agents.remediator import RemediatorAction
                from agents.verifier import VerifierResult

                assert os.path.normpath(gw_main.DB_PATH) == os.path.normpath(temp_db), (
                    f"Expected temp DB_PATH {temp_db}, got {gw_main.DB_PATH}"
                )

                # Isolate state file & lock file completely to temp dir
                with (
                    patch.object(stub_metrics, "STATE_FILE_PATH", temp_state),
                    patch.object(stub_metrics, "LOCK_FILE_PATH", temp_lock),
                    patch.object(sandbox_exec, "STATE_HOST_PATH", temp_state),
                    TestClient(gw_main.app) as gw_client,
                    TestClient(orch_main.app) as orch_client,
                    TestClient(target_api.app) as target_client,
                ):

                    test_key = "aegis-test-approval-secret-9f2c"
                    wrong_key_diff_len = "wrong-key"
                    wrong_key_same_len = "X" + test_key[1:]

                    # Helper: forward gateway HTTP calls from orchestrator/remediator to in-process gw_client
                    forwarded_confirm_calls = []
                    captured_eval_tokens = []

                    def routed_httpx_post(url, *args, **kwargs):
                        headers = kwargs.get("headers") or {}
                        json_body = kwargs.get("json")
                        if url.endswith("/evaluate"):
                            resp = gw_client.post("/evaluate", json=json_body, headers=headers)
                            try:
                                body = resp.json()
                                if body.get("token"):
                                    captured_eval_tokens.append(body["token"])
                            except Exception:
                                pass
                            return resp
                        if "/confirm/" in url:
                            token_part = url.split("/confirm/", 1)[1]
                            forwarded_confirm_calls.append({"token": token_part, "headers": dict(headers)})
                            return gw_client.post(f"/confirm/{token_part}", headers=headers)
                        raise AssertionError(f"Unexpected httpx.post URL in test: {url}")

                    # Force host execution against temp_state even if docker package exists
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
                        target="checkout-api",
                        reasoning="Throttle runaway worker process safely",
                    )
                    fake_ver = VerifierResult(resolved=True, summary="Metrics healthy", confidence=0.98)

                    # ---------------------------------------------------------
                    # 1. Unset env & empty env fail closed across all endpoints
                    # ---------------------------------------------------------
                    for env_mode, env_val in [("UNSET", None), ("EMPTY", "")]:
                        if env_val is None:
                            os.environ.pop("AEGIS_APPROVAL_KEY", None)
                        else:
                            os.environ["AEGIS_APPROVAL_KEY"] = env_val

                        eval_r = gw_client.post(
                            "/evaluate",
                            json={"action_type": "restart_service", "payload": {"target": "checkout"}},
                        )
                        assert eval_r.status_code == 200
                        tok = eval_r.json()["token"]
                        assert tok

                        for hdrs in [{}, {"X-Aegis-Key": ""}, {"X-Aegis-Key": test_key}]:
                            r_gw = gw_client.post(f"/confirm/{tok}", headers=hdrs)
                            assert r_gw.status_code == 401, f"Gateway accepted under {env_mode} env with {hdrs}"

                            r_orch = orch_client.post("/incidents/nonexistent/confirm", headers=hdrs)
                            assert r_orch.status_code == 401, f"Orchestrator accepted under {env_mode} env with {hdrs}"

                            r_fault = target_client.post("/faults/memory_pressure?incident_id=unset-check", headers=hdrs)
                            assert r_fault.status_code == 401, f"/faults accepted under {env_mode} env with {hdrs}"

                            r_reset = target_client.post("/reset?incident_id=unset-check", headers=hdrs)
                            assert r_reset.status_code == 401, f"/reset accepted under {env_mode} env with {hdrs}"

                    assert not os.path.exists(temp_state), "Rejected fault/reset calls mutated temp state file"
                    gw_main.pending_tokens.clear()
                    print("[PASS] Case 1: Unset and empty AEGIS_APPROVAL_KEY fail closed (401) on all protected endpoints")

                    # ---------------------------------------------------------
                    # 2. Missing key & wrong key rejected; no gateway forwarding
                    # ---------------------------------------------------------
                    os.environ["AEGIS_APPROVAL_KEY"] = test_key

                    eval_r2 = gw_client.post(
                        "/evaluate",
                        json={"action_type": "rollback_deploy", "payload": {"target": "checkout"}},
                    )
                    assert eval_r2.status_code == 200
                    direct_tok = eval_r2.json()["token"]
                    assert direct_tok

                    with patch("orchestrator.main.httpx.post", side_effect=routed_httpx_post):
                        for bad_hdrs in [
                            {},
                            {"X-Aegis-Key": ""},
                            {"X-Aegis-Key": wrong_key_diff_len},
                            {"X-Aegis-Key": wrong_key_same_len},
                        ]:
                            assert gw_client.post(f"/confirm/{direct_tok}", headers=bad_hdrs).status_code == 401
                            assert orch_client.post("/incidents/any-inc/confirm", headers=bad_hdrs).status_code == 401
                            assert target_client.post("/faults/cpu_pressure?incident_id=bad", headers=bad_hdrs).status_code == 401
                            assert target_client.post("/reset?incident_id=bad", headers=bad_hdrs).status_code == 401

                    assert len(forwarded_confirm_calls) == 0, "Orchestrator forwarded /confirm despite rejected caller key"
                    assert direct_tok in gw_main.pending_tokens, "Pending token was consumed on rejected /confirm"
                    print("[PASS] Case 2: Missing and wrong X-Aegis-Key headers rejected (401) without forwarding")

                    # ---------------------------------------------------------
                    # 3. Correct key accepted on Target System & Gateway direct
                    # ---------------------------------------------------------
                    valid_hdrs = {"X-Aegis-Key": test_key}
                    inc_id = "auth-e2e-inc-1"

                    fault_ok = target_client.post(f"/faults/cpu_pressure?incident_id={inc_id}", headers=valid_hdrs)
                    assert fault_ok.status_code == 200
                    assert fault_ok.json()["metrics"]["status"] == "degraded"
                    assert os.path.exists(temp_state), "Expected temp state file to exist after valid fault injection"

                    gw_ok = gw_client.post(f"/confirm/{direct_tok}", headers=valid_hdrs)
                    assert gw_ok.status_code == 200
                    assert gw_ok.json()["result"] == "approved"

                    reset_ok = target_client.post("/reset?incident_id=temp-reset-check", headers=valid_hdrs)
                    assert reset_ok.status_code == 200
                    assert reset_ok.json()["metrics"]["status"] == "healthy"
                    print("[PASS] Case 3: Correct X-Aegis-Key accepted on /faults, /reset, and direct /confirm/{token}")

                    # ---------------------------------------------------------
                    # 4. E2E no-LLM flow: WebSocket + all reads redact token,
                    #    orchestrator forwards X-Aegis-Key only after caller passes
                    # ---------------------------------------------------------
                    ws_global_msgs = []
                    ws_inc_msgs = []
                    ws_errors = []
                    gws_ready = threading.Event()
                    iws_ready = threading.Event()

                    def global_ws_reader():
                        try:
                            with orch_client.websocket_connect("/ws/incidents") as ws:
                                init_msg = ws.receive_json()
                                ws_global_msgs.append(init_msg)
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
                        patch("httpx.post", side_effect=routed_httpx_post),
                    ):
                        t_gws = threading.Thread(target=global_ws_reader, daemon=True)
                        t_iws = threading.Thread(target=inc_ws_reader, daemon=True)
                        t_gws.start()
                        t_iws.start()
                        assert gws_ready.wait(timeout=5.0), "Global WS did not connect"
                        assert iws_ready.wait(timeout=5.0), "Incident WS did not connect"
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
                            st_resp = orch_client.get(f"/incidents/{inc_id}")
                            assert st_resp.status_code == 200
                            d = st_resp.json()
                            if d.get("status") == "awaiting_approval":
                                awaiting_data = d
                                break
                            time.sleep(0.05)

                        assert awaiting_data is not None, "Incident never reached awaiting_approval"
                        assert len(captured_eval_tokens) == 1
                        secret_tok = captured_eval_tokens[0]
                        assert orch_main.approval_tokens.get(inc_id) == secret_tok

                        # Snapshot init WebSocket frames while awaiting_approval too
                        with orch_client.websocket_connect("/ws/incidents") as ws_g_mid:
                            ws_global_msgs.append(ws_g_mid.receive_json())
                        with orch_client.websocket_connect(f"/ws/incidents/{inc_id}") as ws_i_mid:
                            ws_inc_msgs.append(ws_i_mid.receive_json())

                        # Check every read endpoint BEFORE confirmation
                        assert_no_token_leak(create_resp.json(), secret_tok, "POST /incidents")
                        assert_no_token_leak(awaiting_data, secret_tok, f"GET /incidents/{inc_id} (awaiting)")
                        assert_no_token_leak(orch_client.get("/incidents").json(), secret_tok, "GET /incidents (awaiting)")
                        assert_no_token_leak(gw_client.get("/audit-log").json(), secret_tok, "GET /audit-log (awaiting)")

                        # Wrong key on REAL awaiting incident must reject and NOT forward
                        bad_conf = orch_client.post(f"/incidents/{inc_id}/confirm", headers={"X-Aegis-Key": wrong_key_same_len})
                        assert bad_conf.status_code == 401
                        assert len(forwarded_confirm_calls) == 0, "Orchestrator forwarded confirm with invalid key"
                        assert orch_client.get(f"/incidents/{inc_id}").json().get("status") == "awaiting_approval"

                        # Correct key on /incidents/{inc_id}/confirm succeeds and forwards key to Gateway
                        ok_conf = orch_client.post(f"/incidents/{inc_id}/confirm", headers=valid_hdrs)
                        assert ok_conf.status_code == 200
                        assert_no_token_leak(ok_conf.json(), secret_tok, f"POST /incidents/{inc_id}/confirm")
                        assert len(forwarded_confirm_calls) == 1
                        assert forwarded_confirm_calls[0]["token"] == secret_tok
                        assert forwarded_confirm_calls[0]["headers"].get("X-Aegis-Key") == test_key

                        # Wait for done
                        deadline_done = time.time() + 10.0
                        done_data = None
                        while time.time() < deadline_done:
                            d = orch_client.get(f"/incidents/{inc_id}").json()
                            if d.get("status") == "done":
                                done_data = d
                                break
                            time.sleep(0.05)

                        assert done_data is not None, "Incident did not reach done state"
                        t_gws.join(timeout=5.0)
                        t_iws.join(timeout=5.0)
                        assert not t_gws.is_alive() and not t_iws.is_alive(), f"WS listeners did not finish: {ws_errors}"
                        assert not ws_errors, f"WebSocket reader errors: {ws_errors}"

                        # Snapshot post-done WS init frames
                        with orch_client.websocket_connect("/ws/incidents") as ws_g_done:
                            ws_global_msgs.append(ws_g_done.receive_json())
                        with orch_client.websocket_connect(f"/ws/incidents/{inc_id}") as ws_i_done:
                            ws_inc_msgs.append(ws_i_done.receive_json())

                        # Verify token absent from ALL read endpoints and ALL WebSocket payloads
                        assert_no_token_leak(done_data, secret_tok, f"GET /incidents/{inc_id} (done)")
                        assert_no_token_leak(orch_client.get("/incidents").json(), secret_tok, "GET /incidents (done)")
                        assert_no_token_leak(gw_client.get("/audit-log").json(), secret_tok, "GET /audit-log (done)")
                        assert len(ws_global_msgs) >= 3
                        assert len(ws_inc_msgs) >= 4
                        for idx, m in enumerate(ws_global_msgs):
                            assert_no_token_leak(m, secret_tok, f"WS /ws/incidents msg[{idx}]")
                        for idx, m in enumerate(ws_inc_msgs):
                            assert_no_token_leak(m, secret_tok, f"WS /ws/incidents/{inc_id} msg[{idx}]")

                    print("[PASS] Case 4: Orchestrator forwarded key after auth; token absent from all reads, logs & WebSockets")

                    # ---------------------------------------------------------
                    # 5. CORS restricted to local dashboard origin only
                    # ---------------------------------------------------------
                    for name, c, path in [
                        ("gateway", gw_client, "/audit-log"),
                        ("orchestrator", orch_client, "/incidents"),
                        ("target_system", target_client, "/metrics/default"),
                    ]:
                        evil = c.get(path, headers={"Origin": "https://evil.example.com"})
                        assert "access-control-allow-origin" not in evil.headers, (
                            f"{name} allowed untrusted origin: {evil.headers}"
                        )
                        good = c.get(path, headers={"Origin": "http://localhost:5173"})
                        assert good.headers.get("access-control-allow-origin") == "http://localhost:5173", (
                            f"{name} rejected local dashboard origin: {good.headers}"
                        )

                    print("[PASS] Case 5: CORS allows local dashboard origin only across all 3 APIs")

        finally:
            gc.collect()
            if orig_approval_key is None:
                os.environ.pop("AEGIS_APPROVAL_KEY", None)
            else:
                os.environ["AEGIS_APPROVAL_KEY"] = orig_approval_key
            if orig_sqlite_path is None:
                os.environ.pop("SQLITE_DB_PATH", None)
            else:
                os.environ["SQLITE_DB_PATH"] = orig_sqlite_path

    print("\nALL 5 APPROVAL AUTH & TOKEN REDACTION TESTS PASSED!")


if __name__ == "__main__":
    run_approval_auth_tests()
