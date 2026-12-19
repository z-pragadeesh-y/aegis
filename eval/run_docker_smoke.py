"""Live 6-cold + 2-repeat DockerTarget evaluation smoke runner (Batch 8)."""

import gc
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import groq as groq_sdk
from dotenv import load_dotenv
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lab.common import GROUND_TRUTH_PATH, LAB_FAULTS
from lab.reset import reset_lab, stop_lab
import memory_engine.memory as memory_mod
import orchestrator.main as orch_main
import policy_gateway.main as gw_main
from target import get_target

EXPECTED_ROOT_SERVICE = {
    "memory_leak": "orders",
    "cpu_burn": "orders",
    "slow_dependency": "store",
    "dependency_crash": "store",
    "network_partition": "orders",
    "bad_deploy": "orders",
}

EXPECTED_ACTIONS = {
    "memory_leak": {"restart_service", "restart_instance", "replace_instance"},
    "cpu_burn": {"throttle_process", "restart_service", "restart_instance"},
    "slow_dependency": {"restart_service", "restart_instance"},
    "dependency_crash": {"restart_service", "restart_instance", "replace_instance"},
    "network_partition": {"reroute_traffic", "restart_instance"},
    "bad_deploy": {"rollback_deploy"},
}

NEUTRAL_DESCRIPTION = "Automated production alert: web checkout latency and failure ratio elevated"


