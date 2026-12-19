"""Pytest suite for Policy Gateway AST evaluator, rule verdicts, and token lifecycle."""

import time

import pytest
from fastapi.testclient import TestClient

from policy_gateway.expression_evaluator import ExpressionSecurityError, evaluate_condition
import policy_gateway.main as gw_main

TEST_KEY = "test-policy-gateway-key"
TEST_SERVICE_KEY = "test-policy-service-key"
SVC_HDRS = {"X-Aegis-Key": TEST_SERVICE_KEY}


@pytest.fixture
def gw_client(isolated_env, monkeypatch):
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", TEST_KEY)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", TEST_SERVICE_KEY)
    with TestClient(gw_main.app) as client:
        yield client


def test_read_logs_auto_approved(gw_client):
    resp = gw_client.post(
        "/evaluate",
        json={"action_type": "read_logs", "payload": {"target": "auth-service"}},
        headers=SVC_HDRS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["verdict"] == "auto-approve"
    assert data["deciding_rule"] == "readonly-auto-approve"


def test_restart_service_needs_approval_and_confirm_approves(gw_client):
    resp = gw_client.post(
        "/evaluate",
        json={"action_type": "restart_service", "payload": {"target": "orders", "service": "payment"}},
        headers=SVC_HDRS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["verdict"] == "needs-approval"
    assert data.get("token")

    confirm_resp = gw_client.post(
        f"/confirm/{data['token']}",
        headers={"X-Aegis-Key": TEST_KEY},
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json()["result"] == "approved"


def test_delete_database_denied(gw_client):
    resp = gw_client.post(
        "/evaluate",
        json={"action_type": "delete_database", "payload": {"db": "production"}},
        headers=SVC_HDRS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["verdict"] == "deny"
    assert data["deciding_rule"] == "destructive-deny"


def test_unknown_action_fail_closed_deny(gw_client):
    resp = gw_client.post(
        "/evaluate",
        json={"action_type": "launch_nuke", "payload": {}},
        headers=SVC_HDRS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["verdict"] == "deny"
    assert data["deciding_rule"] == "default-deny-fail-closed"


def test_throttle_process_token_expires_after_ttl(gw_client, monkeypatch):
    monkeypatch.setattr(gw_main, "APPROVAL_TOKEN_TTL_SECONDS", 0.1)
    resp = gw_client.post(
        "/evaluate",
        json={"action_type": "throttle_process", "payload": {"target": "orders", "pid": 1234}},
        headers=SVC_HDRS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["verdict"] == "needs-approval"
    assert data.get("token")

    time.sleep(0.25)
    confirm_resp = gw_client.post(
        f"/confirm/{data['token']}",
        headers={"X-Aegis-Key": TEST_KEY},
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json()["result"] == "expired"


def test_replace_instance_needs_approval_and_confirms(gw_client):
    resp = gw_client.post(
        "/evaluate",
        json={"action_type": "replace_instance", "payload": {"target": "store", "instance_id": "inst-123"}},
        headers=SVC_HDRS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["verdict"] == "needs-approval"
    assert data["deciding_rule"] == "risky-needs-approval"
    assert data.get("token")

    confirm_resp = gw_client.post(
        f"/confirm/{data['token']}",
        headers={"X-Aegis-Key": TEST_KEY},
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json()["result"] == "approved"


def test_rollback_deploy_needs_approval_and_confirms(gw_client):
    resp = gw_client.post(
        "/evaluate",
        json={"action_type": "rollback_deploy", "payload": {"target": "orders", "target_app": "checkout-api"}},
        headers=SVC_HDRS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["verdict"] == "needs-approval"
    assert data["deciding_rule"] == "risky-needs-approval"
    assert data.get("token")

    confirm_resp = gw_client.post(
        f"/confirm/{data['token']}",
        headers={"X-Aegis-Key": TEST_KEY},
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json()["result"] == "approved"


def test_expression_evaluator_blocks_disallowed_ast_node():
    malicious_condition = '__import__("os").system("calc")'
    context = {"action": {"type": "read_logs"}}
    with pytest.raises(ExpressionSecurityError):
        evaluate_condition(malicious_condition, context)


def test_unknown_and_loadgen_targets_denied_by_gateway(gw_client):
    for bad_target in ("loadgen", "unknown-svc", ""):
        resp = gw_client.post(
            "/evaluate",
            json={"action_type": "restart_service", "payload": {"target": bad_target}},
            headers=SVC_HDRS,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["verdict"] == "deny"
        assert data["deciding_rule"] == "unknown-target-deny"
