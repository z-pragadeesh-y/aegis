import os
import json
import copy
import sys
from filelock import FileLock

STATE_FILE = "/data/state.json"
LOCK_FILE = "/data/state.json.lock"

HEALTHY_LOG_LINES = [
    "INFO: System metrics operating within normal SLA parameters",
    "INFO: Health check status operational",
    "INFO: Telemetry metrics collection normal",
]

CONNECTION_POOL_LOG_LINES = [
    "ERROR: Connection pool exhaustion detected in DB driver",
    "WARNING: Response time spike on /api/v1/checkout",
    "ERROR: Query timeout after 30s",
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

FAULT_REMEDIATION_MAP = {
    "memory_pressure": {"restart_service", "restart_instance"},
    "cpu_pressure": {"throttle_process"},
    "latency_injection": {"trigger_circuit_breaker", "reroute_traffic"},
    "packet_loss": {"reroute_traffic"},
    "pod_failure": {"restart_instance", "replace_instance"},
    "connection_pool": {"restart_service", "rollback_deploy"},
}


def apply_action_to_state_file(
    action_type: str,
    state_file: str = STATE_FILE,
    lock_file: str = LOCK_FILE,
    incident_id: str = "default",
) -> bool:
    """
    Applies action_type to incident_id's entry in state_file under lock_file.
    Only an action matching the stored fault sets the healthy baseline,
    normal logs, and clears the fault; anything else leaves state unchanged.
    Returns True if state was fixed, False otherwise.
    """
    with FileLock(lock_file, timeout=10.0):
        all_states = {}
        if os.path.exists(state_file):
            try:
                with open(state_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        all_states = loaded
            except Exception as e:
                print(f"Error reading state file: {e}")

        if "cpu_percent" in all_states:
            all_states = {"default": all_states}

        if incident_id in all_states and isinstance(all_states[incident_id], dict):
            state = copy.deepcopy(all_states[incident_id])
        else:
            state = copy.deepcopy(BASELINE_DEGRADED_STATE)

        fault = state.get("fault")
        if fault is None and "fault" not in state and str(state.get("status", "")).lower() != "healthy":
            fault = "connection_pool"

        allowed_actions = FAULT_REMEDIATION_MAP.get(fault, set())
        if fault not in FAULT_REMEDIATION_MAP or action_type not in allowed_actions:
            return False

        all_states[incident_id] = copy.deepcopy(HEALTHY_BASELINE_STATE)
        try:
            with open(state_file, "w", encoding="utf-8") as f:
                json.dump(all_states, f, indent=2)
        except Exception as e:
            print(f"Error writing state file: {e}")
            return False
        return True


def main():
    action_type = os.getenv("ACTION_TYPE", "").strip()
    incident_id = os.getenv("INCIDENT_ID", "default").strip()

    if not os.path.exists(STATE_FILE):
        print(f"State file {STATE_FILE} not found")
        sys.exit(0)

    apply_action_to_state_file(
        action_type=action_type,
        state_file=STATE_FILE,
        lock_file=LOCK_FILE,
        incident_id=incident_id,
    )
    sys.exit(0)


if __name__ == "__main__":
    main()
