"""Pytest suite for shared LLM chain, failover, quota skip, action catalog, call counts, and resumable eval."""

import json
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

import agents.detective as detective
import agents.llm as llm_mod
import agents.remediator as remediator
import eval.run_eval as run_eval_mod
import memory_engine.memory as memory_mod
import orchestrator.main as orch_main
import policy_gateway.main as gw_main
import target_system.faults as faults


class _FakeRateLimitError(Exception):
    def __init__(self, msg: str, retry_after=None):
        super().__init__(msg)
        if retry_after is not None:
            self.response = type("Resp", (), {"headers": {"retry-after": str(retry_after)}})()


def _make_completion(content: str, model_id: str):
    msg = type("Message", (), {"content": content})()
    choice = type("Choice", (), {"message": msg})()
    return type("Completion", (), {"choices": [choice], "model": model_id})()


def test_model_chain_default_qwen_discovery_and_env_override(isolated_env, monkeypatch):
    monkeypatch.delenv("AEGIS_MODELS", raising=False)
    llm_mod.reset_llm_state()

    client_with_qwen = type(
        "C1",
        (),
        {
            "models": type(
                "M",
                (),
                {
                    "list": lambda self: type(
                        "L",
                        (),
                        {
                            "data": [
                                type("I", (), {"id": "openai/gpt-oss-20b"})(),
                                type("I", (), {"id": "qwen/qwen3.8-27b"})(),
                                type("I", (), {"id": "meta-llama/llama-prompt-guard-2-22m"})(),
                            ]
                        },
                    )()
                },
            )()
        },
    )()
    assert llm_mod.resolve_model_chain(client_with_qwen, "k1") == [
        "openai/gpt-oss-20b",
        "openai/gpt-oss-120b",
        "qwen/qwen3.8-27b",
    ]

    llm_mod.reset_llm_state()
    client_no_qwen = type(
        "C2",
        (),
        {
            "models": type(
                "M",
                (),
                {"list": lambda self: type("L", (), {"data": [type("I", (), {"id": "openai/gpt-oss-20b"})()]})()},
            )()
        },
    )()
    assert llm_mod.resolve_model_chain(client_no_qwen, "k2") == [
        "openai/gpt-oss-20b",
        "openai/gpt-oss-120b",
    ]

    monkeypatch.setenv("AEGIS_MODELS", "custom/m1, custom/m2")
    assert llm_mod.resolve_model_chain(client_no_qwen, "k2") == ["custom/m1", "custom/m2"]


def test_llm_short_429_waits_and_retries_while_daily_429_skips_until_reset(isolated_env, monkeypatch):
    monkeypatch.setenv("AEGIS_MODELS", "m-primary,m-secondary")
    llm_mod.reset_llm_state()

    calls = []
    sleeps = []

    def fake_create(**kwargs):
        m = kwargs["model"]
        calls.append(m)
        if m == "m-primary" and calls.count("m-primary") == 1:
            raise _FakeRateLimitError("Rate limit reached: TPM limit, please try again in 1.2s", retry_after=1.2)
        return _make_completion(json.dumps({"root_cause": "CPU contention", "confidence": 0.91}), m)

    fake_client = type(
        "FakeClient",
        (),
        {"chat": type("Chat", (), {"completions": type("Comp", (), {"create": staticmethod(fake_create)})()})()},
    )()

    with (
        patch("agents.llm.groq.Groq", return_value=fake_client),
        patch("agents.llm.time.sleep", side_effect=lambda s: sleeps.append(s)),
    ):
        diag = detective.analyze_incident({"cpu_percent": 95.0}, api_key="k-rpm")

    assert diag.root_cause == "CPU contention"
    assert calls == ["m-primary", "m-primary"]
    assert len(sleeps) == 1 and sleeps[0] > 0.0
    assert llm_mod.get_last_model_used() == "m-primary"

    # Now test daily quota 429 skips m-primary immediately and skips it on subsequent calls
    calls.clear()
    sleeps.clear()
    llm_mod.reset_llm_state()

    def daily_create(**kwargs):
        m = kwargs["model"]
        calls.append(m)
        if m == "m-primary":
            raise _FakeRateLimitError(
                "Error code: 429 - requests per day (RPD): Limit 100, Used 100, please try again in 2h15m",
                retry_after=8100,
            )
        return _make_completion(json.dumps({"root_cause": "Memory leak", "confidence": 0.93}), m)

    fake_daily_client = type(
        "FakeDailyClient",
        (),
        {"chat": type("Chat", (), {"completions": type("Comp", (), {"create": staticmethod(daily_create)})()})()},
    )()

    with (
        patch("agents.llm.groq.Groq", return_value=fake_daily_client),
        patch("agents.llm.time.sleep", side_effect=lambda s: sleeps.append(s)),
    ):
        diag1 = detective.analyze_incident({"memory_percent": 95.0}, api_key="k-rpd")
        assert diag1.root_cause == "Memory leak"
        assert llm_mod.get_last_model_used() == "m-secondary"
        assert calls == ["m-primary", "m-secondary"]
        assert sleeps == []

        # Next call must skip m-primary completely without invoking completions.create on it
        calls.clear()
        diag2 = detective.analyze_incident({"memory_percent": 94.0}, api_key="k-rpd")
        assert diag2.root_cause == "Memory leak"
        assert calls == ["m-secondary"]
        assert llm_mod.is_model_daily_exhausted("m-primary") is True


