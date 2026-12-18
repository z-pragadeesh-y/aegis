"""Host-side DockerTarget remediation executor acting ONLY on labelled lab containers."""

import subprocess
import time
from typing import Any, Dict, Optional

import httpx

from lab.common import (
    COMPOSE_PROJECT,
    IMAGE_V1,
    NETWORK_NAME,
    SERVICE_HOST_PORTS,
    exec_admin,
    get_docker_client,
    get_service_container,
    run_compose,
)

ALLOWED_ACTION_TARGETS = ("web", "orders", "store")
REMEDIATION_ACTIONS = (
    "restart_service",
    "restart_instance",
    "replace_instance",
    "throttle_process",
    "reroute_traffic",
    "trigger_circuit_breaker",
    "rollback_deploy",
)
IRREVERSIBLE_ACTIONS = {"restart_service", "restart_instance", "replace_instance"}


def validate_action_params(action_type: str, params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ValueError("params must be a dictionary")
    if action_type == "trigger_circuit_breaker":
        bad = set(params.keys()) - {"enabled"}
        if bad:
            raise ValueError(f"Unsupported params for trigger_circuit_breaker: {sorted(bad)}")
        if "enabled" in params and not isinstance(params["enabled"], bool):
            raise ValueError("trigger_circuit_breaker param 'enabled' must be a bool")
        return dict(params)
    if action_type == "throttle_process":
        bad = set(params.keys()) - {"cpus"}
        if bad:
            raise ValueError(f"Unsupported params for throttle_process: {sorted(bad)}")
        if "cpus" in params:
            val = params["cpus"]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError("throttle_process param 'cpus' must be numeric")
            if not (0.05 <= float(val) <= 0.50):
                raise ValueError("throttle_process param 'cpus' must be between 0.05 and 0.50")
        return dict(params)
    if params:
        raise ValueError(f"Action '{action_type}' does not accept params: {sorted(params.keys())}")
    return {}


def validate_action_request(action_type: str, target: str, params: Optional[Dict[str, Any]] = None) -> None:
    if target not in ALLOWED_ACTION_TARGETS:
        raise ValueError(
            f"Target '{target}' rejected: must be one of {ALLOWED_ACTION_TARGETS} (loadgen/unknown forbidden)"
        )
    if action_type not in REMEDIATION_ACTIONS:
        raise ValueError(
            f"Action '{action_type}' rejected by executor: must be one of {REMEDIATION_ACTIONS}"
        )
    validate_action_params(action_type, params)


def _get_verified_lab_container(client, target: str):
    validate_action_request("restart_service", target)
    ctr = get_service_container(client, target)
    if ctr is None:
        raise RuntimeError(f"Lab container for target '{target}' not found")
    ctr.reload()
    labels = ctr.labels or {}
    if labels.get("com.docker.compose.project") != COMPOSE_PROJECT or labels.get("com.docker.compose.service") != target:
        raise RuntimeError(
            f"Safety block: container '{ctr.name}' lacks verified lab labels for '{COMPOSE_PROJECT}/{target}'"
        )
    return ctr


def _current_orders_env_overrides(ctr) -> Dict[str, str]:
    attrs = ctr.attrs or {}
    cfg = attrs.get("Config") or {}
    image = str(cfg.get("Image") or IMAGE_V1)
    env_list = cfg.get("Env") or []
    bug_rate = "1.0"
    for item in env_list:
        if isinstance(item, str) and item.startswith("ORDERS_BUG_RATE="):
            bug_rate = item.split("=", 1)[1]
            break
    return {"ORDERS_IMAGE": image, "ORDERS_BUG_RATE": bug_rate}


def _wait_health(target: str, timeout: float = 12.0) -> None:
    port = SERVICE_HOST_PORTS[target]
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        try:
            r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.0)
            if r.status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.25)


