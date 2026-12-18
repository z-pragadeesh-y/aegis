"""Fault injectors for the real Docker lab (all injected via Docker SDK / exec)."""

import json
import random
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import httpx

from lab.common import (
    GROUND_TRUTH_PATH,
    IMAGE_V1,
    IMAGE_V2,
    LAB_FAULTS,
    NETWORK_NAME,
    SERVICE_HOST_PORTS,
    ensure_lab_images,
    exec_admin,
    get_docker_client,
    get_service_container,
    run_compose,
)


def _record_ground_truth(
    fault_type: str,
    target: str,
    severity: float,
    inject_seconds: float,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    payload: Dict[str, Any] = {
        "active_fault": fault_type,
        "target_service": target,
        "severity": float(severity),
        "injected_at": datetime.now(timezone.utc).isoformat(),
        "inject_seconds": round(inject_seconds, 3),
    }
    if extra:
        payload.update(extra)
    with open(GROUND_TRUTH_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)


def set_circuit_breaker(enabled: bool) -> str:
    """Toggle circuit-breaker switch inside the orders container via Docker exec."""
    client = get_docker_client()
    try:
        return exec_admin(client, "orders", "/admin/circuit_breaker", {"enabled": bool(enabled)})
    finally:
        client.close()


def inject_fault(
    fault_type: str,
    severity: float = 1.0,
    target: Optional[str] = None,
    wait_seconds: float = 20.0,
    service: Optional[str] = None,
) -> Dict[str, Any]:
    """Inject one of the 6 real lab faults via Docker SDK / container loopback exec."""
    if fault_type not in LAB_FAULTS:
        raise ValueError(f"Unknown lab fault '{fault_type}'. Valid faults: {LAB_FAULTS}")

    chosen_service = service or target
    if chosen_service is not None and chosen_service not in ("web", "orders", "store"):
        raise ValueError(f"Unknown service '{chosen_service}'. Valid services: ('web', 'orders', 'store')")

    sev = max(0.1, min(float(severity), 2.0))
    t0 = time.perf_counter()
    ensure_lab_images()

    client = get_docker_client()
    try:
        if fault_type == "memory_leak":
            svc = chosen_service or "orders"
            exec_admin(client, svc, "/admin/noise", {"count": random.randint(1, 3)})
            exec_admin(client, svc, "/admin/memory_leak", {"severity": sev})
            container = get_service_container(client, svc)
            assert container is not None
            deadline = time.perf_counter() + wait_seconds
            oom_triggered = False
            while time.perf_counter() < deadline:
                container.reload()
                state = (container.attrs or {}).get("State") or {}
                if state.get("OOMKilled"):
                    oom_triggered = True
                    break
                time.sleep(0.2)
            # Allow dependants (web / loadgen) to record failed calls
            time.sleep(1.0)
            elapsed = round(time.perf_counter() - t0, 3)
            _record_ground_truth(fault_type, svc, sev, elapsed, {"oom_triggered": oom_triggered})
            return {"status": "injected", "target": svc, "inject_seconds": elapsed, "oom_triggered": oom_triggered}

        if fault_type == "cpu_burn":
            svc = chosen_service or "orders"
            exec_admin(client, svc, "/admin/noise", {"count": random.randint(1, 3)})
            exec_admin(client, svc, "/admin/cpu_burn", {"severity": sev})
            time.sleep(1.8)
            elapsed = round(time.perf_counter() - t0, 3)
            _record_ground_truth(fault_type, svc, sev, elapsed)
            return {"status": "injected", "target": svc, "inject_seconds": elapsed}

        if fault_type == "slow_dependency":
            svc = chosen_service or "store"
            exec_admin(client, svc, "/admin/noise", {"count": random.randint(1, 3)})
            exec_admin(client, svc, "/admin/slow_dependency", {"severity": sev})
            time.sleep(2.2)
            elapsed = round(time.perf_counter() - t0, 3)
            _record_ground_truth(fault_type, svc, sev, elapsed)
            return {"status": "injected", "target": svc, "inject_seconds": elapsed}

        if fault_type == "dependency_crash":
            svc = chosen_service or "store"
            caller = "web" if svc == "orders" else "orders"
            caller_ctr = get_service_container(client, caller)
            if caller_ctr is not None and caller_ctr.status == "running":
                exec_admin(client, caller, "/admin/noise", {"count": random.randint(1, 2)})
            target_ctr = get_service_container(client, svc)
            if target_ctr is None:
                raise RuntimeError(f"{svc} container not found")
            target_ctr.stop(timeout=2)
            time.sleep(1.5)
            elapsed = round(time.perf_counter() - t0, 3)
            _record_ground_truth(fault_type, svc, sev, elapsed)
            return {"status": "injected", "target": svc, "inject_seconds": elapsed}

        if fault_type == "network_partition":
            svc = chosen_service or "orders"
            caller = "orders" if svc == "store" else "web"
            caller_ctr = get_service_container(client, caller)
            if caller_ctr is not None and caller_ctr.status == "running":
                exec_admin(client, caller, "/admin/noise", {"count": random.randint(1, 2)})
            ctr = get_service_container(client, svc)
            if ctr is None:
                raise RuntimeError(f"{svc} container not found")
            net = client.networks.get(NETWORK_NAME)
            net.disconnect(ctr, force=True)
            time.sleep(1.8)
            elapsed = round(time.perf_counter() - t0, 3)
            _record_ground_truth(fault_type, svc, sev, elapsed)
            return {"status": "injected", "target": svc, "inject_seconds": elapsed}

        if fault_type == "bad_deploy":
            svc = chosen_service or "orders"
            bug_rate = max(0.25, min(1.0, sev))
            run_compose(
                ["up", "-d", "--force-recreate", "--no-deps", "orders"],
                env_overrides={"ORDERS_IMAGE": IMAGE_V2, "ORDERS_BUG_RATE": str(bug_rate)},
                timeout=60,
            )
            deadline = time.perf_counter() + 20.0
            while time.perf_counter() < deadline:
                try:
                    resp = httpx.get(f"http://127.0.0.1:{SERVICE_HOST_PORTS['orders']}/health", timeout=1.0)
                    if resp.status_code == 200:
                        break
                except Exception:
                    pass
                time.sleep(0.2)
            # Emit noise on web and wait briefly so loadgen registers v2 500s
            web_ctr = get_service_container(client, "web")
            if web_ctr is not None and web_ctr.status == "running":
                exec_admin(client, "web", "/admin/noise", {"count": random.randint(1, 2)})
            time.sleep(2.0)
            v1_still_present = len(client.images.list(name=IMAGE_V1)) > 0
            elapsed = round(time.perf_counter() - t0, 3)
            _record_ground_truth(
                fault_type,
                svc,
                sev,
                elapsed,
                {"orders_image": IMAGE_V2, "v1_available": v1_still_present},
            )
            return {
                "status": "injected",
                "target": svc,
                "inject_seconds": elapsed,
                "orders_image": IMAGE_V2,
                "v1_available": v1_still_present,
            }

        raise AssertionError("Unreachable")
    finally:
        client.close()