def test_llm_all_models_exhausted_fails_clearly(isolated_env, monkeypatch):
    monkeypatch.setenv("AEGIS_MODELS", "m1,m2")
    llm_mod.reset_llm_state()

    def always_fail(**kwargs):
        raise _FakeRateLimitError("429 requests per day (RPD): Limit 100, Used 100")

    fake_client = type(
        "FailClient",
        (),
        {"chat": type("Chat", (), {"completions": type("Comp", (), {"create": staticmethod(always_fail)})()})()},
    )()

    with patch("agents.llm.groq.Groq", return_value=fake_client):
        with pytest.raises(RuntimeError) as exc_info:
            detective.analyze_incident({"cpu_percent": 92.0}, api_key="k-fail")

    msg = str(exc_info.value)
    assert "all models in chain ['m1', 'm2'] exhausted" in msg


def test_remediator_action_catalog_has_all_actions_and_no_fault_names():
    catalog_low = remediator.ACTION_CATALOG.lower()
    expected_actions = [
        "restart_service",
        "restart_instance",
        "replace_instance",
        "throttle_process",
        "reroute_traffic",
        "trigger_circuit_breaker",
        "rollback_deploy",
    ]
    for act in expected_actions:
        assert act in catalog_low
    assert "least disruptive" in catalog_low

    forbidden_fault_names = [
        "memory_pressure",
        "cpu_pressure",
        "latency_injection",
        "packet_loss",
        "pod_failure",
        "connection_pool",
    ]
    for fname in forbidden_fault_names:
        assert fname not in catalog_low


