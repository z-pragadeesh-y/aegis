"""Real Docker lab observability snapshotter (zero ground-truth or fault-name leakage)."""

import http.client
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from lab.common import (
    FORBIDDEN_SNAPSHOT_TERMS,
    NETWORK_NAME,
    SERVICE_HOST_PORTS,
    SERVICES,
    get_docker_client,
    get_service_container,
)


def _sanitize_text(text: str) -> str:
    cleaned = text
    for term in FORBIDDEN_SNAPSHOT_TERMS:
        cleaned = re.sub(re.escape(term), "redacted_term", cleaned, flags=re.IGNORECASE)
    return cleaned


def _calc_stats(stats: Dict[str, Any], attrs: Dict[str, Any]) -> Dict[str, float]:
    cpu_stats = stats.get("cpu_stats") or {}
    pre_cpu = stats.get("precpu_stats") or {}
    cpu_usage = (cpu_stats.get("cpu_usage") or {}).get("total_usage", 0) or 0
    pre_usage = (pre_cpu.get("cpu_usage") or {}).get("total_usage", 0) or 0
    sys_cpu = cpu_stats.get("system_cpu_usage", 0) or 0
    pre_sys = pre_cpu.get("system_cpu_usage", 0) or 0

    online_cpus = (
        cpu_stats.get("online_cpus")
        or len((cpu_stats.get("cpu_usage") or {}).get("percpu_usage") or [])
        or 1
    )
    host_cfg = attrs.get("HostConfig") or {}
    nano_cpus = float(host_cfg.get("NanoCpus") or 500_000_000)
    cap_cpus = max(nano_cpus / 1_000_000_000.0, 0.01)
    provisioned_cpus = max(0.5, cap_cpus)

    cpu_pct = 0.0
    cpu_delta = cpu_usage - pre_usage
    sys_delta = sys_cpu - pre_sys
    if cpu_delta > 0 and sys_delta > 0:
        host_cpu_pct = (cpu_delta / sys_delta) * online_cpus * 100.0
        cpu_pct = round(min(max(host_cpu_pct / provisioned_cpus, 0.0), 100.0), 2)

    mem_stats = stats.get("memory_stats") or {}
    raw_usage = float(mem_stats.get("usage", 0) or 0)
    inactive_file = float(
        (mem_stats.get("stats") or {}).get("inactive_file")
        or (mem_stats.get("stats") or {}).get("cache")
        or 0
    )
    rss_usage = max(raw_usage - inactive_file, 0.0)
    mem_limit = float(mem_stats.get("limit") or host_cfg.get("Memory") or 134_217_728)
    mem_pct = round(min(max((rss_usage / max(mem_limit, 1.0)) * 100.0, 0.0), 100.0), 2)

    return {
        "cpu_percent": cpu_pct,
        "cpu_cap": round(cap_cpus, 2),
        "memory_percent": mem_pct,
        "memory_mb": round(rss_usage / (1024.0 * 1024.0), 2),
        "memory_limit_mb": round(mem_limit / (1024.0 * 1024.0), 2),
    }


def _probe_health(service: str) -> Dict[str, Any]:
    port = SERVICE_HOST_PORTS[service]
    t0 = time.perf_counter()
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
        conn.request("GET", "/health")
        resp = conn.getresponse()
        resp.read()
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "health_ok": resp.status == 200,
            "health_status_code": resp.status,
            "health_latency_ms": lat_ms,
        }
    except Exception:
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "health_ok": False,
            "health_status_code": None,
            "health_latency_ms": lat_ms,
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _parse_recent_logs(container, tail: int = 25, since_ts: Optional[int] = None) -> Dict[str, Any]:
    try:
        log_kwargs: Dict[str, Any] = {"tail": tail}
        if since_ts is not None:
            log_kwargs["since"] = int(since_ts)
        raw = container.logs(**log_kwargs).decode("utf-8", errors="replace")
    except Exception:
        return {
            "recent_log_lines": [],
            "error_rate": 0.0,
            "recent_request_count": 0,
            "recent_error_count": 0,
        }

    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    display_lines: List[str] = []
    req_count = 0
    err_count = 0

    for ln in lines:
        try:
            obj = json.loads(ln)
            level = str(obj.get("level", "INFO")).upper()
            msg = str(obj.get("msg", ln))
            event = str(obj.get("event", ""))
            status_code = obj.get("status_code")
            display_lines.append(_sanitize_text(f"{level}: {msg}"))
            if event == "request" or status_code is not None:
                req_count += 1
                if level == "ERROR" or (isinstance(status_code, int) and status_code >= 500):
                    err_count += 1
        except Exception:
            display_lines.append(_sanitize_text(ln))

    error_rate = round((err_count / req_count), 3) if req_count > 0 else 0.0
    return {
        "recent_log_lines": display_lines[-12:],
        "error_rate": error_rate,
        "recent_request_count": req_count,
        "recent_error_count": err_count,
    }


