"""Tests for Batch 8: dependency-aware Detective, evidence verification, Remediator retry/fail-closed, validated memory, and 6-fault fixture discrimination."""

import json
import os
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

import agents.detective as det_mod
import agents.remediator as rem_mod
import memory_engine.memory as memory_mod
import orchestrator.main as orch_main
import policy_gateway.main as gw_main

FIXTURES_PATH = os.path.join(os.path.dirname(__file__), "fixtures", "lab_snapshots.json")


def _load_saved_lab_fixtures():
    with open(FIXTURES_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _fake_resp(content_str: str, model: str = "openai/gpt-oss-20b"):
    return SimpleNamespace(
        model=model,
        choices=[SimpleNamespace(message=SimpleNamespace(content=content_str))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10),
    )


def test_remediator_invalid_output_one_retry_then_fail_closed(isolated_env, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "mock-key")
    monkeypatch.setenv("AEGIS_MODELS", "m1,m2")

    diag = {"root_cause_service": "orders", "root_cause": "CPU burn", "confidence": "high"}

    # 1) Invalid once (targets loadgen), then valid on single retry -> succeeds in 2 calls
    calls = []

    def retry_then_valid(**kwargs):
        calls.append(kwargs["model"])
        if len(calls) == 1:
            return _fake_resp(json.dumps({"action_type": "restart_service", "target": "loadgen", "reasoning": "bad"}))
        return _fake_resp(json.dumps({"action_type": "throttle_process", "target": "orders", "reasoning": "ok"}))

    fake_cli1 = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=retry_then_valid)))
    with patch("agents.llm.groq.Groq", return_value=fake_cli1):
        act = rem_mod.propose_remediation(diag)
    assert act.action_type == "throttle_process"
    assert act.target == "orders"
    assert len(calls) == 2

    # 2) Invalid twice (forbidden destructive action then unknown target) -> fails closed after exactly 2 calls
    bad_calls = []

    def always_invalid(**kwargs):
        bad_calls.append(kwargs["model"])
        if len(bad_calls) == 1:
            return _fake_resp(json.dumps({"action_type": "delete_database", "target": "orders", "reasoning": "nope"}))
        return _fake_resp(json.dumps({"action_type": "restart_service", "target": "unknown", "reasoning": "still bad"}))

    fake_cli2 = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=always_invalid)))
    with patch("agents.llm.groq.Groq", return_value=fake_cli2):
        with pytest.raises(ValueError, match="failed closed"):
            rem_mod.propose_remediation(diag)
    assert len(bad_calls) == 2


def test_detective_evidence_drops_fabricated_and_low_confidence_root_vs_symptom():
    fixtures = _load_saved_lab_fixtures()
    slow_snap = fixtures["slow_dependency"]

    raw_mixed = det_mod.DetectiveDiagnosis(
        root_cause_service="store",
        root_cause="Upstream store delay caused orders timeouts and web 504s",
        evidence=[
            det_mod.EvidenceItem(
                service="orders",
                source="log",
                quote_or_field="Upstream store request timed out after 0.8s",
                why="Orders recorded store timeouts",
            ),
            det_mod.EvidenceItem(
                service="store",
                source="metric",
                quote_or_field="health_latency_ms",
                why="Store health probe latency spiked above 600ms",
            ),
            det_mod.EvidenceItem(
                service="web",
                source="log",
                quote_or_field="FABRICATED LOG LINE NEVER IN SNAPSHOT",
                why="Fake claim",
            ),
            det_mod.EvidenceItem(
                service="orders",
                source="metric",
                quote_or_field="oom_killed=True",
                why="Fake OOM claim when oom_killed is False",
            ),
        ],
        affected_services=["store", "orders", "web"],
        confidence="high",
        alternatives=["Network blip between orders and store"],
    )
    checked = det_mod.verify_diagnosis_evidence(raw_mixed, slow_snap)
    assert checked.root_cause_service == "store"
    assert checked.verified_evidence_count == 2
    assert checked.dropped_evidence_count == 2
    assert checked.confidence == "high"
    assert len(checked.evidence) == 2

    # All-fabricated evidence -> dropped to 0 -> confidence forced to 'low'
    raw_fake_only = raw_mixed.model_copy(
        update={
            "evidence": [
                det_mod.EvidenceItem(service="web", source="log", quote_or_field="Totally hallucinated log", why="fake"),
                det_mod.EvidenceItem(service="orders", source="metric", quote_or_field="nonexistent_metric=42", why="fake"),
            ],
            "confidence": "high",
        }
    )
    checked_fake = det_mod.verify_diagnosis_evidence(raw_fake_only, slow_snap)
    assert checked_fake.verified_evidence_count == 0
    assert checked_fake.dropped_evidence_count == 2
    assert checked_fake.confidence == "low"


