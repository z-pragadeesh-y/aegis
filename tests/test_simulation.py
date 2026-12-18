"""Pytest suite for fault-aware simulation, leakage prevention, memory discrimination, and verifier override."""

import copy
import json
import sys
from unittest.mock import patch

from qdrant_client import QdrantClient

from agents.detective import DetectiveDiagnosis
from agents.remediator import RemediatorAction
import agents.remediator as remediator
import agents.verifier as verifier
import memory_engine.memory as memory_mod
import orchestrator.main as orch_main
import sandbox.execute_action as execute_action
import sandbox.executor as executor
import target_system.faults as faults
import target_system.stub_metrics as stub_metrics

EXPECTED_FIXES = {
    "memory_pressure": {"restart_service", "restart_instance"},
    "cpu_pressure": {"throttle_process"},
    "latency_injection": {"trigger_circuit_breaker", "reroute_traffic"},
    "packet_loss": {"reroute_traffic"},
    "pod_failure": {"restart_instance", "replace_instance"},
    "connection_pool": {"restart_service", "rollback_deploy"},
}

FAULT_NAMES = list(EXPECTED_FIXES.keys())

FAULT_INJECTORS = {
    "memory_pressure": faults.inject_memory_pressure,
    "cpu_pressure": faults.inject_cpu_pressure,
    "latency_injection": faults.inject_latency_injection,
    "packet_loss": faults.inject_packet_loss,
    "pod_failure": faults.inject_pod_failure,
    "connection_pool": lambda iid: stub_metrics.reset_state(iid, healthy=False),
}


def test_fault_by_action_matrix_and_cli_single_path(isolated_env, monkeypatch):
    assert not hasattr(executor, "run_action_logic_on_state_file"), (
        "Duplicate run_action_logic_on_state_file must not exist on sandbox/executor.py"
    )
    all_actions = remediator.load_valid_action_types()
    assert len(all_actions) == 13

    monkeypatch.setenv("AEGIS_SANDBOX_MODE", "host")
    checked_pairs = 0
    with patch.dict(sys.modules, {"docker": None}):
        for fault_name, injector in FAULT_INJECTORS.items():
            expected_good = EXPECTED_FIXES[fault_name]
            for action_type in all_actions:
                inc_id = f"sim-{fault_name}-{action_type}"
                injector(inc_id)
                before = stub_metrics.read_state(inc_id)
                assert before["fault"] == fault_name
                assert before["status"] == "degraded"

                res = executor.execute_action_in_sandbox(action_type, incident_id=inc_id)
                assert res["success"] is True
                assert res["mode"] == "host"
                after = stub_metrics.read_state(inc_id)

                if action_type in expected_good:
                    assert after["status"] == "healthy"
                    assert after["fault"] is None
                    assert after["log_lines"] == stub_metrics.HEALTHY_LOG_LINES
                    assert after["cpu_percent"] == 15.0
                    assert after["memory_percent"] == 25.0
                    assert after["error_rate"] == 0.01
                    assert after["response_time_ms"] == 120.0
                    assert after["active_connections"] == 150
                    assert after["connectivity"] is True
                    assert after["instance_serving"] is True
                else:
                    assert after == before
                checked_pairs += 1

    assert checked_pairs == 78

    faults.inject_cpu_pressure("cli-check")
    monkeypatch.setenv("ACTION_TYPE", "restart_service")
    monkeypatch.setenv("INCIDENT_ID", "cli-check")
    try:
        execute_action.main()
    except SystemExit as exc:
        assert exc.code == 0
    assert stub_metrics.read_state("cli-check")["status"] == "degraded"

    monkeypatch.setenv("ACTION_TYPE", "throttle_process")
    try:
        execute_action.main()
    except SystemExit as exc:
        assert exc.code == 0
    assert stub_metrics.read_state("cli-check")["status"] == "healthy"
    assert stub_metrics.read_state("cli-check")["fault"] is None


