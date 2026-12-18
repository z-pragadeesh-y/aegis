"""SimTarget backend wrapping the existing file-backed target_system simulator unchanged."""

from typing import Any, Dict, List, Optional

from sandbox.executor import execute_action_in_sandbox
from target.base import TargetBackend
from target_system.faults import (
    inject_cpu_pressure,
    inject_latency_injection,
    inject_memory_pressure,
    inject_packet_loss,
    inject_pod_failure,
    reset_to_healthy,
)
from target_system.stub_metrics import get_current_metrics


_SIM_FAULT_HANDLERS = {
    "memory_pressure": inject_memory_pressure,
    "cpu_pressure": inject_cpu_pressure,
    "latency_injection": inject_latency_injection,
    "packet_loss": inject_packet_loss,
    "pod_failure": inject_pod_failure,
}


class SimTarget(TargetBackend):
    backend_name = "sim"

    def observe(self, incident_id: str = "default") -> Dict[str, Any]:
        return get_current_metrics(incident_id)

    def inject_fault(self, fault_type: str, incident_id: str = "default", **kwargs: Any) -> Dict[str, Any]:
        if fault_type not in _SIM_FAULT_HANDLERS:
            raise ValueError(
                f"Unknown SimTarget fault '{fault_type}'. Valid faults: {list(_SIM_FAULT_HANDLERS.keys())}"
            )
        return _SIM_FAULT_HANDLERS[fault_type](incident_id)

    def reset(self, incident_id: str = "default") -> Dict[str, Any]:
        return reset_to_healthy(incident_id)

    def available_faults(self) -> List[str]:
        return list(_SIM_FAULT_HANDLERS.keys())

    def execute_action(
        self,
        action_type: str,
        target: str,
        params: Optional[Dict[str, Any]] = None,
        incident_id: str = "default",
    ) -> Dict[str, Any]:
        _ = (target, params)
        return execute_action_in_sandbox(action_type, incident_id=incident_id)