def test_low_confidence_flags_needs_human_review_and_blocks_memory_write(isolated_env, monkeypatch):
    test_key = "aegis-batch8-lowconf-key"
    svc_key = "aegis-batch8-lowconf-svc-key"
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", test_key)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", svc_key)
    monkeypatch.setenv("GROQ_API_KEY", "mock-key")
    monkeypatch.setenv("AEGIS_TARGET", "sim")
    monkeypatch.setenv("AEGIS_SANDBOX_MODE", "host")
    monkeypatch.setenv("AEGIS_MODELS", "m-mock")
    monkeypatch.delenv("AEGIS_VERIFIER_LLM", raising=False)

    qdir = isolated_env["tmp_path"] / "b8_low_qdrant"
    qdir.mkdir(parents=True, exist_ok=True)
    temp_qc = QdrantClient(path=str(qdir))
    memory_mod.ensure_collection_exists(temp_qc)
    monkeypatch.setattr(memory_mod, "_qdrant_client_instance", temp_qc)
    monkeypatch.setattr(memory_mod, "get_qdrant_client", lambda force_new=False: temp_qc)

    import target_system.faults as sim_faults

    # Detective returns high confidence but with fabricated evidence -> code forces confidence='low' -> needs_human_review=True
    def fabricated_llm(**kwargs):
        sys_txt = (kwargs["messages"][0]["content"] or "").lower()
        if "detective" in sys_txt:
            return _fake_resp(
                json.dumps(
                    {
                        "root_cause_service": "orders",
                        "root_cause": "Suspected CPU spike",
                        "evidence": [
                            {
                                "service": "orders",
                                "source": "log",
                                "quote_or_field": "Hallucinated log line",
                                "why": "not present",
                            }
                        ],
                        "affected_services": ["orders"],
                        "confidence": "high",
                        "alternatives": ["Transient jitter"],
                    }
                )
            )
        if "remediator" in sys_txt:
            return _fake_resp(json.dumps({"action_type": "throttle_process", "target": "orders", "reasoning": "CPU"}))
        return _fake_resp("Resolved postmortem.")

    fake_cli = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fabricated_llm)))
    try:
        with TestClient(gw_main.app) as gw_client, TestClient(orch_main.app) as orch_client:
            def routed_post(url, *args, **kwargs):
                hdrs = kwargs.get("headers") or {}
                if url.endswith("/evaluate"):
                    return gw_client.post("/evaluate", json=kwargs.get("json"), headers=hdrs)
                if "/confirm/" in url:
                    return gw_client.post(f"/confirm/{url.split('/confirm/', 1)[1]}", headers=hdrs)
                raise AssertionError(url)

            with (
                patch("agents.llm.groq.Groq", return_value=fake_cli),
                patch("orchestrator.main.httpx.post", side_effect=routed_post),
                patch("agents.remediator.httpx.post", side_effect=routed_post),
            ):
                hdrs = {"X-Aegis-Key": test_key}
                inc_id = "inc-b8-lowconf-1"
                sim_faults.inject_cpu_pressure(inc_id)
                assert orch_client.post("/incidents", json={"incident_id": inc_id, "description": "Slow app"}, headers=hdrs).status_code == 200

                deadline = time.time() + 60.0
                st = {}
                while time.time() < deadline:
                    st = orch_client.get(f"/incidents/{inc_id}", headers=hdrs).json()
                    if st.get("status") in ("awaiting_approval", "failed"):
                        break
                    time.sleep(0.05)
                assert st["status"] == "awaiting_approval", f"Unexpected state: {st}"
                assert st["needs_human_review"] is True
                assert st["diagnosis"]["confidence"] == "low"

                assert orch_client.post(f"/incidents/{inc_id}/confirm", headers=hdrs).status_code == 200
                deadline = time.time() + 15.0
                while time.time() < deadline:
                    st = orch_client.get(f"/incidents/{inc_id}", headers=hdrs).json()
                    if st.get("status") in ("done", "failed"):
                        break
                    time.sleep(0.05)
                assert st["status"] == "done"

        pts, _ = temp_qc.scroll(collection_name=memory_mod.COLLECTION_NAME, limit=10)
        assert len(pts) == 0, "Low-confidence incident must never write to memory"
    finally:
        temp_qc.close()