def test_no_incident_id_or_fault_name_leaks_to_detective(isolated_env):
    captured_detective_inputs = []

    def spy_detective(metrics_payload):
        captured_detective_inputs.append(copy.deepcopy(metrics_payload))
        return DetectiveDiagnosis(root_cause="Captured spy", confidence=0.9)

    deceptive_cases = [
        ("inc-memory-oom-secret-01", faults.inject_cpu_pressure),
        ("inc-cpu-spike-secret-02", faults.inject_memory_pressure),
        ("inc-packet-pod-secret-03", faults.inject_latency_injection),
        ("inc-latency-secret-04", faults.inject_packet_loss),
        ("inc-connection-secret-05", faults.inject_pod_failure),
        ("inc-pod-memory-secret-06", lambda iid: stub_metrics.reset_state(iid, healthy=False)),
    ]

    with (
        patch("orchestrator.main.memory_recall", return_value=None),
        patch("orchestrator.main.analyze_incident", side_effect=spy_detective),
        patch(
            "orchestrator.main.propose_remediation",
            return_value=RemediatorAction(action_type="throttle_process", target="svc", reasoning="r"),
        ),
        patch(
            "orchestrator.main.submit_to_policy_gateway",
            return_value={"verdict": "deny", "deciding_rule": "test-stop"},
        ),
    ):
        for inc_id, injector in deceptive_cases:
            injector(inc_id)
            st = orch_main.IncidentState(
                incident_id=inc_id,
                description="Generic degradation alert",
                status=orch_main.IncidentStatus.detecting,
            )
            orch_main.process_incident_flow(st)

    assert len(captured_detective_inputs) == len(deceptive_cases)
    for (inc_id, _), payload in zip(deceptive_cases, captured_detective_inputs):
        assert "incident_id" not in payload
        assert "fault" not in payload
        assert "recent_log_lines" in payload and len(payload["recent_log_lines"]) > 0
        dumped = json.dumps(payload).lower()
        assert inc_id.lower() not in dumped
        for fname in FAULT_NAMES:
            assert fname not in dumped

    assert any("CPU usage" in line for line in captured_detective_inputs[0]["recent_log_lines"])
    assert not any("OutOfMemoryError" in line for line in captured_detective_inputs[0]["recent_log_lines"])


def test_same_incident_id_across_faults_produces_distinct_logs(isolated_env):
    shared_id = "shared-incident-id-xyz"
    observed_logs = []
    for injector in FAULT_INJECTORS.values():
        injector(shared_id)
        observed_logs.append(tuple(stub_metrics.get_current_metrics(shared_id)["recent_log_lines"]))

    faults.reset_to_healthy(shared_id)
    healthy_metrics = stub_metrics.get_current_metrics(shared_id)
    assert healthy_metrics["status"] == "healthy"
    observed_logs.append(tuple(healthy_metrics["recent_log_lines"]))
    assert len(set(observed_logs)) == 7


