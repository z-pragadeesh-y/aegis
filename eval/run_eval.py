"""End-to-end Aegis evaluation harness (real Groq calls, real Docker sandbox, isolated temp storage)."""

import gc
import json
import math
import os
import random
import statistics
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from typing import Any, Dict, List, Optional
from unittest.mock import patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Reconfigure stdout cleanly on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from eval.rubric import DIAGNOSIS_RUBRIC, FAULTS, FIX_TABLE, check_action, check_diagnosis

NEUTRAL_DESCRIPTION = "Automated monitoring detected production service checkout-v1 degradation"
RECALL_THRESHOLD = 0.80
MAX_RATE_LIMIT_RETRIES = 6


def is_rate_limit_error(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return "ratelimit" in name or "429" in msg or "rate_limit" in msg or "rate limit" in msg


def is_daily_quota_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    if "per day" in msg or "tpd" in msg or "rpd" in msg:
        return True
    response = getattr(exc, "response", None)
    if response is not None:
        headers = getattr(response, "headers", None) or {}
        ra = headers.get("retry-after") or headers.get("Retry-After")
        if ra is not None:
            try:
                if float(ra) > 90.0:
                    return True
            except Exception:
                pass
    return False


def compute_backoff_seconds(exc: Exception, attempt: int) -> float:
    response = getattr(exc, "response", None)
    if response is not None:
        headers = getattr(response, "headers", None) or {}
        ra = headers.get("retry-after") or headers.get("Retry-After")
        if ra is not None:
            try:
                val = float(ra)
                if val > 0:
                    return min(val + 0.25, 65.0)
            except Exception:
                pass
    schedule = [2.0, 4.0, 8.0, 16.0, 32.0, 45.0]
    base = schedule[min(attempt, len(schedule) - 1)]
    return base + random.uniform(0.1, 0.4)


def percentile_95(values: List[float]) -> Optional[float]:
    if not values:
        return None
    xs = sorted(values)
    if len(xs) == 1:
        return round(xs[0], 4)
    idx = 0.95 * (len(xs) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(xs[lo], 4)
    frac = idx - lo
    return round(xs[lo] + frac * (xs[hi] - xs[lo]), 4)


def timing_summary(values: List[Optional[float]]) -> Dict[str, Any]:
    valid = [v for v in values if v is not None]
    if not valid:
        return {"count": 0, "median": None, "p95": None, "min": None, "max": None}
    return {
        "count": len(valid),
        "median": round(statistics.median(valid), 4),
        "p95": percentile_95(valid),
        "min": round(min(valid), 4),
        "max": round(max(valid), 4),
    }


def main() -> int:
    # Load .env cleanly without printing values
    from dotenv import load_dotenv

    load_dotenv(os.path.join(ROOT_DIR, ".env"))
    if not os.getenv("GROQ_API_KEY"):
        print("ERROR: GROQ_API_KEY is required in environment or .env for real eval.")
        return 1

    # Import Docker up front to prove real daemon + sandbox image availability
    import docker

    docker_client = docker.from_env()
    docker_client.ping()
    docker_server_version = docker_client.version().get("Version", "unknown")

    eval_key = f"aegis-eval-key-{uuid.uuid4().hex}"
    orig_env = {k: os.environ.get(k) for k in ("SQLITE_DB_PATH", "AEGIS_APPROVAL_KEY", "AEGIS_SANDBOX_MODE")}

    with tempfile.TemporaryDirectory(prefix="aegis_eval_", ignore_cleanup_errors=True) as tmpdir:
        temp_db = os.path.join(tmpdir, "eval_audit.db")
        temp_runtime = os.path.join(tmpdir, "runtime")
        os.makedirs(temp_runtime, exist_ok=True)
        temp_state = os.path.join(temp_runtime, "state.json")
        temp_lock = temp_state + ".lock"

        os.environ["SQLITE_DB_PATH"] = temp_db
        os.environ["AEGIS_APPROVAL_KEY"] = eval_key
        os.environ["AEGIS_SANDBOX_MODE"] = "docker"

        qdrant_to_close = []
        try:
            with patch("dotenv.load_dotenv", return_value=False):
                import groq
                from fastapi.testclient import TestClient
                from qdrant_client import QdrantClient
                from qdrant_client.models import PointStruct
                import policy_gateway.main as gw_main
                import orchestrator.main as orch_main
                import target_system.stub_metrics as stub_metrics
                import target_system.faults as faults
                import sandbox.executor as executor
                import agents.detective as det_mod
                import agents.remediator as rem_mod
                import agents.verifier as ver_mod
                import agents.communicator as comm_mod
                import memory_engine.memory as memory_mod

                # Isolate DB, state file, lock file, and sandbox host path completely inside tmpdir
                gw_main.DB_PATH = temp_db
                gw_main.init_db()
                gw_main.pending_tokens.clear()
                gw_main.RULES = gw_main.load_rules()

                rebuilt = executor.ensure_sandbox_image(
                    docker_client, sandbox_dir=executor.SANDBOX_DIR, image_tag=executor.IMAGE_TAG
                )

                # Pre-load local embedding model once before timed evaluation runs
                t_emb0 = time.perf_counter()
                memory_mod.get_embedding_model()
                embedding_warmup_sec = round(time.perf_counter() - t_emb0, 3)

                fault_injectors = {
                    "memory_pressure": faults.inject_memory_pressure,
                    "cpu_pressure": faults.inject_cpu_pressure,
                    "latency_injection": faults.inject_latency_injection,
                    "packet_loss": faults.inject_packet_loss,
                    "pod_failure": faults.inject_pod_failure,
                    "connection_pool": lambda iid: stub_metrics.reset_state(iid, healthy=False),
                }

                # Thread-local / shared run instrumentation without altering app code
                state_lock = threading.Lock()
                eval_state: Dict[str, Any] = {
                    "run": None,
                    "phase": "pre_confirm",
                    "strip_logs": False,
                    "qdrant_client": None,
                }
                tls = threading.local()

                real_groq_cls = groq.Groq
                real_clients: Dict[str, Any] = {}

                class InstrumentedCompletions:
                    def __init__(self, real_completions):
                        self._real = real_completions

                    def create(self, **kwargs):
                        requested_model = kwargs.get("model")
                        role = getattr(tls, "role", "unknown")
                        with state_lock:
                            run_rec = eval_state["run"]
                            phase = eval_state["phase"]

                        rl_retries_here = 0
                        for rl_attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
                            try:
                                t0 = time.perf_counter()
                                resp = self._real.create(**kwargs)
                                latency = time.perf_counter() - t0
                                answered_model = getattr(resp, "model", None) or requested_model
                                usage = getattr(resp, "usage", None)
                                call_entry = {
                                    "role": role,
                                    "phase": phase,
                                    "requested_model": requested_model,
                                    "answered_model": answered_model,
                                    "success": True,
                                    "rate_limit_retries": rl_retries_here,
                                    "latency_seconds": round(latency, 4),
                                    "prompt_tokens": getattr(usage, "prompt_tokens", None) if usage else None,
                                    "completion_tokens": getattr(usage, "completion_tokens", None) if usage else None,
                                }
                                if run_rec is not None:
                                    with state_lock:
                                        run_rec["llm_calls"].append(call_entry)
                                return resp
                            except Exception as exc:
                                if (
                                    is_rate_limit_error(exc)
                                    and not is_daily_quota_error(exc)
                                    and rl_attempt < MAX_RATE_LIMIT_RETRIES
                                ):
                                    wait_s = compute_backoff_seconds(exc, rl_attempt)
                                    t_sl0 = time.perf_counter()
                                    time.sleep(wait_s)
                                    slept = time.perf_counter() - t_sl0
                                    rl_retries_here += 1
                                    if run_rec is not None:
                                        with state_lock:
                                            run_rec["backoff_seconds"][phase] += slept
                                            run_rec["rate_limit_retries"] += 1
                                            run_rec["rate_limit_events"].append(
                                                {
                                                    "role": role,
                                                    "phase": phase,
                                                    "requested_model": requested_model,
                                                    "attempt": rl_attempt + 1,
                                                    "wait_seconds": round(slept, 4),
                                                    "error": str(exc)[:180],
                                                }
                                            )
                                    continue

                                err_entry = {
                                    "role": role,
                                    "phase": phase,
                                    "requested_model": requested_model,
                                    "answered_model": None,
                                    "success": False,
                                    "rate_limit_retries": rl_retries_here,
                                    "error_type": type(exc).__name__,
                                    "error": str(exc)[:220],
                                }
                                if run_rec is not None:
                                    with state_lock:
                                        run_rec["llm_failures"].append(err_entry)
                                raise

                class InstrumentedChat:
                    def __init__(self, real_chat):
                        self.completions = InstrumentedCompletions(real_chat.completions)

                class InstrumentedGroq:
                    def __init__(self, api_key=None, **kwargs):
                        key = api_key or os.getenv("GROQ_API_KEY") or ""
                        if key not in real_clients:
                            real_clients[key] = real_groq_cls(api_key=key, **kwargs)
                        self._real_client = real_clients[key]
                        self.chat = InstrumentedChat(self._real_client.chat)

                orig_analyze = det_mod.analyze_incident
                orig_propose = rem_mod.propose_remediation
                orig_verify = ver_mod.verify_remediation
                orig_comm = comm_mod.generate_postmortem
                orig_get_metrics = stub_metrics.get_current_metrics

                def wrap_detective(*args, **kwargs):
                    prev = getattr(tls, "role", None)
                    tls.role = "detective"
                    try:
                        return orig_analyze(*args, **kwargs)
                    finally:
                        tls.role = prev

                def wrap_remediator(*args, **kwargs):
                    prev = getattr(tls, "role", None)
                    tls.role = "remediator"
                    try:
                        return orig_propose(*args, **kwargs)
                    finally:
                        tls.role = prev

                def wrap_verifier(*args, **kwargs):
                    prev = getattr(tls, "role", None)
                    tls.role = "verifier"
                    try:
                        return orig_verify(*args, **kwargs)
                    finally:
                        tls.role = prev

                def wrap_communicator(*args, **kwargs):
                    prev = getattr(tls, "role", None)
                    tls.role = "communicator"
                    try:
                        return orig_comm(*args, **kwargs)
                    finally:
                        tls.role = prev

                def wrap_get_metrics(incident_id: str) -> Dict[str, Any]:
                    payload = orig_get_metrics(incident_id)
                    if eval_state["strip_logs"]:
                        stripped = dict(payload)
                        stripped.pop("recent_log_lines", None)
                        return stripped
                    return payload

                def get_eval_qdrant(force_new: bool = False):
                    return eval_state["qdrant_client"]

                gw_client = TestClient(gw_main.app)
                orch_client = TestClient(orch_main.app)

                def routed_httpx_post(url, *args, **kwargs):
                    headers = kwargs.get("headers") or {}
                    json_body = kwargs.get("json")
                    if url.endswith("/evaluate"):
                        return gw_client.post("/evaluate", json=json_body, headers=headers)
                    if "/confirm/" in url:
                        token_part = url.split("/confirm/", 1)[1]
                        return gw_client.post(f"/confirm/{token_part}", headers=headers)
                    raise AssertionError(f"Unexpected httpx.post URL in eval: {url}")

                def run_single_incident(
                    split: str,
                    fault: str,
                    run_idx: int,
                    qclient,
                    strip_logs: bool,
                    inc_fault_map: Dict[str, str],
                ) -> Dict[str, Any]:
                    inc_id = f"eval-{split}-{run_idx:03d}-{uuid.uuid4().hex[:6]}"
                    fault_injectors[fault](inc_id)

                    run_rec: Dict[str, Any] = {
                        "split": split,
                        "run_index": run_idx,
                        "fault": fault,
                        "incident_id": inc_id,
                        "strip_logs": strip_logs,
                        "llm_calls": [],
                        "llm_failures": [],
                        "rate_limit_retries": 0,
                        "rate_limit_events": [],
                        "backoff_seconds": {"pre_confirm": 0.0, "post_confirm": 0.0},
                    }
                    with state_lock:
                        eval_state["run"] = run_rec
                        eval_state["phase"] = "pre_confirm"
                        eval_state["strip_logs"] = strip_logs
                        eval_state["qdrant_client"] = qclient

                    headers = {"X-Aegis-Key": eval_key}
                    counters_before = orch_client.get("/llm-call-counters").json()

                    # Phase 1: POST /incidents -> awaiting_approval (or terminal done/failed)
                    t_post0 = time.perf_counter()
                    post_resp = orch_client.post(
                        "/incidents",
                        json={"incident_id": inc_id, "description": NEUTRAL_DESCRIPTION},
                        headers=headers,
                    )
                    assert post_resp.status_code == 200, f"POST /incidents failed: {post_resp.text}"

                    phase1_state = None
                    deadline1 = time.perf_counter() + 240.0
                    while time.perf_counter() < deadline1:
                        cur = orch_client.get(f"/incidents/{inc_id}").json()
                        if cur.get("status") in ("awaiting_approval", "done", "failed"):
                            phase1_state = cur
                            break
                        time.sleep(0.02)
                    t_post1 = time.perf_counter()

                    raw_phase1 = t_post1 - t_post0
                    backoff_phase1 = run_rec["backoff_seconds"]["pre_confirm"]
                    machine_phase1 = max(0.0, raw_phase1 - backoff_phase1)

                    final_state = phase1_state
                    machine_confirm_to_done: Optional[float] = None
                    confirm_http_ms: Optional[float] = None

                    if phase1_state is not None and phase1_state.get("status") == "awaiting_approval":
                        # Deliberate small human pause; strictly outside machine timers
                        with state_lock:
                            eval_state["phase"] = "post_confirm"

                        t_conf0 = time.perf_counter()
                        conf_resp = orch_client.post(f"/incidents/{inc_id}/confirm", headers=headers)
                        confirm_http_ms = round((time.perf_counter() - t_conf0) * 1000.0, 2)
                        assert conf_resp.status_code == 200, f"POST /confirm failed: {conf_resp.text}"

                        deadline2 = time.perf_counter() + 240.0
                        while time.perf_counter() < deadline2:
                            cur = orch_client.get(f"/incidents/{inc_id}").json()
                            if cur.get("status") in ("done", "failed"):
                                final_state = cur
                                break
                            time.sleep(0.02)
                        t_conf1 = time.perf_counter()

                        raw_phase2 = t_conf1 - t_conf0
                        backoff_phase2 = run_rec["backoff_seconds"]["post_confirm"]
                        machine_confirm_to_done = round(max(0.0, raw_phase2 - backoff_phase2), 4)

                    with state_lock:
                        eval_state["run"] = None

                    counters_after = orch_client.get("/llm-call-counters").json()
                    role_calls = {
                        "detective": counters_after["detective_calls"] - counters_before["detective_calls"],
                        "remediator": counters_after["remediator_calls"] - counters_before["remediator_calls"],
                        "verifier": counters_after["verifier_calls"] - counters_before["verifier_calls"],
                        "communicator": counters_after["communicator_calls"] - counters_before["communicator_calls"],
                    }
                    role_calls["total"] = sum(role_calls.values())

                    fs = final_state or {}
                    status = fs.get("status", "timeout")
                    diag = fs.get("diagnosis") or {}
                    root_cause = diag.get("root_cause", "")
                    prop = fs.get("proposed_action") or {}
                    proposed_action_type = prop.get("action_type")
                    verdict_dict = fs.get("policy_verdict") or {}
                    event_log = fs.get("event_log") or []

                    recall_hit = any("[FAST PATH TRIGGERED]" in e for e in event_log)
                    recalled_from_id = None
                    for e in event_log:
                        if "[FAST PATH TRIGGERED] Recalled past resolution from incident '" in e:
                            recalled_from_id = e.split("incident '", 1)[1].split("'", 1)[0]
                            break
                    recalled_from_fault = inc_fault_map.get(recalled_from_id) if recalled_from_id else None

                    action_correct = check_action(fault, proposed_action_type)
                    if recall_hit and role_calls["detective"] == 0:
                        diag_correct: Optional[bool] = None
                        diag_hits: List[str] = []
                    else:
                        diag_correct, diag_hits = check_diagnosis(fault, root_cause)

                    verified_resolved = status == "done"
                    false_recall = False
                    if recall_hit:
                        if recalled_from_fault is not None and recalled_from_fault != fault:
                            false_recall = True
                        elif not action_correct:
                            false_recall = True

                    total_machine = (
                        round(machine_phase1 + machine_confirm_to_done, 4)
                        if machine_confirm_to_done is not None
                        else None
                    )
                    after_state_disk = stub_metrics.read_state(inc_id)

                    failure_reason = None
                    if status != "done":
                        failure_reason = next(
                            (e for e in reversed(event_log) if "failed" in e.lower() or "denied" in e.lower() or "error" in e.lower()),
                            f"status={status}",
                        )

                    answering_models = {
                        c["role"]: c["answered_model"] for c in run_rec["llm_calls"] if c.get("success")
                    }

                    result = {
                        "split": split,
                        "run_index": run_idx,
                        "fault": fault,
                        "incident_id": inc_id,
                        "strip_logs": strip_logs,
                        "status": status,
                        "verified_resolved": verified_resolved,
                        "post_execution_disk_status": after_state_disk.get("status"),
                        "action_proposed": proposed_action_type,
                        "allowed_actions": sorted(FIX_TABLE[fault]),
                        "action_correct": action_correct,
                        "diagnosis_root_cause": root_cause,
                        "diagnosis_correct": diag_correct,
                        "diagnosis_keyword_hits": diag_hits,
                        "policy_verdict": verdict_dict.get("verdict"),
                        "deciding_rule": verdict_dict.get("deciding_rule"),
                        "recall_hit": recall_hit,
                        "recalled_from_incident_id": recalled_from_id,
                        "recalled_from_fault": recalled_from_fault,
                        "false_recall": false_recall,
                        "llm_call_counts": role_calls,
                        "answering_models": answering_models,
                        "llm_calls_detail": run_rec["llm_calls"],
                        "llm_failures": run_rec["llm_failures"],
                        "rate_limit_retries": run_rec["rate_limit_retries"],
                        "rate_limit_events": run_rec["rate_limit_events"],
                        "timing": {
                            "post_to_awaiting_seconds": round(machine_phase1, 4)
                            if phase1_state and phase1_state.get("status") == "awaiting_approval"
                            else None,
                            "post_to_phase1_end_seconds": round(machine_phase1, 4),
                            "confirm_http_ms": confirm_http_ms,
                            "confirm_to_done_seconds": machine_confirm_to_done,
                            "total_machine_seconds": total_machine,
                            "excluded_backoff_pre_confirm_seconds": round(backoff_phase1, 4),
                            "excluded_backoff_post_confirm_seconds": round(run_rec["backoff_seconds"]["post_confirm"], 4),
                        },
                        "failure_reason": failure_reason,
                    }
                    inc_fault_map[inc_id] = fault
                    return result

                with (
                    gw_client,
                    orch_client,
                    patch("groq.Groq", InstrumentedGroq),
                    patch("orchestrator.main.analyze_incident", side_effect=wrap_detective),
                    patch("orchestrator.main.propose_remediation", side_effect=wrap_remediator),
                    patch("orchestrator.main.verify_remediation", side_effect=wrap_verifier),
                    patch("orchestrator.main.generate_postmortem", side_effect=wrap_communicator),
                    patch("orchestrator.main.get_current_metrics", side_effect=wrap_get_metrics),
                    patch("orchestrator.main.httpx.post", side_effect=routed_httpx_post),
                    patch("agents.remediator.httpx.post", side_effect=routed_httpx_post),
                    patch("memory_engine.memory.get_qdrant_client", side_effect=get_eval_qdrant),
                    patch.object(stub_metrics, "STATE_FILE_PATH", temp_state),
                    patch.object(stub_metrics, "LOCK_FILE_PATH", temp_lock),
                    patch.object(executor, "STATE_HOST_PATH", temp_state),
                ):
                    inc_fault_map: Dict[str, str] = {}

                    # ----------------------------------------------------------
                    # 1a. Cold path: 6 faults x 5 runs (memory empty each run)
                    # ----------------------------------------------------------
                    cold_runs: List[Dict[str, Any]] = []
                    print("=== 1a. Cold Path Evaluation (6 faults x 5 runs = 30) ===")
                    run_no = 0
                    for rep in range(1, 6):
                        for fault in FAULTS:
                            run_no += 1
                            qc = QdrantClient(":memory:")
                            memory_mod.ensure_collection_exists(qc)
                            try:
                                r = run_single_incident("cold", fault, run_no, qc, False, inc_fault_map)
                            finally:
                                qc.close()
                            cold_runs.append(r)
                            print(
                                f"  [COLD {run_no:02d}/30] {fault:18s} | act={r['action_proposed']} (ok={r['action_correct']}) "
                                f"| diag_ok={r['diagnosis_correct']} | status={r['status']} | total={r['timing']['total_machine_seconds']}s"
                            )

                    # ----------------------------------------------------------
                    # 1b. Hard set: same 6 faults x 5 runs with logs removed
                    # ----------------------------------------------------------
                    hard_runs: List[Dict[str, Any]] = []
                    print("\n=== 1b. Hard Set Evaluation (Metrics Only, 6 faults x 5 runs = 30) ===")
                    run_no = 0
                    for rep in range(1, 6):
                        for fault in FAULTS:
                            run_no += 1
                            qc = QdrantClient(":memory:")
                            memory_mod.ensure_collection_exists(qc)
                            try:
                                r = run_single_incident("hard", fault, run_no, qc, True, inc_fault_map)
                            finally:
                                qc.close()
                            hard_runs.append(r)
                            print(
                                f"  [HARD {run_no:02d}/30] {fault:18s} | act={r['action_proposed']} (ok={r['action_correct']}) "
                                f"| diag_ok={r['diagnosis_correct']} | status={r['status']} | total={r['timing']['total_machine_seconds']}s"
                            )

                    # ----------------------------------------------------------
                    # 1c. Memory: seed 1 resolved incident per fault, 36 pair checks, 3 repeats per fault
                    # ----------------------------------------------------------
                    mem_qdrant = QdrantClient(":memory:")
                    memory_mod.ensure_collection_exists(mem_qdrant)
                    qdrant_to_close.append(mem_qdrant)

                    memory_seed_runs: List[Dict[str, Any]] = []
                    seeded_fault_inc_ids: Dict[str, Optional[str]] = {f: None for f in FAULTS}
                    print("\n=== 1c-i. Memory Seeding (1 resolved incident per fault) ===")
                    seed_no = 0
                    for fault in FAULTS:
                        for attempt in range(1, 4):
                            seed_no += 1
                            r = run_single_incident("memory_seed", fault, seed_no, mem_qdrant, False, inc_fault_map)
                            memory_seed_runs.append(r)
                            print(
                                f"  [SEED {seed_no:02d}] {fault:18s} attempt={attempt} | act={r['action_proposed']} "
                                f"| status={r['status']} | recall_hit={r['recall_hit']}"
                            )
                            if r["status"] == "done":
                                seeded_fault_inc_ids[fault] = r["incident_id"]
                                break

                    # Check all 36 stored-vs-new fault pairs directly against each stored memory point
                    records, _ = mem_qdrant.scroll(
                        collection_name=memory_mod.COLLECTION_NAME,
                        limit=100,
                        with_payload=True,
                        with_vectors=True,
                    )
                    by_inc_id = {str((rec.payload or {}).get("incident_id")): rec for rec in records}

                    pair_checks: List[Dict[str, Any]] = []
                    print("\n=== 1c-ii. Memory 36 Stored-vs-New Pair False-Recall Check ===")
                    with state_lock:
                        eval_state["strip_logs"] = False
                    for stored_fault in FAULTS:
                        seed_id = seeded_fault_inc_ids.get(stored_fault)
                        stored_rec = by_inc_id.get(seed_id) if seed_id else None
                        for new_fault in FAULTS:
                            if stored_rec is None:
                                pair_checks.append(
                                    {
                                        "stored_fault": stored_fault,
                                        "new_fault": new_fault,
                                        "expected_recall": stored_fault == new_fault,
                                        "recalled": False,
                                        "false_recall": False,
                                        "missed_expected_recall": stored_fault == new_fault,
                                        "note": "seed_not_resolved",
                                    }
                                )
                                continue

                            pair_qc = QdrantClient(":memory:")
                            memory_mod.ensure_collection_exists(pair_qc)
                            try:
                                pair_qc.upsert(
                                    collection_name=memory_mod.COLLECTION_NAME,
                                    points=[
                                        PointStruct(
                                            id=stored_rec.id,
                                            vector=stored_rec.vector,
                                            payload=stored_rec.payload,
                                        )
                                    ],
                                )
                                eval_state["qdrant_client"] = pair_qc
                                probe_id = f"eval-pair-{uuid.uuid4().hex[:8]}"
                                fault_injectors[new_fault](probe_id)
                                new_metrics = orig_get_metrics(probe_id)
                                fault_sig = (
                                    f"Description: {NEUTRAL_DESCRIPTION} | "
                                    f"Metrics: status={new_metrics.get('status')}, "
                                    f"cpu={new_metrics.get('cpu_percent', 0.0)}%, "
                                    f"error_rate={new_metrics.get('error_rate', 0.0)}"
                                )
                                hit = memory_mod.recall(
                                    fault_sig, similarity_threshold=RECALL_THRESHOLD, metrics=new_metrics
                                )
                            finally:
                                pair_qc.close()

                            recalled = hit is not None
                            expected = stored_fault == new_fault
                            pair_checks.append(
                                {
                                    "stored_fault": stored_fault,
                                    "new_fault": new_fault,
                                    "expected_recall": expected,
                                    "recalled": recalled,
                                    "score": round(float(hit["similarity_score"]), 4) if hit else None,
                                    "recalled_action": (hit.get("action_taken") or {}).get("action_type") if hit else None,
                                    "false_recall": (not expected) and recalled,
                                    "missed_expected_recall": expected and (not recalled),
                                }
                            )

                    false_pair_count = sum(1 for p in pair_checks if p["false_recall"])
                    same_pair_hits = sum(1 for p in pair_checks if p["expected_recall"] and p["recalled"])
                    print(f"  -> Pair check complete: diagonal recall={same_pair_hits}/6, cross-fault false_recalls={false_pair_count}/30 (total pairs={len(pair_checks)}/36)")

                    # 3 repeats per fault against the 6-fault memory store (18 end-to-end runs)
                    memory_repeat_runs: List[Dict[str, Any]] = []
                    print("\n=== 1c-iii. Memory Repeats Evaluation (6 faults x 3 runs = 18) ===")
                    rep_no = 0
                    for rep in range(1, 4):
                        for fault in FAULTS:
                            rep_no += 1
                            r = run_single_incident("memory_repeat", fault, rep_no, mem_qdrant, False, inc_fault_map)
                            memory_repeat_runs.append(r)
                            print(
                                f"  [MEM  {rep_no:02d}/18] {fault:18s} | recall={r['recall_hit']} (false={r['false_recall']}) "
                                f"| act={r['action_proposed']} (ok={r['action_correct']}) | status={r['status']} "
                                f"| llm_calls={r['llm_call_counts']['total']} | total={r['timing']['total_machine_seconds']}s"
                            )

                # Aggregate metrics cleanly
                def summarize_split(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
                    n = len(runs)
                    action_ok = sum(1 for r in runs if r["action_correct"])
                    diag_runs = [r for r in runs if r["diagnosis_correct"] is not None]
                    diag_ok = sum(1 for r in diag_runs if r["diagnosis_correct"])
                    resolved_ok = sum(1 for r in runs if r["verified_resolved"])
                    recall_hits = sum(1 for r in runs if r["recall_hit"])
                    false_recalls = sum(1 for r in runs if r["false_recall"])
                    failed_runs = [r for r in runs if not r["verified_resolved"]]

                    model_counts = Counter()
                    role_call_totals = Counter()
                    rl_retry_total = sum(r["rate_limit_retries"] for r in runs)
                    llm_fail_total = sum(len(r["llm_failures"]) for r in runs)
                    for r in runs:
                        for c in r["llm_calls_detail"]:
                            if c.get("success") and c.get("answered_model"):
                                model_counts[c["answered_model"]] += 1
                        for k, v in r["llm_call_counts"].items():
                            role_call_totals[k] += v

                    per_fault = {}
                    for f in FAULTS:
                        fr = [r for r in runs if r["fault"] == f]
                        fdiag = [r for r in fr if r["diagnosis_correct"] is not None]
                        per_fault[f] = {
                            "n": len(fr),
                            "action_correct": sum(1 for r in fr if r["action_correct"]),
                            "diagnosis_correct": sum(1 for r in fdiag if r["diagnosis_correct"]),
                            "diagnosis_n": len(fdiag),
                            "verified_resolved": sum(1 for r in fr if r["verified_resolved"]),
                            "recall_hits": sum(1 for r in fr if r["recall_hit"]),
                            "false_recalls": sum(1 for r in fr if r["false_recall"]),
                        }

                    return {
                        "total_runs": n,
                        "action_correct": action_ok,
                        "diagnosis_correct": diag_ok,
                        "diagnosis_evaluated_runs": len(diag_runs),
                        "verified_resolved": resolved_ok,
                        "failed_runs_count": len(failed_runs),
                        "recall_hits": recall_hits,
                        "false_recalls": false_recalls,
                        "rate_limit_retries": rl_retry_total,
                        "llm_call_failures": llm_fail_total,
                        "llm_calls_by_role": dict(role_call_totals),
                        "answering_models": dict(model_counts),
                        "post_to_awaiting_seconds": timing_summary(
                            [r["timing"]["post_to_awaiting_seconds"] for r in runs]
                        ),
                        "confirm_to_done_seconds": timing_summary(
                            [r["timing"]["confirm_to_done_seconds"] for r in runs]
                        ),
                        "total_machine_seconds": timing_summary(
                            [r["timing"]["total_machine_seconds"] for r in runs]
                        ),
                        "per_fault": per_fault,
                    }

                all_runs = cold_runs + hard_runs + memory_seed_runs + memory_repeat_runs
                total_model_counts = Counter()
                for r in all_runs:
                    for c in r["llm_calls_detail"]:
                        if c.get("success") and c.get("answered_model"):
                            total_model_counts[c["answered_model"]] += 1

                payload = {
                    "metadata": {
                        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "docker_server_version": docker_server_version,
                        "sandbox_image": executor.IMAGE_TAG,
                        "sandbox_mode": os.environ["AEGIS_SANDBOX_MODE"],
                        "recall_threshold": RECALL_THRESHOLD,
                        "embedding_model_warmup_seconds": embedding_warmup_sec,
                        "neutral_description": NEUTRAL_DESCRIPTION,
                        "desired_action_type_sent": False,
                        "fix_table": {k: sorted(v) for k, v in FIX_TABLE.items()},
                        "diagnosis_rubric": DIAGNOSIS_RUBRIC,
                    },
                    "summary": {
                        "cold": summarize_split(cold_runs),
                        "hard": summarize_split(hard_runs),
                        "memory_seed": summarize_split(memory_seed_runs),
                        "memory_repeat": summarize_split(memory_repeat_runs),
                        "memory_36_pair_check": {
                            "total_pairs": len(pair_checks),
                            "same_fault_expected_pairs": 6,
                            "same_fault_recall_hits": same_pair_hits,
                            "cross_fault_pairs": 30,
                            "false_recalls": false_pair_count,
                        },
                        "overall_answering_models": dict(total_model_counts),
                        "overall_rate_limit_retries": sum(r["rate_limit_retries"] for r in all_runs),
                        "overall_llm_failures": sum(len(r["llm_failures"]) for r in all_runs),
                    },
                    "runs": {
                        "cold": cold_runs,
                        "hard": hard_runs,
                        "memory_seed": memory_seed_runs,
                        "memory_repeat": memory_repeat_runs,
                    },
                    "pair_checks": pair_checks,
                }

                out_path = os.path.join(ROOT_DIR, "eval", "results.json")
                with open(out_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2)
                print(f"\nSaved raw evaluation data to {out_path}")
        finally:
            for qc in qdrant_to_close:
                try:
                    qc.close()
                except Exception:
                    pass
            gc.collect()
            for k, v in orig_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