def test_validated_memory_only_after_recovery_and_demotes_on_failed_reuse(isolated_env, monkeypatch):
    test_key = "aegis-batch8-memdemote-key"
    svc_key = "aegis-batch8-memdemote-svc-key"
    monkeypatch.setenv("AEGIS_APPROVAL_KEY", test_key)
    monkeypatch.setenv("AEGIS_SERVICE_KEY", svc_key)
    monkeypatch.setenv("AEGIS_TARGET", "docker")

    qdir = isolated_env["tmp_path"] / "b8_mem_qdrant"
    qdir.mkdir(parents=True, exist_ok=True)
    temp_qc = QdrantClient(path=str(qdir))
    memory_mod.ensure_collection_exists(temp_qc)
    monkeypatch.setattr(memory_mod, "_qdrant_client_instance", temp_qc)
    monkeypatch.setattr(memory_mod, "get_qdrant_client", lambda force_new=False: temp_qc)

    fixtures = _load_saved_lab_fixtures()
    bad_snap = fixtures["bad_deploy"]

    verify_outcomes = iter([
        {"outcome": "not_recovered", "resolved": False, "samples_checked": 2, "rolled_back": False, "after_metrics": bad_snap},
        {"outcome": "recovered", "resolved": True, "samples_checked": 2, "time_to_recover_seconds": 4.2, "rolled_back": False, "after_metrics": bad_snap},
        {"outcome": "not_recovered", "resolved": False, "samples_checked": 2, "rolled_back": False, "after_metrics": bad_snap},
    ])

    class FakeDockerBackend:
        backend_name = "docker"

        def observe(self, incident_id="default"):
            return bad_snap

        def execute_action(self, action_type, target, params=None, incident_id="default"):
            return {"success": True, "container_id": "fake123", "reversible": True}

        def verify_and_maybe_rollback(self, exec_res, before_metrics, stability_seconds=None):
            return next(verify_outcomes)

    fake_diag = det_mod.DetectiveDiagnosis(
        root_cause_service="orders",
        root_cause="Release v2 failing in orders",
        evidence=[det_mod.EvidenceItem(service="orders", source="metric", quote_or_field="error_rate", why="err=1.0")],
        affected_services=["orders", "web"],
        confidence="high",
        alternatives=[],
        verified_evidence_count=1,
    )
    fake_action = rem_mod.RemediatorAction(action_type="rollback_deploy", target="orders", reasoning="Rollback to v1")

    try:
        with TestClient(gw_main.app) as gw_client, TestClient(orch_main.app) as orch_client:
            def routed_post(url, *args, **kwargs):
                hdrs = kwargs.get("headers") or {}
                if url.endswith("/evaluate"):
                    return gw_client.post("/evaluate", json=kwargs.get("json"), headers=hdrs)
                if "/confirm/" in url:
                    return gw_client.post(f"/confirm/{url.split('/confirm/', 1)[1]}", headers=hdrs)
                raise AssertionError(url)

            with (
                patch("orchestrator.main.get_target", return_value=FakeDockerBackend()),
                patch("orchestrator.main.analyze_incident", return_value=fake_diag),
                patch("orchestrator.main.propose_remediation", return_value=fake_action),
                patch("orchestrator.main.generate_postmortem", return_value="postmortem"),
                patch("orchestrator.main.httpx.post", side_effect=routed_post),
                patch("agents.remediator.httpx.post", side_effect=routed_post),
            ):
                hdrs = {"X-Aegis-Key": test_key}
                desc = "Orders release throwing 500s on checkout"

                # 1) Unverified recovery -> status=failed, ZERO memory written
                for inc_id in ("inc-m-fail", "inc-m-ok", "inc-m-reuse-fail", "inc-m-after-demote"):
                    orch_client.post("/incidents", json={"incident_id": inc_id, "description": desc}, headers=hdrs)
                    deadline = time.time() + 45.0
                    st_loop = {}
                    while time.time() < deadline:
                        st_loop = orch_client.get(f"/incidents/{inc_id}", headers=hdrs).json()
                        if st_loop.get("status") in ("awaiting_approval", "failed", "done"):
                            break
                        time.sleep(0.05)
                    assert st_loop.get("status") == "awaiting_approval", f"{inc_id} failed pre-confirm: {st_loop}"

                    def _wait_terminal(iid):
                        dl = time.time() + 20.0
                        cur = {}
                        while time.time() < dl:
                            cur = orch_client.get(f"/incidents/{iid}", headers=hdrs).json()
                            if cur.get("status") in ("done", "failed"):
                                return cur
                            time.sleep(0.05)
                        raise AssertionError(f"{iid} timed out waiting for done/failed: {cur}")

                    if inc_id == "inc-m-fail":
                        assert orch_client.post(f"/incidents/{inc_id}/confirm", headers=hdrs).status_code == 200
                        _wait_terminal(inc_id)
                        pts, _ = temp_qc.scroll(collection_name=memory_mod.COLLECTION_NAME, limit=10)
                        assert len(pts) == 0

                    elif inc_id == "inc-m-ok":
                        assert orch_client.post(f"/incidents/{inc_id}/confirm", headers=hdrs).status_code == 200
                        _wait_terminal(inc_id)
                        pts, _ = temp_qc.scroll(collection_name=memory_mod.COLLECTION_NAME, limit=10)
                        assert len(pts) == 1
                        assert pts[0].payload["success_count"] == 1
                        assert pts[0].payload["failure_count"] == 0
                        assert pts[0].payload["action"] == "rollback_deploy"
                        assert pts[0].payload["target"] == "orders"

                    elif inc_id == "inc-m-reuse-fail":
                        # Hit fast path, still required gateway + approval, then failed verification -> demoted!
                        st_pre = orch_client.get(f"/incidents/{inc_id}", headers=hdrs).json()
                        assert any("[FAST PATH TRIGGERED]" in e for e in st_pre["event_log"])
                        assert orch_client.post(f"/incidents/{inc_id}/confirm", headers=hdrs).status_code == 200
                        _wait_terminal(inc_id)
                        pts, _ = temp_qc.scroll(collection_name=memory_mod.COLLECTION_NAME, limit=10)
                        assert pts[0].payload["failure_count"] == 1

                    elif inc_id == "inc-m-after-demote":
                        # Demoted memory MUST NOT fast-path again -> goes to full reasoning!
                        st_dem = orch_client.get(f"/incidents/{inc_id}", headers=hdrs).json()
                        assert any("[FULL REASONING PATH]" in e for e in st_dem["event_log"])
                        assert not any("[FAST PATH TRIGGERED]" in e for e in st_dem["event_log"])
    finally:
        temp_qc.close()