def execute_lab_action(
    action_type: str,
    target: str,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute one validated remediation action host-side on a labelled lab container."""
    validate_action_request(action_type, target, params)
    opts = validate_action_params(action_type, params)

    client = get_docker_client()
    try:
        ctr = _get_verified_lab_container(client, target)
        attrs = ctr.attrs or {}
        host_cfg = attrs.get("HostConfig") or {}

        if action_type == "restart_service":
            ctr.restart(timeout=5)
            _wait_health(target, timeout=15.0)
            return {
                "success": True,
                "action_type": action_type,
                "target": target,
                "container_id": ctr.short_id,
                "reversible": False,
                "rollback_snapshot": None,
                "rollback_note": "Irreversible: restart_service restarts the container in place and cannot be undone.",
            }

        if action_type == "restart_instance":
            env_ov = _current_orders_env_overrides(ctr) if target == "orders" else {"ORDERS_IMAGE": IMAGE_V1}
            run_compose(["up", "-d", "--force-recreate", "--no-deps", target], env_overrides=env_ov, timeout=60)
            _wait_health(target, timeout=15.0)
            new_ctr = _get_verified_lab_container(client, target)
            return {
                "success": True,
                "action_type": action_type,
                "target": target,
                "container_id": new_ctr.short_id,
                "reversible": False,
                "rollback_snapshot": None,
                "rollback_note": "Irreversible: restart_instance recreates the container and cannot be undone.",
            }

        if action_type == "replace_instance":
            env_ov = _current_orders_env_overrides(ctr) if target == "orders" else {"ORDERS_IMAGE": IMAGE_V1}
            ctr.remove(force=True)
            run_compose(["up", "-d", "--no-deps", target], env_overrides=env_ov, timeout=60)
            _wait_health(target, timeout=15.0)
            new_ctr = _get_verified_lab_container(client, target)
            return {
                "success": True,
                "action_type": action_type,
                "target": target,
                "container_id": new_ctr.short_id,
                "reversible": False,
                "rollback_snapshot": None,
                "rollback_note": "Irreversible: replace_instance provisions a new container from image and cannot be undone.",
            }

        if action_type == "throttle_process":
            prev_nano = int(host_cfg.get("NanoCpus") or 500_000_000)
            snapshot = {
                "kind": "cpu_cap",
                "target": target,
                "container_id": ctr.id,
                "nano_cpus": prev_nano,
                "cpus": round(prev_nano / 1_000_000_000.0, 3),
            }
            new_cpus = float(opts.get("cpus", 0.20))
            new_cpus = max(0.02, min(new_cpus, 0.50))
            proc = subprocess.run(
                ["docker", "update", "--cpus", f"{new_cpus}", ctr.id],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                return {
                    "success": False,
                    "action_type": action_type,
                    "target": target,
                    "error": proc.stderr.strip() or proc.stdout.strip(),
                    "reversible": True,
                    "rollback_snapshot": snapshot,
                }
            return {
                "success": True,
                "action_type": action_type,
                "target": target,
                "container_id": ctr.short_id,
                "applied_cpus": new_cpus,
                "reversible": True,
                "rollback_snapshot": snapshot,
            }

        if action_type == "reroute_traffic":
            networks = ((attrs.get("NetworkSettings") or {}).get("Networks")) or {}
            was_connected = NETWORK_NAME in networks
            snapshot = {
                "kind": "network",
                "target": target,
                "container_id": ctr.id,
                "network": NETWORK_NAME,
                "connected": was_connected,
            }
            if not was_connected:
                net = client.networks.get(NETWORK_NAME)
                net.connect(ctr, aliases=[target])
                _wait_health(target, timeout=10.0)
            return {
                "success": True,
                "action_type": action_type,
                "target": target,
                "container_id": ctr.short_id,
                "reconnected": not was_connected,
                "reversible": True,
                "rollback_snapshot": snapshot,
            }

        if action_type == "trigger_circuit_breaker":
            prev_enabled = False
            try:
                r = httpx.get(f"http://127.0.0.1:{SERVICE_HOST_PORTS[target]}/health", timeout=1.5)
                if r.status_code == 200:
                    prev_enabled = bool(r.json().get("circuit_breaker") or False)
            except Exception:
                pass
            snapshot = {
                "kind": "breaker",
                "target": target,
                "enabled": prev_enabled,
            }
            desired = bool(opts.get("enabled", True))
            exec_admin(client, target, "/admin/circuit_breaker", {"enabled": desired})
            return {
                "success": True,
                "action_type": action_type,
                "target": target,
                "container_id": ctr.short_id,
                "circuit_breaker": desired,
                "reversible": True,
                "rollback_snapshot": snapshot,
            }

        if action_type == "rollback_deploy":
            prev_ov = _current_orders_env_overrides(ctr)
            snapshot = {
                "kind": "image",
                "target": target,
                "image": prev_ov["ORDERS_IMAGE"],
                "bug_rate": prev_ov["ORDERS_BUG_RATE"],
            }
            run_compose(
                ["up", "-d", "--force-recreate", "--no-deps", target],
                env_overrides={"ORDERS_IMAGE": IMAGE_V1, "ORDERS_BUG_RATE": "1.0"},
                timeout=60,
            )
            _wait_health(target, timeout=15.0)
            new_ctr = _get_verified_lab_container(client, target)
            return {
                "success": True,
                "action_type": action_type,
                "target": target,
                "container_id": new_ctr.short_id,
                "restored_image": IMAGE_V1,
                "reversible": True,
                "rollback_snapshot": snapshot,
            }

        raise ValueError(f"Unsupported action '{action_type}'")
    finally:
        client.close()


def rollback_lab_action(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Restore pre-action snapshot for a reversible DockerTarget remediation action."""
    if not snapshot or "kind" not in snapshot:
        return {"restored": False, "reason": "No rollback snapshot available"}

    kind = snapshot["kind"]
    target = snapshot["target"]
    client = get_docker_client()
    try:
        ctr = _get_verified_lab_container(client, target)

        if kind == "cpu_cap":
            cpus = snapshot["cpus"]
            proc = subprocess.run(
                ["docker", "update", "--cpus", f"{cpus}", ctr.id],
                capture_output=True,
                text=True,
                timeout=15,
            )
            ctr.reload()
            restored_nano = int(((ctr.attrs or {}).get("HostConfig") or {}).get("NanoCpus") or 0)
            return {
                "restored": proc.returncode == 0 and restored_nano == snapshot["nano_cpus"],
                "kind": kind,
                "target": target,
                "restored_nano_cpus": restored_nano,
            }

        if kind == "network":
            net = client.networks.get(snapshot["network"])
            ctr.reload()
            currently_connected = snapshot["network"] in (((ctr.attrs or {}).get("NetworkSettings") or {}).get("Networks") or {})
            if snapshot["connected"] and not currently_connected:
                net.connect(ctr, aliases=[target])
            elif not snapshot["connected"] and currently_connected:
                net.disconnect(ctr, force=True)
            return {"restored": True, "kind": kind, "target": target, "connected": snapshot["connected"]}

        if kind == "breaker":
            exec_admin(client, target, "/admin/circuit_breaker", {"enabled": bool(snapshot["enabled"])})
            restored_val = None
            try:
                r = httpx.get(f"http://127.0.0.1:{SERVICE_HOST_PORTS[target]}/health", timeout=1.5)
                if r.status_code == 200:
                    restored_val = r.json().get("circuit_breaker")
            except Exception:
                pass
            return {
                "restored": restored_val == bool(snapshot["enabled"]),
                "kind": kind,
                "target": target,
                "circuit_breaker": restored_val,
            }

        if kind == "image":
            run_compose(
                ["up", "-d", "--force-recreate", "--no-deps", target],
                env_overrides={"ORDERS_IMAGE": snapshot["image"], "ORDERS_BUG_RATE": snapshot.get("bug_rate", "1.0")},
                timeout=60,
            )
            _wait_health(target, timeout=15.0)
            return {"restored": True, "kind": kind, "target": target, "image": snapshot["image"]}

        return {"restored": False, "reason": f"Unknown rollback snapshot kind '{kind}'"}
    finally:
        client.close()
