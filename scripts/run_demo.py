"""Run one end-to-end incident lifecycle against the real Docker lab and running Orchestrator/Gateway."""

import argparse
import os
import sys
import time
import uuid
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from lab.common import LAB_FAULTS
from lab.faults import inject_fault
from lab.reset import reset_lab, stop_lab


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="End-to-end Aegis demo on the real multi-container Docker lab.")
    p.add_argument("--fault", default="memory_leak", choices=LAB_FAULTS, help="Lab fault to inject.")
    p.add_argument("--service", default=None, choices=("web", "orders", "store"), help="Optional target service override.")
    p.add_argument("--severity", type=float, default=1.0, help="Fault severity (0.1 - 2.0).")
    p.add_argument("--orchestrator-url", default="http://127.0.0.1:8002")
    p.add_argument("--gateway-url", default="http://127.0.0.1:8001")
    p.add_argument("--auto-confirm", action="store_true", help="Confirm without interactive prompt.")
    p.add_argument("--keep-lab", action="store_true", help="Leave lab containers running after completion.")
    return p.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT_DIR / ".env")
    args = parse_args()

    key = os.getenv("AEGIS_APPROVAL_KEY", "").strip()
    if not key:
        print("ERROR: AEGIS_APPROVAL_KEY is required in environment or .env.", file=sys.stderr)
        return 1
    if not os.getenv("GROQ_API_KEY", "").strip():
        print("ERROR: GROQ_API_KEY is required in environment or .env.", file=sys.stderr)
        return 1

    hdrs = {"X-Aegis-Key": key}

    # Check live Orchestrator & Gateway before mutating lab containers
    try:
        r_orch = httpx.get(f"{args.orchestrator_url}/incidents", headers=hdrs, timeout=5.0)
        r_gw = httpx.get(f"{args.gateway_url}/audit-log/verify", headers=hdrs, timeout=5.0)
        if r_orch.status_code != 200 or r_gw.status_code != 200:
            print(f"ERROR: Auth or service check failed (orch={r_orch.status_code}, gw={r_gw.status_code}).", file=sys.stderr)
            return 1
    except Exception as exc:
        print(f"ERROR: Could not reach Orchestrator/Gateway ({exc}). Start services via scripts/start_all.py.", file=sys.stderr)
        return 1

    inc_id = f"demo-{args.fault}-{uuid.uuid4().hex[:6]}"
    try:
        print("[1/5] Resetting Docker lab (web -> orders -> store + loadgen)...")
        reset_lab(timeout_sec=60.0)

        print(f"[2/5] Injecting fault '{args.fault}' (service={args.service or 'default'}, severity={args.severity})...")
        inject_fault(args.fault, severity=args.severity, service=args.service)

        print(f"[3/5] Triggering unhinted incident '{inc_id}' on Orchestrator...")
        r = httpx.post(
            f"{args.orchestrator_url}/incidents",
            json={
                "incident_id": inc_id,
                "description": "Automated monitoring alert: web checkout latency and error ratio elevated",
            },
            headers=hdrs,
            timeout=15.0,
        )
        r.raise_for_status()

        st = {}
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            st = httpx.get(f"{args.orchestrator_url}/incidents/{inc_id}", headers=hdrs, timeout=10.0).json()
            if st.get("status") in ("awaiting_approval", "done", "failed"):
                break
            time.sleep(0.5)

        diag = st.get("diagnosis") or {}
        prop = st.get("proposed_action") or {}
        pv = st.get("policy_verdict") or {}
        print(f"  Status           : {st.get('status')}")
        print(f"  Root service     : {diag.get('root_cause_service')} (confidence={diag.get('confidence')})")
        print(f"  Root cause       : {diag.get('root_cause')}")
        print(f"  Proposed action  : {prop.get('action_type')} on target '{prop.get('target')}'")
        print(f"  Policy verdict   : {pv.get('verdict')} ({pv.get('deciding_rule')})")

        if st.get("status") == "awaiting_approval":
            if not args.auto_confirm:
                ans = input("[4/5] Press Enter to confirm remediation (or type 'abort' to cancel): ").strip().lower()
                if ans in ("abort", "n", "no"):
                    print("Aborted cleanly prior to execution.")
                    return 0
            else:
                print("[4/5] Confirming remediation (--auto-confirm)...")

            r_conf = httpx.post(f"{args.orchestrator_url}/incidents/{inc_id}/confirm", headers=hdrs, timeout=15.0)
            r_conf.raise_for_status()

            deadline2 = time.monotonic() + 120.0
            while time.monotonic() < deadline2:
                st = httpx.get(f"{args.orchestrator_url}/incidents/{inc_id}", headers=hdrs, timeout=10.0).json()
                if st.get("status") in ("done", "failed"):
                    break
                time.sleep(0.5)

        ver = st.get("verification") or {}
        print("[5/5] Final outcome:")
        print(f"  Final status     : {st.get('status')}")
        print(f"  Verification     : outcome={ver.get('outcome')}, samples={ver.get('samples_checked')}, rolled_back={ver.get('rolled_back')}")
        if st.get("postmortem"):
            print(f"  Postmortem       : {st['postmortem']}")

        chain = httpx.get(f"{args.gateway_url}/audit-log/verify", headers=hdrs, timeout=10.0).json()
        print(f"  Audit hash chain : valid={chain.get('valid')} (checked_rows={chain.get('checked_rows')})")
        return 0 if st.get("status") == "done" else 1
    finally:
        if not args.keep_lab:
            try:
                stop_lab()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