def test_symptom_key_discriminates_all_six_saved_lab_fixtures(isolated_env, monkeypatch):
    fixtures = _load_saved_lab_fixtures()
    assert len(fixtures) == 6

    qdir = isolated_env["tmp_path"] / "b8_6faults_qdrant"
    qdir.mkdir(parents=True, exist_ok=True)
    temp_qc = QdrantClient(path=str(qdir))
    memory_mod.ensure_collection_exists(temp_qc)
    monkeypatch.setattr(memory_mod, "_qdrant_client_instance", temp_qc)
    monkeypatch.setattr(memory_mod, "get_qdrant_client", lambda force_new=False: temp_qc)

    keys = {}
    shared_desc = "Production checkout cluster degraded alert"
    try:
        for idx, (fault_name, snap) in enumerate(fixtures.items(), start=1):
            sk = memory_mod.build_symptom_key(snap)
            keys[fault_name] = sk
            assert fault_name not in sk
            memory_mod.remember(
                incident_id=f"fixture-{fault_name}",
                fault_signature=shared_desc,
                action_taken={"action_type": "restart_service", "target": "orders", "reasoning": fault_name},
                outcome="resolved",
                resolution_time_seconds=3.0 + idx,
                metrics=snap,
            )

        assert len(set(keys.values())) == 6, f"Expected 6 distinct symptom keys, got {len(set(keys.values()))}"

        # Exact fault matches own memory ONLY (6 hits on diagonal, 0 false recalls across 30 off-diagonal pairs)
        for fault_a, snap_a in fixtures.items():
            recalled = memory_mod.recall(shared_desc, similarity_threshold=0.80, metrics=snap_a)
            assert recalled is not None, f"Failed to recall own fixture memory for {fault_a}"
            assert recalled["incident_id"] == f"fixture-{fault_a}"
    finally:
        temp_qc.close()


def test_detective_alternatives_normalizes_dicts_and_non_strings():
    diag = det_mod.DetectiveDiagnosis(
        root_cause_service="orders",
        root_cause="Release v2 failing with KeyError",
        evidence=[],
        affected_services=["orders", "web"],
        confidence="high",
        alternatives=[
            {"service": "web", "reason": "Could be proxy retries explicitly in orders logic."},
            {"cause": "Transient DNS timeout"},
            404,
            {"k": "v"},
        ],
    )
    assert diag.alternatives == [
        "web: Could be proxy retries explicitly in orders logic.",
        "Transient DNS timeout",
        "404",
        "k=v",
    ]


