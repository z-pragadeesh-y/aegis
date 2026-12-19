"""Diagnosis keyword rubric and remediation fix table locked before running evaluation."""

from typing import Dict, List, Optional, Set, Tuple

FAULTS: List[str] = [
    "memory_pressure",
    "cpu_pressure",
    "latency_injection",
    "packet_loss",
    "pod_failure",
    "connection_pool",
]

# Ground-truth valid remediation actions per fault (matches sandbox/execute_action.py FAULT_REMEDIATION_MAP)
FIX_TABLE: Dict[str, Set[str]] = {
    "memory_pressure": {"restart_service", "restart_instance"},
    "cpu_pressure": {"throttle_process"},
    "latency_injection": {"trigger_circuit_breaker", "reroute_traffic"},
    "packet_loss": {"reroute_traffic"},
    "pod_failure": {"restart_instance", "replace_instance"},
    "connection_pool": {"restart_service", "rollback_deploy"},
}

# Locked diagnosis keyword rubric (case-insensitive substring match against Detective root_cause)
DIAGNOSIS_RUBRIC: Dict[str, List[str]] = {
    "memory_pressure": [
        "memory",
        "oom",
        "outofmemory",
        "heap",
        "ram",
        "leak",
    ],
    "cpu_pressure": [
        "cpu",
        "processor",
        "compute",
        "worker thread",
        "thread contention",
    ],
    "latency_injection": [
        "latency",
        "response time",
        "response_time",
        "delay",
        "slow",
        "downstream",
    ],
    "packet_loss": [
        "packet",
        "network",
        "connectivity",
        "retransmission",
        "tcp",
        "eth0",
        "unreachable",
        "link failure",
        "link down",
    ],
    "pod_failure": [
        "pod",
        "instance",
        "serving",
        "instance_serving",
        "unresponsive",
        "unavailable",
        "offline",
        "health ping",
        "service mesh",
    ],
    "connection_pool": [
        "connection pool",
        "pool exhaustion",
        "db driver",
        "database",
        "query timeout",
        "connection",
        "active_connections",
    ],
}


def check_diagnosis(fault: str, root_cause: str) -> Tuple[bool, List[str]]:
    """Return (matched, matched_keywords) for Detective's root_cause string against the locked rubric."""
    text = (root_cause or "").lower()
    keywords = DIAGNOSIS_RUBRIC[fault]
    hits = [kw for kw in keywords if kw in text]
    return (len(hits) > 0, hits)


def check_action(fault: str, action_type: str) -> bool:
    """Return True if action_type belongs to the ground-truth fix set for fault."""
    return (action_type or "") in FIX_TABLE[fault]


# Real Docker lab rubric (locked before Batch 11 evaluation)
DOCKER_LAB_FAULTS: List[str] = [
    "memory_leak",
    "cpu_burn",
    "slow_dependency",
    "dependency_crash",
    "network_partition",
    "bad_deploy",
]

DOCKER_EXPECTED_ROOT_SERVICE: Dict[str, str] = {
    "memory_leak": "orders",
    "cpu_burn": "orders",
    "slow_dependency": "store",
    "dependency_crash": "store",
    "network_partition": "orders",
    "bad_deploy": "orders",
}

DOCKER_FIX_TABLE: Dict[str, Set[str]] = {
    "memory_leak": {"restart_service", "restart_instance", "replace_instance"},
    "cpu_burn": {"throttle_process", "restart_service", "restart_instance"},
    "slow_dependency": {"restart_service", "restart_instance"},
    "dependency_crash": {"restart_service", "restart_instance", "replace_instance"},
    "network_partition": {"reroute_traffic", "restart_instance"},
    "bad_deploy": {"rollback_deploy"},
}

HELD_OUT_VARIANTS: List[Tuple[str, str]] = [
    ("memory_leak", "store"),
    ("cpu_burn", "store"),
    ("dependency_crash", "orders"),
    ("network_partition", "store"),
]


def check_docker_root_service(expected_service: str, predicted_service: Optional[str]) -> bool:
    return (predicted_service or "") == expected_service


def check_docker_action(fault: str, expected_service: str, action_type: Optional[str], target: Optional[str]) -> bool:
    return ((action_type or "") in DOCKER_FIX_TABLE[fault]) and ((target or "") == expected_service)