def _observe_one_service(client, service: str, since_ts: Optional[int] = None) -> Dict[str, Any]:
    container = get_service_container(client, service)
    if container is None:
        return {
            "state": "missing",
            "running": False,
            "restart_count": 0,
            "oom_killed": False,
            "network_connected": False,
            "image_version": "unknown",
            "cpu_percent": 0.0,
            "memory_percent": 0.0,
            "memory_mb": 0.0,
            "memory_limit_mb": 128.0,
            "health_ok": False,
            "health_status_code": None,
            "health_latency_ms": None,
            "error_rate": 0.0,
            "recent_request_count": 0,
            "recent_error_count": 0,
            "recent_log_lines": [],
        }

    container.reload()
    attrs = container.attrs or {}
    state_info = attrs.get("State") or {}
    status_str = str(state_info.get("Status") or container.status or "unknown")
    running = bool(state_info.get("Running", False))
    restart_count = int(attrs.get("RestartCount") or 0)
    oom_killed = bool(state_info.get("OOMKilled", False))

    networks = ((attrs.get("NetworkSettings") or {}).get("Networks")) or {}
    network_connected = NETWORK_NAME in networks

    if running:
        try:
            stats = container.stats(stream=False)
            res = _calc_stats(stats, attrs)
        except Exception:
            res = {"cpu_percent": 0.0, "memory_percent": 0.0, "memory_mb": 0.0, "memory_limit_mb": 128.0}
        probe = _probe_health(service)
        if not network_connected:
            probe["health_ok"] = False
    else:
        res = {"cpu_percent": 0.0, "memory_percent": 0.0, "memory_mb": 0.0, "memory_limit_mb": 128.0}
        probe = {"health_ok": False, "health_status_code": None, "health_latency_ms": None}

    logs_info = _parse_recent_logs(container, since_ts=since_ts)

    cfg = attrs.get("Config") or {}
    image_tag = str(cfg.get("Image") or "")
    image_version = image_tag.rsplit(":", 1)[-1] if ":" in image_tag else ""
    if not image_version:
        for env_entry in cfg.get("Env") or []:
            if isinstance(env_entry, str) and env_entry.startswith("APP_VERSION="):
                image_version = env_entry.split("=", 1)[1].strip()
                break
    image_version = image_version or "v1"

    return {
        "state": status_str,
        "running": running,
        "restart_count": restart_count,
        "oom_killed": oom_killed,
        "network_connected": network_connected,
        "image_version": image_version,
        **res,
        **probe,
        **logs_info,
    }


def observe_lab(client=None, since_ts: Optional[int] = None) -> Dict[str, Any]:
    """Capture a single JSON observability snapshot across all 4 lab services."""
    owns_client = client is None
    cli = client or get_docker_client()
    try:
        services_data: Dict[str, Dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=len(SERVICES)) as pool:
            futures = {svc: pool.submit(_observe_one_service, cli, svc, since_ts) for svc in SERVICES}
            for svc, fut in futures.items():
                services_data[svc] = fut.result()

        core = [services_data[s] for s in ("web", "orders", "store")]
        all_svcs = [services_data[s] for s in SERVICES]

        max_cpu = max(s["cpu_percent"] for s in core)
        max_mem = max(s["memory_percent"] for s in core)
        max_err = max(s["error_rate"] for s in all_svcs)
        latencies = [s["health_latency_ms"] for s in core if s["health_latency_ms"] is not None]
        max_lat = max(latencies) if latencies else 0.0

        all_core_healthy = all(
            s["running"]
            and s["network_connected"]
            and s["health_ok"]
            and not s["oom_killed"]
            and s["error_rate"] < 0.25
            for s in core
        )
        loadgen_ok = services_data["loadgen"]["running"] and services_data["loadgen"]["error_rate"] < 0.25
        resource_saturated = max_cpu >= 75.0 or max_mem >= 85.0 or max_lat >= 250.0
        overall = "healthy" if (all_core_healthy and loadgen_ok and not resource_saturated) else "degraded"

        combined_logs: List[str] = []
        for svc in ("web", "orders", "store", "loadgen"):
            for line in services_data[svc]["recent_log_lines"][-4:]:
                combined_logs.append(f"[{svc}] {line}")

        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": overall,
            "overall_status": overall,
            "cpu_percent": round(max_cpu, 2),
            "memory_percent": round(max_mem, 2),
            "error_rate": round(max_err, 3),
            "response_time_ms": round(max_lat, 2),
            "connectivity": all(s["network_connected"] for s in core),
            "instance_serving": all(s["running"] and s["health_ok"] for s in core),
            "recent_log_lines": combined_logs[-15:],
            "services": services_data,
        }
    finally:
        if owns_client:
            cli.close()


if __name__ == "__main__":
    print(json.dumps(observe_lab(), indent=2))