def test_orchestrator_llm_call_counts_cold_vs_memory_path(isolated_env, monkeypatch):
    test_key = "aegis-batch5-callcount-key"
    svc_key = "aegis-batch5-svc-key"
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", test_key)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", svc_key)
    monkeypatch.setenv("GROQ_API_KEY", "mock-groq-key")
    monkeypatch.setenv("AEGIS_SANDBOX_MODE", "host")
    monkeypatch.delenv("AEGIS_VERIFIER_LLM", raising=False)
    monkeypatch.setenv("AEGIS_MODELS", "mock-20b")

    qdrant_dir = isolated_env["tmp_path"] / "callcount_qdrant"
    qdrant_dir.mkdir(parents=True, exist_ok=True)
    temp_qc = QdrantClient(path=str(qdrant_dir))
    memory_mod.ensure_collection_exists(temp_qc)
    monkeypatch.setattr(memory_mod, "_qdrant_client_instance", temp_qc)
    monkeypatch.setattr(memory_mod, "get_qdrant_client", lambda force_new=False: temp_qc)

    llm_api_calls = []

    def scripted_create(**kwargs):
        msgs = kwargs.get("messages") or []
        sys_txt = (msgs[0].get("content") or "").lower()
        llm_api_calls.append({"model": kwargs["model"], "sys": sys_txt[:40]})
        if "detective" in sys_txt:
            return _make_completion(
                json.dumps(
                    {
                        "root_cause_service": "orders",
                        "root_cause": "Worker thread CPU contention",
                        "evidence": [
                            {
                                "service": "system",
                                "source": "metric",
                                "quote_or_field": "cpu_percent",
                                "why": "CPU saturation observed",
                            }
                        ],
                        "affected_services": ["orders"],
                        "confidence": "high",
                        "alternatives": [],
                    }
                ),
                kwargs["model"],
            )
        if "remediator" in sys_txt:
            return _make_completion(
                json.dumps({"action_type": "throttle_process", "target": "orders", "reasoning": "Throttle CPU"}),
                kwargs["model"],
            )
        if "communicator" in sys_txt:
            return _make_completion("Throttled runaway worker; CPU returned to baseline.", kwargs["model"])
        raise AssertionError(f"Unexpected Verifier LLM call when AEGIS_VERIFIER_LLM=0: {sys_txt}")

    fake_client = type(
        "ScriptedClient",
        (),
        {"chat": type("Chat", (), {"completions": type("Comp", (), {"create": staticmethod(scripted_create)})()})()},
    )()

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

        try:
            with (
                patch("agents.llm.groq.Groq", return_value=fake_client),
                patch("orchestrator.main.httpx.post", side_effect=routed_post),
                patch("agents.remediator.httpx.post", side_effect=routed_post),
            ):
                hdrs = {"X-Aegis-Key": test_key}
                desc = "Shared production checkout degradation alert"

                # 1) Cold path -> 3 LLM calls (Detective=1, Remediator=1, Verifier=0, Communicator=1)
                inc_cold = "inc-b5-cold-1"
                faults.inject_cpu_pressure(inc_cold)
                assert orch_client.get("/llm-call-counters").status_code == 401
                c_before = orch_client.get("/llm-call-counters", headers=hdrs).json()
                assert orch_client.post("/incidents", json={"incident_id": inc_cold, "description": desc}, headers=hdrs).status_code == 200

                deadline = time.time() + 30.0
                st_pre = {}
                while time.time() < deadline:
                    st_pre = orch_client.get(f"/incidents/{inc_cold}", headers=hdrs).json()
                    if st_pre.get("status") in ("awaiting_approval", "failed", "done"):
                        break
                    time.sleep(0.02)
                assert st_pre.get("status") == "awaiting_approval", f"Unexpected pre-confirm state: {st_pre}"
                assert orch_client.post(f"/incidents/{inc_cold}/confirm", headers=hdrs).status_code == 200

                cold_final = None
                deadline = time.time() + 10.0
                while time.time() < deadline:
                    st = orch_client.get(f"/incidents/{inc_cold}", headers=hdrs).json()
                    if st.get("status") == "done":
                        cold_final = st
                        break
                    time.sleep(0.02)
                assert cold_final is not None

                c_after = orch_client.get("/llm-call-counters", headers=hdrs).json()
                assert c_after["detective_calls"] - c_before["detective_calls"] == 1
                assert c_after["remediator_calls"] - c_before["remediator_calls"] == 1
                assert c_after["verifier_calls"] - c_before["verifier_calls"] == 0
                assert c_after["communicator_calls"] - c_before["communicator_calls"] == 1
                assert len(llm_api_calls) == 3
                assert any("Verifier result (model=deterministic)" in e for e in cold_final["event_log"])

                # 2) Memory fast path -> 1 LLM call (Detective=0, Remediator=0, Verifier=0, Communicator=1)
                llm_api_calls.clear()
                inc_mem = "inc-b5-mem-1"
                faults.inject_cpu_pressure(inc_mem)
                m_before = orch_client.get("/llm-call-counters", headers=hdrs).json()
                assert orch_client.post("/incidents", json={"incident_id": inc_mem, "description": desc}, headers=hdrs).status_code == 200

                deadline = time.time() + 10.0
                while time.time() < deadline:
                    if orch_client.get(f"/incidents/{inc_mem}", headers=hdrs).json().get("status") == "awaiting_approval":
                        break
                    time.sleep(0.02)
                assert orch_client.post(f"/incidents/{inc_mem}/confirm", headers=hdrs).status_code == 200

                mem_final = None
                deadline = time.time() + 10.0
                while time.time() < deadline:
                    st = orch_client.get(f"/incidents/{inc_mem}", headers=hdrs).json()
                    if st.get("status") == "done":
                        mem_final = st
                        break
                    time.sleep(0.02)
                assert mem_final is not None

                m_after = orch_client.get("/llm-call-counters", headers=hdrs).json()
                assert m_after["detective_calls"] - m_before["detective_calls"] == 0
                assert m_after["remediator_calls"] - m_before["remediator_calls"] == 0
                assert m_after["verifier_calls"] - m_before["verifier_calls"] == 0
                assert m_after["communicator_calls"] - m_before["communicator_calls"] == 1
                assert len(llm_api_calls) == 1
        finally:
            temp_qc.close()


