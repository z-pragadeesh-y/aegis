"""Independent post-action stability verification and automatic rollback for the Docker lab."""

import http.client
import os
import time
from typing import Any, Dict, List, Optional

from lab.actions import rollback_lab_action
from lab.common import SERVICE_HOST_PORTS
from lab.observe import observe_lab


def _count_unhealthy_services(snap: Dict[str, Any]) -> int:
    svcs = snap.get("services") or {}
    unhealthy = 0
    for name in ("web", "orders", "store"):
        s = svcs.get(name) or {}
        if not (s.get("running") and s.get("network_connected") and s.get("health_ok") and not s.get("oom_killed")):
            unhealthy += 1
    return unhealthy


def _max_error_rate(snap: Dict[str, Any]) -> float:
    svcs = snap.get("services") or {}
    rates = [float(snap.get("error_rate") or 0.0)]
    for name in ("web", "orders", "store", "loadgen"):
        s = svcs.get(name) or {}
        rates.append(float(s.get("error_rate") or 0.0))
    return max(rates)


def _quick_web_probe() -> Dict[str, Any]:
    health_ok = False
    checkout_ok = False
    for path, key in (("/health", "health_ok"), ("/checkout", "checkout_ok")):
        conn = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", SERVICE_HOST_PORTS["web"], timeout=2.0)
            conn.request("GET", path)
            resp = conn.getresponse()
            resp.read()
            if key == "health_ok":
                health_ok = resp.status == 200
            else:
                checkout_ok = resp.status == 200
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return {"health_ok": health_ok, "checkout_ok": checkout_ok}


def _snapshot_is_healthy(snap: Dict[str, Any], quick: Dict[str, Any]) -> bool:
    web_err = float(((snap.get("services") or {}).get("web") or {}).get("error_rate") or 0.0)
    return (
        snap.get("status") == "healthy"
        and web_err < 0.25
        and bool(quick.get("health_ok"))
        and bool(quick.get("checkout_ok"))
    )


def verify_recovery_and_maybe_rollback(
    exec_res: Dict[str, Any],
    before_metrics: Dict[str, Any],
    stability_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Probe service health and web error rate across AEGIS_STABILITY_SECONDS (default 20s).
    Never trusts a single healthy probe. Automatically rolls back reversible actions when
    not recovered and worse than before.
    """
    window_s = float(
        stability_seconds if stability_seconds is not None else os.getenv("AEGIS_STABILITY_SECONDS", "20")
    )
    window_s = max(2.0, window_s)

    t0 = time.perf_counter()
    # Sleep 1.0s past integer-second boundary so Docker logs(since=...) excludes pre-action errors
    time.sleep(1.0)
    post_action_since = int(time.time())
    time.sleep(1.5)

    deadline = t0 + window_s
    samples: List[Dict[str, Any]] = []
    saw_healthy = False
    flapped_after_healthy = False
    first_healthy_at: Optional[float] = None
    last_snap: Dict[str, Any] = before_metrics

    while True:
        snap = observe_lab(since_ts=post_action_since)
        quick = _quick_web_probe()
        ok = _snapshot_is_healthy(snap, quick)
        now_rel = round(time.perf_counter() - t0, 3)

        if ok:
            if not saw_healthy:
                saw_healthy = True
                first_healthy_at = now_rel
        elif saw_healthy:
            flapped_after_healthy = True

        samples.append(
            {
                "t": now_rel,
                "status": snap.get("status"),
                "web_error_rate": ((snap.get("services") or {}).get("web") or {}).get("error_rate"),
                "orders_cpu": ((snap.get("services") or {}).get("orders") or {}).get("cpu_percent"),
                "quick_ok": quick.get("health_ok") and quick.get("checkout_ok"),
                "healthy": ok,
            }
        )
        last_snap = snap

        remaining = deadline - time.perf_counter()
        if len(samples) >= 2 and remaining <= 0:
            break
        time.sleep(min(1.5, max(0.3, remaining)))

    elapsed_total = round(time.perf_counter() - t0, 3)

    trailing_healthy = len(samples) >= 2 and samples[-1]["healthy"] and samples[-2]["healthy"]
    if trailing_healthy and not flapped_after_healthy:
        outcome = "recovered"
    elif saw_healthy and (flapped_after_healthy or not samples[-1]["healthy"]):
        outcome = "unstable"
    else:
        outcome = "not_recovered"

    before_err = _max_error_rate(before_metrics)
    after_err = _max_error_rate(last_snap)
    before_unhealthy = _count_unhealthy_services(before_metrics)
    after_unhealthy = _count_unhealthy_services(last_snap)
    is_worse = (after_err > before_err + 0.05) or (after_unhealthy > before_unhealthy)

    result: Dict[str, Any] = {
        "outcome": outcome,
        "resolved": outcome == "recovered",
        "stability_seconds": window_s,
        "time_to_recover_seconds": elapsed_total if outcome == "recovered" else None,
        "first_healthy_seconds": first_healthy_at,
        "samples_checked": len(samples),
        "samples": samples,
        "reversible": bool(exec_res.get("reversible")),
        "rolled_back": False,
        "rollback_detail": None,
        "rollback_note": exec_res.get("rollback_note"),
        "before_error_rate": before_err,
        "after_error_rate": after_err,
        "before_unhealthy_services": before_unhealthy,
        "after_unhealthy_services": after_unhealthy,
        "worse_than_before": is_worse,
        "after_metrics": last_snap,
    }

    if outcome in ("not_recovered", "unstable") and is_worse:
        if exec_res.get("reversible") and exec_res.get("rollback_snapshot"):
            rb_detail = rollback_lab_action(exec_res["rollback_snapshot"])
            result["rolled_back"] = bool(rb_detail.get("restored"))
            result["rollback_detail"] = rb_detail
            if result["rolled_back"]:
                result["outcome"] = "rolled_back"
                result["rollback_note"] = "Automatically rolled back reversible action after worse post-action state."
        else:
            result["rollback_note"] = (
                exec_res.get("rollback_note")
                or "Irreversible action cannot be undone automatically."
            )

    return result
