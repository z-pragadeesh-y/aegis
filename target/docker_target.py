"""DockerTarget backend wrapping the real multi-container lab."""

from typing import Any, Dict, List

from lab.common import LAB_FAULTS
from lab.faults import inject_fault as lab_inject_fault
from lab.observe import observe_lab
from lab.reset import reset_lab
from target.base import TargetBackend


class DockerTarget(TargetBackend):
    backend_name = "docker"

    def observe(self, incident_id: str = "default") -> Dict[str, Any]:
        # Intentionally ignore incident_id so observability snapshots never leak incident IDs.
        _ = incident_id
        return observe_lab()

    def inject_fault(self, fault_type: str, incident_id: str = "default", **kwargs: Any) -> Dict[str, Any]:
        _ = incident_id
        severity = float(kwargs.get("severity", 1.0))
        target = kwargs.get("target")
        return lab_inject_fault(fault_type=fault_type, severity=severity, target=target)

    def reset(self, incident_id: str = "default") -> Dict[str, Any]:
        _ = incident_id
        return reset_lab()

    def available_faults(self) -> List[str]:
        return list(LAB_FAULTS)
