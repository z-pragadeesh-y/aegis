"""Diagnosis keyword rubric and remediation fix table locked before running evaluation."""

from typing import Dict, List, Set, Tuple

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
