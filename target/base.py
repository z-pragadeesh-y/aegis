"""Abstract target backend interface for Aegis (SimTarget vs DockerTarget)."""

from abc import ABC, abstractmethod
from typing import Any, Dict, List


class TargetBackend(ABC):
    backend_name: str = ""

    @abstractmethod
    def observe(self, incident_id: str = "default") -> Dict[str, Any]:
        """Return current telemetry/observability snapshot without ground-truth leakage."""

    @abstractmethod
    def inject_fault(self, fault_type: str, incident_id: str = "default", **kwargs: Any) -> Dict[str, Any]:
        """Inject a fault scenario into the target system."""

    @abstractmethod
    def reset(self, incident_id: str = "default") -> Dict[str, Any]:
        """Restore target system back to a healthy baseline."""

    @abstractmethod
    def available_faults(self) -> List[str]:
        """List fault types supported by this backend."""
