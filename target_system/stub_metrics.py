import os
import json
import copy
from typing import Dict, Any, Optional
from filelock import FileLock

RUNTIME_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runtime")
STATE_FILE_PATH = os.path.join(RUNTIME_DIR, "state.json")
LOCK_FILE_PATH = STATE_FILE_PATH + ".lock"

HEALTHY_LOG_LINES = [
    "INFO: System metrics operating within normal SLA parameters",
    "INFO: Health check status operational",
    "INFO: Telemetry metrics collection normal"
]

CONNECTION_POOL_LOG_LINES = [
    "ERROR: Connection pool exhaustion detected in DB driver",
    "WARNING: Response time spike on /api/v1/checkout",
    "ERROR: Query timeout after 30s"
]

HEALTHY_BASELINE_STATE = {
    "cpu_percent": 15.0,
    "memory_percent": 25.0,
    "error_rate": 0.01,
    "status": "healthy",
    "response_time_ms": 120.0,
    "active_connections": 150,
    "connectivity": True,
    "instance_serving": True,
    "fault": None,
    "log_lines": list(HEALTHY_LOG_LINES),
}

BASELINE_DEGRADED_STATE = {
    "cpu_percent": 92.0,
    "memory_percent": 85.0,
    "error_rate": 0.18,
    "status": "degraded",
    "response_time_ms": 1200.0,
    "active_connections": 600,
    "connectivity": True,
    "instance_serving": True,
    "fault": "connection_pool",
    "log_lines": list(CONNECTION_POOL_LOG_LINES),
}

def load_all_states() -> Dict[str, Dict[str, Any]]:
    """Loads state.json dictionary keyed by incident_id."""
    if not os.path.exists(STATE_FILE_PATH):
        return {}
    try:
        with open(STATE_FILE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                if "cpu_percent" in data:
                    return {"default": data}
                return data
    except Exception:
        pass
    return {}

def save_all_states(all_states: Dict[str, Dict[str, Any]]):
    """Saves all incident states dictionary to state.json."""
    os.makedirs(os.path.dirname(STATE_FILE_PATH), exist_ok=True)
    with open(STATE_FILE_PATH, "w", encoding="utf-8") as f:
        json.dump(all_states, f, indent=2)

def reset_state(incident_id: Optional[str] = None, healthy: bool = False) -> Dict[str, Any]:
    """
    Resets state for a specific incident_id (or resets all if None) to BASELINE_DEGRADED_STATE
    or HEALTHY_BASELINE_STATE if healthy=True.
    Protected by filelock across processes.
    """
    os.makedirs(os.path.dirname(LOCK_FILE_PATH), exist_ok=True)
    target = HEALTHY_BASELINE_STATE if healthy else BASELINE_DEGRADED_STATE
    with FileLock(LOCK_FILE_PATH, timeout=10.0):
        all_states = load_all_states()
        if incident_id:
            all_states[incident_id] = copy.deepcopy(target)
            save_all_states(all_states)
            return copy.deepcopy(all_states[incident_id])
        else:
            all_states = {}
            save_all_states(all_states)
            return copy.deepcopy(target)

def read_state(incident_id: str = "default") -> Dict[str, Any]:
    """
    Reads specific incident's state from state.json, auto-initializing fresh
    BASELINE_DEGRADED_STATE for any incident_id not yet present.
    Ensures backward compatibility by supplying default values for new fields if missing.
    Protected by filelock across processes.
    """
    os.makedirs(os.path.dirname(LOCK_FILE_PATH), exist_ok=True)
    with FileLock(LOCK_FILE_PATH, timeout=10.0):
        all_states = load_all_states()
        if incident_id not in all_states or not isinstance(all_states[incident_id], dict) or "cpu_percent" not in all_states[incident_id]:
            all_states[incident_id] = copy.deepcopy(BASELINE_DEGRADED_STATE)
            save_all_states(all_states)
        else:
            state = all_states[incident_id]
            is_healthy = str(state.get("status", "")).lower() == "healthy"
            fallback_src = HEALTHY_BASELINE_STATE if is_healthy else BASELINE_DEGRADED_STATE
            updated = False
            for k, v in fallback_src.items():
                if k not in state:
                    state[k] = copy.deepcopy(v)
                    updated = True
            if updated:
                all_states[incident_id] = state
                save_all_states(all_states)
        return copy.deepcopy(all_states[incident_id])

def write_state(incident_id: str, new_state: dict):
    """
    Overwrites specified incident's state inside state.json.
    Protected by filelock across processes.
    """
    os.makedirs(os.path.dirname(LOCK_FILE_PATH), exist_ok=True)
    with FileLock(LOCK_FILE_PATH, timeout=10.0):
        all_states = load_all_states()
        all_states[incident_id] = copy.deepcopy(new_state)
        save_all_states(all_states)

def get_current_metrics(incident_id: str) -> dict:
    """
    Returns telemetry payload from persisted incident state without leaking incident_id or fault name.
    """
    current_state = read_state(incident_id)
    log_lines = current_state.pop("log_lines", None)
    current_state.pop("fault", None)
    current_state.pop("incident_id", None)
    if log_lines is None:
        is_healthy = str(current_state.get("status", "")).lower() == "healthy"
        log_lines = list(HEALTHY_LOG_LINES if is_healthy else CONNECTION_POOL_LOG_LINES)
    current_state["recent_log_lines"] = list(log_lines)
    return current_state
