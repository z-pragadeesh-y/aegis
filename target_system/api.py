import os
import sys
import hmac
from fastapi import FastAPI, HTTPException, Query, Header, Depends
from fastapi.middleware.cors import CORSMiddleware
from typing import Dict, Any, Optional
from dotenv import load_dotenv

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
load_dotenv(os.path.join(ROOT_DIR, ".env"))

from target_system.stub_metrics import get_current_metrics, read_state
from target_system.faults import (
    inject_memory_pressure,
    inject_cpu_pressure,
    inject_latency_injection,
    inject_packet_loss,
    inject_pod_failure,
    reset_to_healthy
)

app = FastAPI(title="Aegis Simulated Target System Fault Injection API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def require_service_key(
    x_aegis_key: Optional[str] = Header(default=None, alias="X-Aegis-Key"),
) -> str:
    expected = os.getenv("AEGIS_SERVICE_KEY")
    if not expected or x_aegis_key is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not hmac.compare_digest(x_aegis_key.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return x_aegis_key

FAULT_HANDLERS = {
    "memory_pressure": inject_memory_pressure,
    "cpu_pressure": inject_cpu_pressure,
    "latency_injection": inject_latency_injection,
    "packet_loss": inject_packet_loss,
    "pod_failure": inject_pod_failure
}

@app.post("/faults/{fault_type}")
def trigger_fault(
    fault_type: str,
    incident_id: str = Query("default"),
    _: str = Depends(require_service_key),
) -> Dict[str, Any]:
    if fault_type not in FAULT_HANDLERS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown fault_type '{fault_type}'. Valid types: {list(FAULT_HANDLERS.keys())}"
        )
    handler = FAULT_HANDLERS[fault_type]
    new_state = handler(incident_id)
    return {
        "status": "success",
        "fault_type": fault_type,
        "incident_id": incident_id,
        "metrics": new_state
    }

@app.post("/reset")
def reset_incident(
    incident_id: str = Query("default"),
    _: str = Depends(require_service_key),
) -> Dict[str, Any]:
    new_state = reset_to_healthy(incident_id)
    return {
        "status": "success",
        "incident_id": incident_id,
        "metrics": new_state
    }

@app.get("/metrics/{incident_id}")
def get_metrics(incident_id: str, _: str = Depends(require_service_key)) -> Dict[str, Any]:
    metrics = get_current_metrics(incident_id)
    return metrics

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8003)
