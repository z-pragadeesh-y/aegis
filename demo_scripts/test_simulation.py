import os
import sys
import gc
import json
import copy
import tempfile
from unittest.mock import patch

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

EXPECTED_FIXES = {
    "memory_pressure": {"restart_service", "restart_instance"},
    "cpu_pressure": {"throttle_process"},
    "latency_injection": {"trigger_circuit_breaker", "reroute_traffic"},
    "packet_loss": {"reroute_traffic"},
    "pod_failure": {"restart_instance", "replace_instance"},
    "connection_pool": {"restart_service", "rollback_deploy"},
}

FAULT_NAMES = list(EXPECTED_FIXES.keys())


def run_simulation_tests():
    print("=== Aegis Simulation, Fault-Specific Fix & Memory Suite ===")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        temp_db = os.path.join(tmpdir, "sim_audit.db")
        temp_state = os.path.join(tmpdir, "sim_state.json")
        temp_lock = temp_state + ".lock"
        temp_qdrant_dir = os.path.join(tmpdir, "sim_qdrant")
        os.makedirs(temp_qdrant_dir, exist_ok=True)

        orig_sqlite = os.environ.get("SQLITE_DB_PATH")
        orig_qdrant_url = os.environ.get("QDRANT_URL")
        os.environ["SQLITE_DB_PATH"] = temp_db

        try:
            with patch("dotenv.load_dotenv", return_value=False):
                from qdrant_client import QdrantClient
                import target_system.stub_metrics as stub_metrics
                import target_system.faults as faults
                import sandbox.execute_action as execute_action
                import sandbox.executor as executor
                import agents.verifier as verifier
                import agents.remediator as remediator
                import orchestrator.main as orch_main
                import memory_engine.memory as memory_mod
                from agents.detective import DetectiveDiagnosis
                from agents.remediator import RemediatorAction

                assert not hasattr(executor, "run_action_logic_on_state_file"), (
                    "Duplicate run_action_logic_on_state_file must be removed from sandbox/executor.py"
                )

                temp_qdrant_client = QdrantClient(path=temp_qdrant_dir)
                memory_mod.ensure_collection_exists(temp_qdrant_client)

                with (
                    patch.object(stub_metrics, "STATE_FILE_PATH", temp_state),
                    patch.object(stub_metrics, "LOCK_FILE_PATH", temp_lock),
                    patch.object(executor, "STATE_HOST_PATH", temp_state),
                    patch.object(memory_mod, "_qdrant_client_instance", temp_qdrant_client),
                    patch.object(memory_mod, "get_qdrant_client", return_value=temp_qdrant_client),
                    patch.dict(sys.modules, {"docker": None}),
                ):
                    fault_injectors = {
                        "memory_pressure": faults.inject_memory_pressure,
                        "cpu_pressure": faults.inject_cpu_pressure,
                        "latency_injection": faults.inject_latency_injection,
                        "packet_loss": faults.inject_packet_loss,
                        "pod_failure": faults.inject_pod_failure,
                        "connection_pool": lambda iid: stub_metrics.reset_state(iid, healthy=False),
                    }

                    # ----------------------------------------------------------
                    # 1. Every fault x every action (6 x 13 = 78 cases)
                    # ----------------------------------------------------------
                    all_actions = remediator.load_valid_action_types()
                    assert len(all_actions) == 13, f"Expected 13 actions in rules.yaml, got {all_actions}"

                    checked_pairs = 0
                    with patch.dict(os.environ, {"AEGIS_SANDBOX_MODE": "host"}):
                        for fault_name, injector in fault_injectors.items():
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
                                    assert after["status"] == "healthy", (
                                        f"Expected healthy for ({fault_name}, {action_type}), got {after}"
                                    )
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
                                    assert after == before, (
                                        f"Non-matching pair ({fault_name}, {action_type}) mutated state: {before} -> {after}"
                                    )
                                checked_pairs += 1

                    # Verify container entrypoint main() uses same single function
                    with (
                        patch.object(execute_action, "STATE_FILE", temp_state),
                        patch.object(execute_action, "LOCK_FILE", temp_lock),
                    ):
                        faults.inject_cpu_pressure("cli-check")
                        with patch.dict(os.environ, {"ACTION_TYPE": "restart_service", "INCIDENT_ID": "cli-check"}):
                            try:
                                execute_action.main()
                            except SystemExit as e:
                                assert e.code == 0
                        assert stub_metrics.read_state("cli-check")["status"] == "degraded"

                        with patch.dict(os.environ, {"ACTION_TYPE": "throttle_process", "INCIDENT_ID": "cli-check"}):
                            try:
                                execute_action.main()
                            except SystemExit as e:
                                assert e.code == 0
                        assert stub_metrics.read_state("cli-check")["status"] == "healthy"
                        assert stub_metrics.read_state("cli-check")["fault"] is None

                    print(f"[PASS] Test 1: Fault x Action matrix verified ({checked_pairs}/78 combinations + CLI path)")

                    # ----------------------------------------------------------
                    # 2. No incident_id or fault name leaked into Detective input
                    # ----------------------------------------------------------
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
                        assert "incident_id" not in payload, f"incident_id key leaked: {payload}"
                        assert "fault" not in payload, f"fault key leaked: {payload}"
                        assert "recent_log_lines" in payload and len(payload["recent_log_lines"]) > 0
                        dumped = json.dumps(payload).lower()
                        assert inc_id.lower() not in dumped, f"incident_id value '{inc_id}' leaked in {dumped}"
                        for fname in FAULT_NAMES:
                            assert fname not in dumped, f"Fault name '{fname}' leaked into Detective payload: {dumped}"

                    # Specifically assert deceptive memory ID got cpu_pressure logs, not memory logs
                    assert any("CPU usage" in line for line in captured_detective_inputs[0]["recent_log_lines"])
                    assert not any("OutOfMemoryError" in line for line in captured_detective_inputs[0]["recent_log_lines"])

                    print("[PASS] Test 2: Zero incident_id or fault name leakage into Detective input")

                    # ----------------------------------------------------------
                    # 3. Same incident_id with different faults gives different logs
                    # ----------------------------------------------------------
                    shared_id = "shared-incident-id-xyz"
                    observed_logs = []
                    for fname, injector in fault_injectors.items():
                        injector(shared_id)
                        logs = tuple(stub_metrics.get_current_metrics(shared_id)["recent_log_lines"])
                        observed_logs.append(logs)
                    faults.reset_to_healthy(shared_id)
                    healthy_metrics = stub_metrics.get_current_metrics(shared_id)
                    assert healthy_metrics["status"] == "healthy"
                    observed_logs.append(tuple(healthy_metrics["recent_log_lines"]))
                    assert len(set(observed_logs)) == 7, f"Expected 7 distinct log sets, got {len(set(observed_logs))}"

                    print("[PASS] Test 3: Same incident_id across all 6 faults + healthy produces 7 distinct log sets")

                    # ----------------------------------------------------------
                    # 4. Recall rejects different fault, accepts same fault,
                    #    and ignores legacy memories without symptom_key
                    # ----------------------------------------------------------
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

                    # Different fault with identical description must be rejected
                    assert memory_mod.recall(shared_desc, similarity_threshold=0.80, metrics=cpu_metrics_a) is None
                    assert memory_mod.recall(shared_desc, similarity_threshold=0.80, metrics=lat_metrics_a) is None

                    # Same fault (new random jitter values) must be accepted
                    hit = memory_mod.recall(shared_desc, similarity_threshold=0.80, metrics=mem_metrics_b)
                    assert hit is not None, "Expected recall hit for same fault type"
                    assert hit["action_taken"]["action_type"] == "restart_service"
                    assert hit["similarity_score"] >= 0.80

                    # Old memory without symptom_key must be ignored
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

                    print("[PASS] Test 4: Memory recall symptom_key rejects different faults, accepts same fault, ignores unkeyed memories")

                    # ----------------------------------------------------------
                    # 5. Verifier override works with mocked LLM
                    # ----------------------------------------------------------
                    mock_llm_payload = {
                        "resolved": True,
                        "summary": "LLM wrongly thinks issue is resolved",
                        "confidence": 0.99,
                    }
                    with patch("agents.verifier.groq.Groq") as mock_groq_cls:
                        mock_client = mock_groq_cls.return_value
                        mock_choice = type(
                            "Choice",
                            (),
                            {"message": type("Message", (), {"content": json.dumps(mock_llm_payload)})()},
                        )()
                        mock_client.chat.completions.create.return_value = type(
                            "Completion", (), {"choices": [mock_choice]}
                        )()

                        # Even when numeric CPU/error dropped, after status != 'healthy' must force False
                        before_m = {"status": "degraded", "cpu_percent": 95.0, "error_rate": 0.25}
                        after_still_degraded = {"status": "degraded", "cpu_percent": 45.0, "error_rate": 0.01}
                        res_deg = verifier.verify_remediation("throttle_process", before_m, after_still_degraded, api_key="mock")
                        assert res_deg.resolved is False
                        assert "[OVERRIDE]" in res_deg.summary

                        after_unknown = {"status": "unknown", "cpu_percent": 15.0, "error_rate": 0.01}
                        res_unk = verifier.verify_remediation("restart_service", before_m, after_unknown, api_key="mock")
                        assert res_unk.resolved is False
                        assert "[OVERRIDE]" in res_unk.summary

                        after_healthy = {"status": "healthy", "cpu_percent": 15.0, "error_rate": 0.01}
                        res_ok = verifier.verify_remediation("restart_service", before_m, after_healthy, api_key="mock")
                        assert res_ok.resolved is True

                    print("[PASS] Test 5: Verifier override forces resolved=False unless after status is 'healthy'")
        finally:
            try:
                temp_qdrant_client.close()
            except Exception:
                pass
            gc.collect()
            if orig_sqlite is None:
                os.environ.pop("SQLITE_DB_PATH", None)
            else:
                os.environ["SQLITE_DB_PATH"] = orig_sqlite
            if orig_qdrant_url is None:
                os.environ.pop("QDRANT_URL", None)
            else:
                os.environ["QDRANT_URL"] = orig_qdrant_url

    print("\nALL 5 SIMULATION, MEMORY & VERIFIER TESTS PASSED!")


if __name__ == "__main__":
    run_simulation_tests()
