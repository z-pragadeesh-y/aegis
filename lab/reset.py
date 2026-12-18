"""Reset the real Docker lab back to healthy baseline by recreating containers."""

import json
import time
from datetime import datetime, timezone
from typing import Any, Dict

import httpx

from lab.common import (
    GROUND_TRUTH_PATH,
    IMAGE_V1,
    SERVICE_HOST_PORTS,
    SERVICES,
    ensure_lab_images,
    get_docker_client,
    run_compose,
)


def _write_ground_truth_healthy(reset_seconds: float) -> None:
    payload = {
        "active_fault": None,
        "status": "healthy",
        "orders_image": IMAGE_V1,
        "reset_at": datetime.now(timezone.utc).isoformat(),
        "reset_seconds": round(reset_seconds, 3),
    }
    with open(GROUND_TRUTH_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)


def reset_lab(timeout_sec: float = 45.0) -> Dict[str, Any]:
    """Recreate all lab containers on v1 and wait until all health probes pass."""
    t0 = time.perf_counter()
    ensure_lab_images()
    run_compose(
        ["up", "-d", "--force-recreate", "--remove-orphans"],
        env_overrides={"ORDERS_IMAGE": IMAGE_V1, "ORDERS_BUG_RATE": "1.0"},
        timeout=int(max(60, timeout_sec)),
    )

    deadline = time.perf_counter() + timeout_sec
    last_errors: Dict[str, str] = {}
    while time.perf_counter() < deadline:
        all_ok = True
        last_errors = {}
        for svc in SERVICES:
            port = SERVICE_HOST_PORTS[svc]
            try:
                resp = httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.5)
                if resp.status_code != 200:
                    all_ok = False
                    last_errors[svc] = f"http_{resp.status_code}"
            except Exception as exc:
                all_ok = False
                last_errors[svc] = type(exc).__name__

        if all_ok:
            # Verify end-to-end web -> orders -> store path succeeds cleanly
            try:
                chk = httpx.get(f"http://127.0.0.1:{SERVICE_HOST_PORTS['web']}/checkout", timeout=2.0)
                if chk.status_code == 200:
                    time.sleep(1.0)
                    from lab.observe import observe_lab

                    snap = observe_lab()
                    if snap.get("status") == "healthy":
                        elapsed = round(time.perf_counter() - t0, 3)
                        _write_ground_truth_healthy(elapsed)
                        client = get_docker_client()
                        try:
                            running = len(
                                client.containers.list(
                                    filters={"label": "com.docker.compose.project=aegis-lab", "status": "running"}
                                )
                            )
                        finally:
                            client.close()
                        return {
                            "status": "healthy",
                            "reset_seconds": elapsed,
                            "running_containers": running,
                        }
                    last_errors["observe"] = f"degraded(err={snap.get('error_rate')},cpu={snap.get('cpu_percent')})"
                else:
                    last_errors["checkout"] = f"http_{chk.status_code}"
            except Exception as exc:
                last_errors["checkout"] = type(exc).__name__

        time.sleep(0.3)

    raise TimeoutError(f"Docker lab failed to become healthy within {timeout_sec}s: {last_errors}")


def stop_lab() -> None:
    """Tear down all lab containers and networks."""
    run_compose(["down", "--remove-orphans"], timeout=60)


if __name__ == "__main__":
    print(json.dumps(reset_lab(), indent=2))