def main() -> int:
    load_dotenv(ROOT_DIR / ".env")
    if not os.getenv("GROQ_API_KEY"):
        raise RuntimeError("GROQ_API_KEY is required for live smoke evaluation")

    max_calls = int(os.getenv("AEGIS_MAX_SMOKE_CALLS", "30"))
    smoke_key = "aegis-batch8-live-smoke-key"

    with tempfile.TemporaryDirectory(prefix="aegis_b8_smoke_", ignore_cleanup_errors=True) as tmpdir:
        tmp_path = Path(tmpdir)
        temp_db = str(tmp_path / "smoke_audit.db")
        qdrant_dir = str(tmp_path / "smoke_qdrant")
        os.makedirs(qdrant_dir, exist_ok=True)
        qclient = QdrantClient(path=qdrant_dir)
        memory_mod.ensure_collection_exists(qclient)

        orig_env = {k: os.environ.get(k) for k in ("SQLITE_DB_PATH", "AEGIS_APPROVAL_KEY", "AEGIS_SERVICE_KEY", "AEGIS_TARGET", "AEGIS_STABILITY_SECONDS", "AEGIS_VERIFIER_LLM")}
        os.environ["SQLITE_DB_PATH"] = temp_db
        os.environ["AEGIS_APPROVAL_KEY"] = smoke_key
        os.environ["AEGIS_SERVICE_KEY"] = smoke_key + "-svc"
        os.environ["AEGIS_TARGET"] = "docker"
        os.environ["AEGIS_STABILITY_SECONDS"] = "4"
        os.environ["AEGIS_VERIFIER_LLM"] = "0"

        gw_main.DB_PATH = temp_db
        gw_main.init_db()
        gw_main.pending_tokens.clear()
        orch_main.incidents_db.clear()
        orch_main.approval_tokens.clear()

        call_lock = threading.Lock()
        total_live_calls = {"count": 0}
        real_groq_cls = groq_sdk.Groq

        class BudgetedCompletions:
            def __init__(self, real_comp):
                self._real = real_comp

            def create(self, **kwargs):
                with call_lock:
                    if total_live_calls["count"] >= max_calls:
                        raise RuntimeError(f"Live call hard cap exceeded ({max_calls})")
                    total_live_calls["count"] += 1
                return self._real.create(**kwargs)

        class BudgetedChat:
            def __init__(self, real_chat):
                self.completions = BudgetedCompletions(real_chat.completions)

        class BudgetedGroq:
            def __init__(self, api_key=None, **kwargs):
                self._real = real_groq_cls(api_key=api_key, **kwargs)
                self.models = self._real.models
                self.chat = BudgetedChat(self._real.chat)

        target = get_target("docker")
        results: List[Dict[str, Any]] = []

        try:
            with (
                TestClient(gw_main.app) as gw_client,
                TestClient(orch_main.app) as orch_client,
                patch("agents.llm.groq.Groq", BudgetedGroq),
                patch("memory_engine.memory.get_qdrant_client", lambda force_new=False: qclient),
                patch("orchestrator.main.memory_recall", memory_mod.recall),
                patch("orchestrator.main.memory_remember", memory_mod.remember),
                patch("orchestrator.main.record_memory_outcome", memory_mod.record_memory_outcome),
            ):
                def routed_post(url, *args, **kwargs):
                    hdrs = kwargs.get("headers") or {}
                    if url.endswith("/evaluate"):
                        return gw_client.post("/evaluate", json=kwargs.get("json"), headers=hdrs)
                    if "/confirm/" in url:
                        return gw_client.post(f"/confirm/{url.split('/confirm/', 1)[1]}", headers=hdrs)
                    raise AssertionError(f"Unexpected HTTP post URL: {url}")

                with (
                    patch("orchestrator.main.httpx.post", side_effect=routed_post),
                    patch("agents.remediator.httpx.post", side_effect=routed_post),
                ):
                    def run_one(phase: str, idx: int, fault_name: str, inc_id: str) -> Dict[str, Any]:
                        reset_lab(timeout_sec=60.0)
                        target.inject_fault(fault_name, severity=1.0)
                        # Read ground truth ONLY for post-run scoring, never sent to agents
                        with open(GROUND_TRUTH_PATH, "r", encoding="utf-8") as gtf:
                            gt = json.load(gtf)

                        calls_before = total_live_calls["count"]
                        t0 = time.perf_counter()
                        hdrs = {"X-Aegis-Key": smoke_key}
                        r_post = orch_client.post(
                            "/incidents",
                            json={"incident_id": inc_id, "description": NEUTRAL_DESCRIPTION},
                            headers=hdrs,
                        )
                        assert r_post.status_code == 200

                        st: Dict[str, Any] = {}
                        dl1 = time.perf_counter() + 90.0
                        while time.perf_counter() < dl1:
                            st = orch_client.get(f"/incidents/{inc_id}").json()
                            if st.get("status") in ("awaiting_approval", "done", "failed"):
                                break
                            time.sleep(0.1)

                        if st.get("status") == "awaiting_approval":
                            assert orch_client.post(f"/incidents/{inc_id}/confirm", headers=hdrs).status_code == 200
                            dl2 = time.perf_counter() + 90.0
                            while time.perf_counter() < dl2:
                                st = orch_client.get(f"/incidents/{inc_id}").json()
                                if st.get("status") in ("done", "failed"):
                                    break
                                time.sleep(0.2)

                        elapsed_s = round(time.perf_counter() - t0, 2)
                        calls_used = total_live_calls["count"] - calls_before
                        diag = st.get("diagnosis") or {}
                        prop = st.get("proposed_action") or {}
                        ver = st.get("verification") or {}
                        ev_log = st.get("event_log") or []

                        expected_svc = EXPECTED_ROOT_SERVICE[gt["active_fault"]]
                        expected_acts = EXPECTED_ACTIONS[gt["active_fault"]]
                        fast_path = any("[FAST PATH TRIGGERED]" in e for e in ev_log)
                        recovered = ver.get("outcome") == "recovered"
                        root_svc_ok = None if fast_path else (diag.get("root_cause_service") == expected_svc)
                        action_ok = (prop.get("action_type") in expected_acts) and (prop.get("target") == expected_svc)

                        row = {
                            "phase": phase,
                            "index": idx,
                            "fault": fault_name,
                            "ground_truth_fault": gt.get("active_fault"),
                            "incident_id": inc_id,
                            "fast_path": fast_path,
                            "status": st.get("status"),
                            "root_cause_service": diag.get("root_cause_service"),
                            "expected_root_service": expected_svc,
                            "root_svc_ok": root_svc_ok,
                            "proposed_action": prop.get("action_type"),
                            "proposed_target": prop.get("target"),
                            "action_ok": action_ok,
                            "verification_outcome": ver.get("outcome"),
                            "recovered": recovered,
                            "evidence_verified": diag.get("verified_evidence_count"),
                            "evidence_dropped": diag.get("dropped_evidence_count"),
                            "confidence": diag.get("confidence"),
                            "needs_human_review": st.get("needs_human_review"),
                            "llm_calls": calls_used,
                            "seconds": elapsed_s,
                            "root_cause_text": diag.get("root_cause"),
                        }
                        print("SMOKE_ROW=" + json.dumps(row))
                        return row

                    print("=== BATCH 8 LIVE SMOKE: 6 COLD RUNS ===")
                    recovered_faults: List[str] = []
                    for i, fault in enumerate(LAB_FAULTS, start=1):
                        r = run_one("cold", i, fault, f"b8-cold-{i}")
                        results.append(r)
                        if r["recovered"] and not r["needs_human_review"]:
                            recovered_faults.append(fault)

                    repeat_candidates = recovered_faults[:2]
                    print(f"=== BATCH 8 LIVE SMOKE: 2 FAST-PATH REPEATS ({repeat_candidates}) ===")
                    for j, fault in enumerate(repeat_candidates, start=1):
                        r = run_one("fast_path", j, fault, f"b8-fast-{j}")
                        results.append(r)

            print(f"TOTAL_LIVE_LLM_CALLS={total_live_calls['count']}")
            out_file = ROOT_DIR / "eval" / "batch8_smoke_results.json"
            with open(out_file, "w", encoding="utf-8") as fh:
                json.dump({"total_live_llm_calls": total_live_calls["count"], "rows": results}, fh, indent=2)
            print("Saved live smoke output to", out_file)
            return 0
        finally:
            try:
                stop_lab()
            except Exception:
                pass
            qclient.close()
            gc.collect()
            for k, v in orig_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    raise SystemExit(main())
