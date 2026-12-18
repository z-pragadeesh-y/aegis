"""DockerTarget backend wrapping the real multi-container lab."""

from typing import Any, Dict, List, Optional

from lab.actions import execute_lab_action
from lab.common import LAB_FAULTS
from lab.faults import inject_fault as lab_inject_fault
from lab.observe import observe_lab
from lab.reset import reset_lab
from lab.verify import verify_recovery_and_maybe_rollback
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
        service = kwargs.get("service") or kwargs.get("target")
        return lab_inject_fault(fault_type=fault_type, severity=severity, service=service)

    def reset(self, incident_id: str = "default") -> Dict[str, Any]:
        _ = incident_id
        return reset_lab()

    def available_faults(self) -> List[str]:
        return list(LAB_FAULTS)

    def execute_action(
        self,
        action_type: str,
        target: str,
        params: Optional[Dict[str, Any]] = None,
        incident_id: str = "default",
    ) -> Dict[str, Any]:
        _ = incident_id
        return execute_lab_action(action_type=action_type, target=target, params=params)

    def verify_and_maybe_rollback(
        self,
        exec_res: Dict[str, Any],
        before_metrics: Dict[str, Any],
        stability_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        return verify_recovery_and_maybe_rollback(
            exec_res=exec_res,
            before_metrics=before_metrics,
            stability_seconds=stability_seconds,
        )