def test_eval_resumable_checkpoint_and_daily_budget_not_run(tmp_path):
    ckpt = str(tmp_path / "ckpt.jsonl")
    done_rec = {
        "run_key": "cold:1:memory_pressure",
        "split": "cold",
        "run_index": 1,
        "fault": "memory_pressure",
        "status": "done",
        "verified_resolved": True,
        "action_correct": True,
        "diagnosis_correct": True,
        "recall_hit": False,
        "false_recall": False,
        "llm_call_counts": {"detective": 1, "remediator": 1, "verifier": 0, "communicator": 1, "total": 3},
        "llm_calls_detail": [{"success": True, "answered_model": "openai/gpt-oss-20b"}],
        "llm_failures": [],
        "rate_limit_retries": 0,
        "timing": {"post_to_awaiting_seconds": 1.0, "confirm_to_done_seconds": 2.0, "total_machine_seconds": 3.0},
    }
    not_run_rec = run_eval_mod.make_not_run_record(
        "cold", "cold:1:cpu_pressure", 2, "cpu_pressure", False, "daily_budget_reached"
    )
    run_eval_mod.append_checkpoint(ckpt, "run", done_rec["run_key"], done_rec)
    run_eval_mod.append_checkpoint(ckpt, "run", not_run_rec["run_key"], not_run_rec)

    loaded_runs, _ = run_eval_mod.load_checkpoint(ckpt)
    assert "cold:1:memory_pressure" in loaded_runs
    assert "cold:1:cpu_pressure" not in loaded_runs

    summary = run_eval_mod.summarize_split([done_rec, not_run_rec])
    assert summary["total_planned_runs"] == 2
    assert summary["completed_runs"] == 1
    assert summary["not_run_count"] == 1
    assert summary["failed_runs_count"] == 0
    assert summary["verified_resolved"] == 1


def test_llm_400_json_validate_or_truncation_retries_once_then_falls_back_or_fails_closed(isolated_env, monkeypatch):
    monkeypatch.setenv("AEGIS_MODELS", "m-primary,m-secondary")
    llm_mod.reset_llm_state()

    class _FakeBadRequestError(Exception):
        pass

    # 1) Retries once on m-primary on 400 json_validate_failed and succeeds without hitting m-secondary
    calls1 = []

    def retry_recovers(**kwargs):
        calls1.append(kwargs["model"])
        if len(calls1) == 1:
            raise _FakeBadRequestError("Error code: 400 - {'error': {'code': 'json_validate_failed', 'message': 'Failed to validate JSON'}}")
        return _make_completion(json.dumps({"root_cause": "Orders KeyError", "confidence": 0.9}), kwargs["model"])

    cli1 = type("C1", (), {"chat": type("Chat", (), {"completions": type("Comp", (), {"create": staticmethod(retry_recovers)})()})()})()
    with patch("agents.llm.groq.Groq", return_value=cli1), patch("agents.llm.time.sleep"):
        diag1 = detective.analyze_incident({"cpu_percent": 20.0}, api_key="k1")
    assert diag1.root_cause == "Orders KeyError"
    assert calls1 == ["m-primary", "m-primary"]

    # 2) Truncation error retries once on m-primary then falls back to m-secondary and succeeds
    calls2 = []

    def trunc_then_fallback(**kwargs):
        m = kwargs["model"]
        calls2.append(m)
        if m == "m-primary":
            raise _FakeBadRequestError("Error code: 400 - Failed to generate JSON: max completion tokens reached")
        return _make_completion(json.dumps({"root_cause": "Store slow", "confidence": 0.85}), m)

    cli2 = type("C2", (), {"chat": type("Chat", (), {"completions": type("Comp", (), {"create": staticmethod(trunc_then_fallback)})()})()})()
    with patch("agents.llm.groq.Groq", return_value=cli2), patch("agents.llm.time.sleep"):
        diag2 = detective.analyze_incident({"cpu_percent": 20.0}, api_key="k2")
    assert diag2.root_cause == "Store slow"
    assert calls2 == ["m-primary", "m-primary", "m-secondary"]

    # 3) Always failing 400 across all models retries once per model and fails closed
    calls3 = []

    def always_400(**kwargs):
        calls3.append(kwargs["model"])
        raise _FakeBadRequestError("Error code: 400 - {'error': {'code': 'json_validate_failed'}}")

    cli3 = type("C3", (), {"chat": type("Chat", (), {"completions": type("Comp", (), {"create": staticmethod(always_400)})()})()})()
    with patch("agents.llm.groq.Groq", return_value=cli3), patch("agents.llm.time.sleep"):
        with pytest.raises(RuntimeError, match="exhausted"):
            detective.analyze_incident({"cpu_percent": 20.0}, api_key="k3")
    assert calls3 == ["m-primary", "m-primary", "m-secondary", "m-secondary"]