def test_memory_recall_symptom_key_discrimination(isolated_env, monkeypatch):
    qdrant_dir = isolated_env["tmp_path"] / "sim_qdrant"
    qdrant_dir.mkdir(parents=True, exist_ok=True)
    temp_qdrant_client = QdrantClient(path=str(qdrant_dir))
    memory_mod.ensure_collection_exists(temp_qdrant_client)

    try:
        monkeypatch.setattr(memory_mod, "_qdrant_client_instance", temp_qdrant_client)
        monkeypatch.setattr(memory_mod, "get_qdrant_client", lambda force_new=False: temp_qdrant_client)

        faults.inject_memory_pressure("mem-a")
        mem_metrics_a = stub_metrics.get_current_metrics("mem-a")
        faults.inject_memory_pressure("mem-b")
        mem_metrics_b = stub_metrics.get_current_metrics("mem-b")
        faults.inject_cpu_pressure("cpu-a")
        cpu_metrics_a = stub_metrics.get_current_metrics("cpu-a")
        faults.inject_latency_injection("lat-a")
        lat_metrics_a = stub_metrics.get_current_metrics("lat-a")

        shared_desc = "Service degradation on checkout-v1 with elevated errors"
        rem_res = memory_mod.remember(
            incident_id="mem-a",
            fault_signature=shared_desc,
            action_taken={"action_type": "restart_service", "target": "checkout-v1", "reasoning": "OOM"},
            outcome="resolved",
            resolution_time_seconds=2.5,
            metrics=mem_metrics_a,
        )
        stored_key = rem_res["payload"].get("symptom_key")
        assert isinstance(stored_key, str) and len(stored_key) > 0
        assert "mem-a" not in stored_key

        assert memory_mod.recall(shared_desc, similarity_threshold=0.80, metrics=cpu_metrics_a) is None
        assert memory_mod.recall(shared_desc, similarity_threshold=0.80, metrics=lat_metrics_a) is None

        hit = memory_mod.recall(shared_desc, similarity_threshold=0.80, metrics=mem_metrics_b)
        assert hit is not None
        assert hit["action_taken"]["action_type"] == "restart_service"
        assert hit["similarity_score"] >= 0.80

        legacy_sig = "Completely unique legacy outage signature for unkeyed test"
        memory_mod.remember(
            incident_id="legacy-old",
            fault_signature=legacy_sig,
            action_taken={"action_type": "throttle_process", "target": "worker", "reasoning": "legacy"},
            outcome="resolved",
            resolution_time_seconds=1.5,
            metrics=None,
        )
        assert memory_mod.recall(legacy_sig, similarity_threshold=0.80, metrics=cpu_metrics_a) is None
    finally:
        temp_qdrant_client.close()


def test_verifier_deterministic_default_and_llm_override(monkeypatch):
    monkeypatch.delenv("AEGIS_VERIFIER_LLM", raising=False)
    before_m = {"status": "degraded", "cpu_percent": 95.0, "error_rate": 0.25}
    after_still_degraded = {"status": "degraded", "cpu_percent": 45.0, "error_rate": 0.01}
    after_unknown = {"status": "unknown", "cpu_percent": 15.0, "error_rate": 0.01}
    after_healthy = {"status": "healthy", "cpu_percent": 15.0, "error_rate": 0.01}

    with patch("agents.verifier.groq.Groq") as mock_groq_cls:
        res_deg_det = verifier.verify_remediation("throttle_process", before_m, after_still_degraded, api_key="mock")
        assert res_deg_det.resolved is False
        assert "Deterministic" in res_deg_det.summary

        res_unk_det = verifier.verify_remediation("restart_service", before_m, after_unknown, api_key="mock")
        assert res_unk_det.resolved is False

        res_ok_det = verifier.verify_remediation("restart_service", before_m, after_healthy, api_key="mock")
        assert res_ok_det.resolved is True
        mock_groq_cls.assert_not_called()

    monkeypatch.setenv("AEGIS_VERIFIER_LLM", "1")
    mock_llm_payload = {
        "resolved": True,
        "summary": "LLM wrongly thinks issue is resolved",
        "confidence": 0.99,
    }
    with patch("agents.verifier.groq.Groq") as mock_groq_cls:
        mock_client = mock_groq_cls.return_value
        mock_client.models.list.return_value = type("Models", (), {"data": []})()
        mock_choice = type(
            "Choice",
            (),
            {"message": type("Message", (), {"content": json.dumps(mock_llm_payload)})()},
        )()
        mock_client.chat.completions.create.return_value = type(
            "Completion", (), {"choices": [mock_choice], "model": "openai/gpt-oss-20b"}
        )()

        res_deg = verifier.verify_remediation("throttle_process", before_m, after_still_degraded, api_key="mock")
        assert res_deg.resolved is False
        assert "[OVERRIDE]" in res_deg.summary

        res_unk = verifier.verify_remediation("restart_service", before_m, after_unknown, api_key="mock")
        assert res_unk.resolved is False
        assert "[OVERRIDE]" in res_unk.summary

        res_ok = verifier.verify_remediation("restart_service", before_m, after_healthy, api_key="mock")
        assert res_ok.resolved is True
        assert mock_client.chat.completions.create.call_count == 3