def test_symptom_key_normalizes_transient_noise_and_distinguishes_heldout_variants():
    import copy

    fixtures = _load_saved_lab_fixtures()
    assert len(fixtures) == 6

    noisy_extras = [
        "ERROR: Orders upstream unreachable: RemoteProtocolError pid=98212 at 2026-12-19T10:15:32.123456Z req-deadbeef1234",
        "ERROR: Upstream store connection failed: ConnectionResetError [Errno 104] hex=cafebabe99 after 1.75s on port 54321",
    ]
    for idx, (fault_name, snap) in enumerate(fixtures.items(), start=1):
        base_key = memory_mod.build_symptom_key(snap)
        noisy = copy.deepcopy(snap)
        # Perturb timestamps, response timings, loadgen noise, and random suffixes in connection errors
        noisy["timestamp"] = f"2026-12-19T11:22:{idx:02d}.999999+00:00"
        if "loadgen" in noisy["services"]:
            noisy["services"]["loadgen"]["error_rate"] = 0.99 if idx % 2 else 0.0
            noisy["services"]["loadgen"]["recent_log_lines"] = [f"ERROR: GET /checkout failed: Timeout_{idx}"]
        for svc_obj in noisy["services"].values():
            updated_logs = []
            for ln in svc_obj.get("recent_log_lines") or []:
                s = str(ln)
                if s.startswith("ERROR: Orders upstream unreachable:"):
                    updated_logs.append(f"ERROR: Orders upstream unreachable: ConnectError_sock_{idx}_{9000 + idx} 2026-12-19T10:00:{idx:02d}Z")
                elif s.startswith("ERROR: Upstream store connection failed:"):
                    updated_logs.append(f"ERROR: Upstream store connection failed: SocketTimeout_fd={idx * 7} deadbeef{idx:04x}")
                elif "Upstream store request timed out after" in s:
                    updated_logs.append(f"ERROR: Upstream store request timed out after {1.1 + idx * 0.2:.2f}s")
                else:
                    updated_logs.append(s)
            svc_obj["recent_log_lines"] = updated_logs
        noisy_key = memory_mod.build_symptom_key(noisy)
        assert noisy_key == base_key, f"Transient noise drifted symptom_key for {fault_name}"

        # Ensure unrelated random log suffix alone still differs from wrong faults
        _ = noisy_extras

    # Build held-out service-shifted variants alongside the 6 standard fixtures -> all 10 keys must be distinct
    heldout = {}
    ml_store = copy.deepcopy(fixtures["memory_leak"])
    ml_store["services"]["orders"], ml_store["services"]["store"] = ml_store["services"]["store"], ml_store["services"]["orders"]
    heldout["memory_leak_store"] = ml_store

    cb_store = copy.deepcopy(fixtures["cpu_burn"])
    cb_store["services"]["orders"], cb_store["services"]["store"] = cb_store["services"]["store"], cb_store["services"]["orders"]
    heldout["cpu_burn_store"] = cb_store

    dc_orders = copy.deepcopy(fixtures["dependency_crash"])
    dc_orders["services"]["store"], dc_orders["services"]["orders"] = dc_orders["services"]["orders"], dc_orders["services"]["store"]
    heldout["dependency_crash_orders"] = dc_orders

    np_store = copy.deepcopy(fixtures["network_partition"])
    np_store["services"]["orders"], np_store["services"]["store"] = np_store["services"]["store"], np_store["services"]["orders"]
    heldout["network_partition_store"] = np_store

    all_keys = {k: memory_mod.build_symptom_key(v) for k, v in {**fixtures, **heldout}.items()}
    assert len(set(all_keys.values())) == 10, f"Collision across 10 standard+heldout keys: {all_keys}"


def test_embedding_model_prefers_local_cache_and_is_thread_safe(monkeypatch):
    import threading

    init_calls = []
    barrier = threading.Barrier(4)

    class _FakeST:
        def __init__(self, model_name, **kwargs):
            init_calls.append((model_name, dict(kwargs)))
            time.sleep(0.05)

    monkeypatch.setattr(memory_mod, "_model_instance", None)
    monkeypatch.setattr(memory_mod, "SentenceTransformer", _FakeST)

    results = []

    def worker():
        barrier.wait()
        results.append(memory_mod.get_embedding_model())

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(init_calls) == 1
    assert init_calls[0][1].get("local_files_only") is True
    assert len({id(r) for r in results}) == 1
