import copy
import os
import json
import time
import hmac
import threading
import httpx
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, Any, List, Optional
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Header, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, model_validator
from dotenv import load_dotenv

import orchestrator.store as orch_store
from target_system.stub_metrics import get_current_metrics
from target import get_target
from agents.llm import get_last_model_used
from agents.detective import analyze_incident, DetectiveDiagnosis, get_service_topology
from agents.remediator import propose_remediation, submit_to_policy_gateway, RemediatorAction
from agents.sanitize import sanitize_log_lines, sanitize_untrusted_text
from sandbox.executor import execute_action_in_sandbox
from agents.verifier import verify_remediation, is_verifier_llm_enabled, VerifierResult
from agents.communicator import generate_postmortem
from memory_engine.memory import recall as memory_recall, remember as memory_remember, record_memory_outcome

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

GATEWAY_URL = os.getenv("POLICY_GATEWAY_URL", "http://127.0.0.1:8001")
TARGET_SYSTEM_URL = os.getenv("TARGET_SYSTEM_URL", "http://127.0.0.1:8003")

ALLOWED_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"]

orch_store.init_orchestrator_db()


REVERSIBLE_ACTION_TYPES = {
    "throttle_process",
    "reroute_traffic",
    "trigger_circuit_breaker",
    "rollback_deploy",
}


class IncidentStatus(str, Enum):
    detecting = "detecting"
    proposing_action = "proposing_action"
    awaiting_approval = "awaiting_approval"
    executing_action = "executing_action"
    remediating = "remediating"
    verifying = "verifying"
    communicating = "communicating"
    done = "done"
    failed = "failed"
    expired = "expired"
    rejected = "rejected"
    interrupted = "interrupted"

class IncidentCreateRequest(BaseModel):
    incident_id: str
    description: str
    desired_action_type: Optional[str] = None

class IncidentState(BaseModel):
    incident_id: str
    description: str
    status: IncidentStatus
    metrics: Optional[Dict[str, Any]] = None
    diagnosis: Optional[Dict[str, Any]] = None
    proposed_action: Optional[Dict[str, Any]] = None
    policy_verdict: Optional[Dict[str, Any]] = None
    verification: Optional[Dict[str, Any]] = None
    needs_human_review: bool = False
    recalled_memory_point_id: Optional[str] = None
    postmortem: Optional[str] = None
    interrupted_from: Optional[str] = None
    approval_expires_at: Optional[str] = None
    reversible: Optional[bool] = None
    event_log: List[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @model_validator(mode="after")
    def _populate_reversible_flag(self):
        if isinstance(self.proposed_action, dict):
            act = self.proposed_action.get("action_type")
            self.reversible = (act in REVERSIBLE_ACTION_TYPES) if act else None
        else:
            self.reversible = None
        return self

incidents_db: Dict[str, IncidentState] = {}
incident_locks_guard = threading.Lock()
incident_locks: Dict[str, threading.Lock] = {}


def _get_incident_lock(incident_id: str) -> threading.Lock:
    with incident_locks_guard:
        lock = incident_locks.get(incident_id)
        if lock is None:
            lock = threading.Lock()
            incident_locks[incident_id] = lock
        return lock

def require_aegis_key(
    x_aegis_key: Optional[str] = Header(default=None, alias="X-Aegis-Key"),
) -> str:
    expected = os.getenv("AEGIS_APPROVAL_KEY")
    if not expected or x_aegis_key is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not hmac.compare_digest(x_aegis_key.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return x_aegis_key
llm_call_counters = {
    "detective_calls": 0,
    "remediator_calls": 0,
    "verifier_calls": 0,
    "communicator_calls": 0
}

class ConnectionManager:
    def __init__(self):
        self.incident_listeners: Dict[str, List[WebSocket]] = {}
        self.broadcast_listeners: List[WebSocket] = []

    async def connect_incident(self, incident_id: str, websocket: WebSocket):
        await websocket.accept()
        if incident_id not in self.incident_listeners:
            self.incident_listeners[incident_id] = []
        self.incident_listeners[incident_id].append(websocket)

    def disconnect_incident(self, incident_id: str, websocket: WebSocket):
        if incident_id in self.incident_listeners:
            if websocket in self.incident_listeners[incident_id]:
                self.incident_listeners[incident_id].remove(websocket)

    async def connect_broadcast(self, websocket: WebSocket):
        await websocket.accept()
        self.broadcast_listeners.append(websocket)

    def disconnect_broadcast(self, websocket: WebSocket):
        if websocket in self.broadcast_listeners:
            self.broadcast_listeners.remove(websocket)

    async def broadcast_incident(self, incident_id: str, payload: dict):
        if incident_id in self.incident_listeners:
            dead_sockets = []
            for ws in list(self.incident_listeners[incident_id]):
                try:
                    await ws.send_json(payload)
                except Exception:
                    dead_sockets.append(ws)
            for ds in dead_sockets:
                self.disconnect_incident(incident_id, ds)

    async def broadcast_global(self, payload: dict):
        dead_sockets = []
        for ws in list(self.broadcast_listeners):
            try:
                await ws.send_json(payload)
            except Exception:
                dead_sockets.append(ws)
        for ds in dead_sockets:
            self.disconnect_broadcast(ds)

manager = ConnectionManager()

main_event_loop = None

def notify_websocket_listeners(state: IncidentState, entry: str):
    global main_event_loop
    try:
        state_dump = state.model_dump()
        payload = {
            "event_type": "log_entry",
            "incident_id": state.incident_id,
            "status": state.status.value if isinstance(state.status, IncidentStatus) else str(state.status),
            "new_log": entry,
            "state": state_dump
        }
        global_payload = {
            "event_type": "incident_updated",
            "incident_id": state.incident_id,
            "status": state.status.value if isinstance(state.status, IncidentStatus) else str(state.status),
            "description": state.description,
            "updated_at": state.updated_at
        }

        try:
            loop = asyncio.get_running_loop()
            main_event_loop = loop
            if loop.is_running():
                loop.create_task(manager.broadcast_incident(state.incident_id, payload))
                loop.create_task(manager.broadcast_global(global_payload))
        except RuntimeError:
            if main_event_loop and not main_event_loop.is_closed() and main_event_loop.is_running():
                asyncio.run_coroutine_threadsafe(manager.broadcast_incident(state.incident_id, payload), main_event_loop)
                asyncio.run_coroutine_threadsafe(manager.broadcast_global(global_payload), main_event_loop)
    except Exception:
        pass

def _persist_state(state: IncidentState) -> None:
    incidents_db[state.incident_id] = state
    orch_store.save_incident_state(state.model_dump())


def log_event(state: IncidentState, message: str):
    timestamp = datetime.now(timezone.utc).isoformat()
    entry = f"[{timestamp}] {message}"
    state.event_log.append(entry)
    state.updated_at = timestamp
    incidents_db[state.incident_id] = state
    orch_store.save_state_with_event(state.model_dump(), timestamp, entry)
    notify_websocket_listeners(state, entry)

def execute_remediation_and_verify(state: IncidentState, start_time: Optional[float] = None):
    """
    Handles remediation execution, pre/post metrics verification, postmortem generation,
    terminal state resolution, and storing successful resolutions in Memory Engine.
    """
    if start_time is None:
        start_time = time.time()

    action_dict = state.proposed_action or {}
    try:
        validated_action = RemediatorAction(**action_dict)
    except Exception as e:
        log_event(state, f"Action schema rejected before executor: {e}")
        state.status = IncidentStatus.failed
        return

    action_type = validated_action.action_type
    target_service = validated_action.target
    action_params = validated_action.params
    backend = get_target()
    is_docker_target = backend.backend_name == "docker"

    # 1. Set status to executing_action
    state.status = IncidentStatus.executing_action
    log_event(state, f"Starting execution for action '{action_type}' on target '{target_service}' (backend={backend.backend_name})")

    # 1b. Claim DB idempotency lock to make duplicate execution impossible across restarts & concurrent confirms
    idem_key = orch_store.acquire_execution_record(
        incident_id=state.incident_id,
        action_type=action_type,
        target=target_service,
        params=action_params,
    )
    if idem_key is None:
        log_event(state, f"Duplicate execution blocked by SQLite idempotency record for '{state.incident_id}'")
        state.status = IncidentStatus.failed
        _persist_state(state)
        return

    # 2. Pre-execution metrics snapshot
    try:
        before_metrics = backend.observe(state.incident_id) if is_docker_target else get_current_metrics(state.incident_id)
        log_event(state, f"Pre-execution metrics snapshot: status='{before_metrics.get('status')}', cpu={before_metrics.get('cpu_percent')}%, err={before_metrics.get('error_rate')}")
    except Exception as e:
        orch_store.update_execution_record(idem_key, "failed", {"error": str(e)})
        log_event(state, f"Failed to snapshot pre-execution metrics: {e}")
        state.status = IncidentStatus.failed
        _persist_state(state)
        return

    # 3. Execute action via DockerTarget (host-side) or SimTarget sandbox
    if is_docker_target:
        try:
            exec_res = backend.execute_action(
                action_type=action_type,
                target=target_service,
                params=action_params,
                incident_id=state.incident_id,
            )
        except Exception as e:
            orch_store.update_execution_record(idem_key, "failed", {"error": str(e)})
            log_event(state, f"DockerTarget execution failed: {e}")
            state.status = IncidentStatus.failed
            _persist_state(state)
            return
        if not exec_res.get("success"):
            err_msg = exec_res.get("error", "Unknown DockerTarget error")
            orch_store.update_execution_record(idem_key, "failed", exec_res)
            log_event(state, f"DockerTarget execution failed: {err_msg}")
            state.status = IncidentStatus.failed
            _persist_state(state)
            return
        orch_store.update_execution_record(idem_key, "executed", exec_res)
        log_event(
            state,
            f"DockerTarget execution completed on '{target_service}' (container={exec_res.get('container_id')}, reversible={exec_res.get('reversible')})"
        )
    else:
        exec_res = execute_action_in_sandbox(action_type, incident_id=state.incident_id)
        sandbox_mode = exec_res.get("mode", (os.getenv("AEGIS_SANDBOX_MODE") or "docker").strip().lower())
        if not exec_res.get("success"):
            err_msg = exec_res.get("error", "Unknown sandbox error")
            orch_store.update_execution_record(idem_key, "failed", exec_res)
            log_event(state, f"Sandboxed execution failed (mode={sandbox_mode}): {err_msg}")
            state.status = IncidentStatus.failed
            _persist_state(state)
            return
        orch_store.update_execution_record(idem_key, "executed", exec_res)
        log_event(state, f"Sandboxed execution completed successfully (mode={sandbox_mode}, exit_code=0)")

    # 4. Set status to verifying & run verification
    state.status = IncidentStatus.verifying
    if is_docker_target:
        log_event(state, "Running independent stability verification (no LLM calls)")
        try:
            ver_res = backend.verify_and_maybe_rollback(exec_res=exec_res, before_metrics=before_metrics)
            state.verification = {k: v for k, v in ver_res.items() if k != "after_metrics"}
            after_metrics = ver_res.get("after_metrics") or before_metrics
            outcome = ver_res.get("outcome", "not_recovered")
            verifier_res = VerifierResult(
                resolved=(outcome == "recovered"),
                summary=(
                    f"Independent stability outcome={outcome}, samples={ver_res.get('samples_checked')}, "
                    f"time_to_recover={ver_res.get('time_to_recover_seconds')}s, "
                    f"rolled_back={ver_res.get('rolled_back')}, "
                    f"note={ver_res.get('rollback_note') or 'none'}"
                ),
                confidence=1.0 if outcome == "recovered" else 0.0,
            )
            log_event(
                state,
                f"Independent verifier result: outcome={outcome}, rolled_back={ver_res.get('rolled_back')}, summary='{verifier_res.summary}'"
            )
        except Exception as e:
            state.status = IncidentStatus.failed
            log_event(state, f"Independent verification failed: {e}")
            return
    else:
        verifier_llm_on = is_verifier_llm_enabled()
        if verifier_llm_on:
            log_event(state, "Snapshotting post-execution metrics and invoking Verifier Agent (AEGIS_VERIFIER_LLM=1)")
        else:
            log_event(state, "Snapshotting post-execution metrics and running deterministic Verifier check (0 LLM calls)")
        try:
            after_metrics = get_current_metrics(state.incident_id)
            log_event(state, f"Post-execution metrics snapshot: status='{after_metrics.get('status')}', cpu={after_metrics.get('cpu_percent')}%, err={after_metrics.get('error_rate')}")

            if verifier_llm_on:
                llm_call_counters["verifier_calls"] += 1
            verifier_res = verify_remediation(
                action_type=action_type,
                before_metrics=before_metrics,
                after_metrics=after_metrics
            )
            verifier_model = get_last_model_used() or ("llm" if verifier_llm_on else "deterministic")
            log_event(
                state,
                f"Verifier result (model={verifier_model}): resolved={verifier_res.resolved}, confidence={verifier_res.confidence}, summary='{verifier_res.summary}'"
            )
        except Exception as e:
            state.status = IncidentStatus.failed
            log_event(state, f"Verifier Agent failed: {e}")
            return

    # 5. Set status to communicating & invoke Communicator
    state.status = IncidentStatus.communicating
    log_event(state, "Invoking Communicator Agent to generate postmortem")
    try:
        llm_call_counters["communicator_calls"] += 1
        sanitized_events = sanitize_log_lines(
            state.event_log,
            max_lines=25,
            max_line_len=240,
            strip_incident_id=state.incident_id,
        )
        postmortem_text = generate_postmortem(sanitized_events).replace("[INCIDENT_ID]", state.incident_id)
        comm_model = get_last_model_used() or "unknown"
        state.postmortem = postmortem_text
        log_event(state, f"Communicator postmortem generated (model={comm_model}): {postmortem_text[:60]}...")
    except Exception as e:
        state.status = IncidentStatus.failed
        log_event(state, f"Communicator Agent failed: {e}")
        return

    # 6. Set terminal state & store/demote memory strictly based on verified recovery & confidence
    if verifier_res.resolved:
        elapsed_sec = max(0.1, round(time.time() - start_time, 2))
        root_cause = (state.diagnosis or {}).get("root_cause", "")
        if not root_cause:
            root_cause = state.description

        pre_cpu = before_metrics.get("cpu_percent", 0.0)
        pre_err = before_metrics.get("error_rate", 0.0)
        fault_sig = f"Description: {state.description} | Metrics: status={before_metrics.get('status')}, cpu={pre_cpu}%, error_rate={pre_err}"
        diag_conf = str((state.diagnosis or {}).get("confidence", "")).lower()

        if state.recalled_memory_point_id:
            try:
                record_memory_outcome(state.recalled_memory_point_id, success=True)
                log_event(state, f"[MEMORY ENGINE] Incremented success_count for recalled memory '{state.recalled_memory_point_id}'")
            except Exception as me_err:
                log_event(state, f"[MEMORY ENGINE] Warning: Failed to update recalled memory success: {me_err}")
        elif state.needs_human_review or diag_conf == "low":
            log_event(state, f"[MEMORY ENGINE] Skipping memory write for '{state.incident_id}' (confidence=low / needs_human_review=True)")
        else:
            try:
                t_rem_start = time.time()
                log_event(state, f"[MEMORY ENGINE] Starting memory_remember write for incident '{state.incident_id}'...")
                memory_remember(
                    incident_id=state.incident_id,
                    fault_signature=fault_sig,
                    action_taken=action_dict,
                    outcome="resolved",
                    resolution_time_seconds=elapsed_sec,
                    metrics=before_metrics,
                )
                t_rem_elapsed = (time.time() - t_rem_start) * 1000.0
                log_event(state, f"[MEMORY ENGINE] Successfully stored resolution memory for incident '{state.incident_id}' in {t_rem_elapsed:.1f}ms (resolution_time: {elapsed_sec}s)")
            except Exception as me_err:
                log_event(state, f"[MEMORY ENGINE] Warning: Failed to store memory: {me_err}")

        # Set status = done ONLY after memory_remember has completed writing
        state.status = IncidentStatus.done
        log_event(state, "Incident successfully resolved and verified.")

    else:
        if state.recalled_memory_point_id:
            try:
                record_memory_outcome(state.recalled_memory_point_id, success=False)
                log_event(state, f"[MEMORY ENGINE] Demoted failed fast-path memory '{state.recalled_memory_point_id}' (failure_count incremented)")
            except Exception as me_err:
                log_event(state, f"[MEMORY ENGINE] Warning: Failed to demote recalled memory: {me_err}")
        state.status = IncidentStatus.failed
        log_event(state, f"Incident verification failed: {verifier_res.summary}")

def process_incident_flow(state: IncidentState, desired_action_type: Optional[str] = None):
    """
    Executes the incident response loop with Memory Engine Fast-Path:
    pull metrics -> recall() memory check -> (Fast path OR Detective+Remediator) -> Policy Gateway -> Sandboxed Execution -> Verifier -> Communicator.
    """
    start_time = time.time()

    # 1. Pull telemetry metrics from target backend
    try:
        backend = get_target()
        if backend.backend_name == "docker":
            log_event(state, "Observing telemetry snapshot via DockerTarget (observe_lab)")
            metrics = backend.observe(state.incident_id)
        else:
            log_event(state, "Pulling telemetry metrics from target_system/stub_metrics.py")
            metrics = get_current_metrics(state.incident_id)
        state.metrics = metrics
    except Exception as e:
        state.status = IncidentStatus.failed
        log_event(state, f"Failed to pull target metrics: {e}")
        return

    # 2. Check Memory Engine Fast Path
    pre_cpu = metrics.get("cpu_percent", 0.0)
    pre_err = metrics.get("error_rate", 0.0)
    fault_sig = f"Description: {state.description} | Metrics: status={metrics.get('status')}, cpu={pre_cpu}%, error_rate={pre_err}"

    recalled_memory = None
    try:
        recalled_memory = memory_recall(fault_sig, similarity_threshold=0.80, metrics=metrics)
    except Exception as me_err:
        log_event(state, f"[MEMORY ENGINE] Recall query error: {me_err}")

    if recalled_memory and recalled_memory.get("action_taken"):
        recalled_action = recalled_memory["action_taken"]
        confidence = recalled_memory.get("confidence", 0.0)
        past_inc_id = recalled_memory.get("incident_id", "unknown")
        state.recalled_memory_point_id = recalled_memory.get("point_id")

        log_event(
            state,
            f"[FAST PATH TRIGGERED] Recalled past resolution from incident '{past_inc_id}' "
            f"(confidence: {confidence:.2f}). SKIPPING Detective and Remediator LLM calls!"
        )
        state.proposed_action = recalled_action

    else:
        log_event(state, "[FULL REASONING PATH] No confident memory match found. Proceeding to Detective and Remediator LLM calls.")

        # 3. Call Detective Agent
        state.status = IncidentStatus.detecting
        log_event(state, "Invoking Detective Agent")
        try:
            llm_call_counters["detective_calls"] += 1
            diagnosis: DetectiveDiagnosis = analyze_incident(state.metrics)
            det_model = get_last_model_used() or "unknown"
            state.diagnosis = diagnosis.model_dump()
            if diagnosis.confidence == "low":
                state.needs_human_review = True
                log_event(
                    state,
                    f"Flagged incident '{state.incident_id}' as needs_human_review=True "
                    f"(confidence=low, verified_evidence={diagnosis.verified_evidence_count}, dropped_evidence={diagnosis.dropped_evidence_count})"
                )
            log_event(
                state,
                f"Detective diagnosis (model={det_model}): service={diagnosis.root_cause_service}, "
                f"root_cause='{diagnosis.root_cause}', confidence={diagnosis.confidence}"
            )
        except Exception as e:
            state.status = IncidentStatus.failed
            log_event(state, f"Detective Agent failed: {e}")
            return

        # 4. Call Remediator Agent
        state.status = IncidentStatus.proposing_action
        log_event(state, "Invoking Remediator Agent")
        try:
            llm_call_counters["remediator_calls"] += 1
            action: RemediatorAction = propose_remediation(
                diagnosis_dict=state.diagnosis,
                desired_action_type=desired_action_type,
                snapshot=state.metrics,
            )
            rem_model = get_last_model_used() or "unknown"
            state.proposed_action = action.model_dump()
            log_event(state, f"Remediator proposed action (model={rem_model}): type='{action.action_type}', target='{action.target}'")
        except Exception as e:
            state.status = IncidentStatus.failed
            log_event(state, f"Remediator Agent failed: {e}")
            return

    # 5. CRITICAL SAFETY INVARIANT — Submit proposed action to Policy Gateway (Fast-Path and Full-Path both evaluate!)
    log_event(state, f"Submitting proposed action '{state.proposed_action.get('action_type')}' to Policy Gateway")
    try:
        p_action = RemediatorAction(**state.proposed_action) if isinstance(state.proposed_action, dict) else state.proposed_action
        verdict_res = submit_to_policy_gateway(
            p_action,
            gateway_url=GATEWAY_URL,
            service_key=os.getenv("AEGIS_SERVICE_KEY", ""),
        )
        state.policy_verdict = {k: v for k, v in verdict_res.items() if k != "token"}
        verdict = verdict_res.get("verdict")
        deciding_rule = verdict_res.get("deciding_rule")

        if verdict == "auto-approve":
            log_event(state, f"Action auto-approved by Policy Gateway rule '{deciding_rule}'")
            execute_remediation_and_verify(state, start_time=start_time)
        elif verdict == "needs-approval":
            token = verdict_res.get("token")
            expires_at = verdict_res.get("expires_at")
            if token:
                orch_store.save_pending_approval(state.incident_id, token, expires_at, deciding_rule)
            state.approval_expires_at = expires_at
            state.status = IncidentStatus.awaiting_approval
            log_event(state, f"Action requires human approval (rule '{deciding_rule}'), expires: {expires_at}")
        else:
            state.status = IncidentStatus.failed
            log_event(state, f"Action denied by Policy Gateway rule '{deciding_rule}'")
    except Exception as e:
        state.status = IncidentStatus.failed
        log_event(state, f"Policy Gateway unreachable or error: {e}")


def recover_state_on_startup() -> None:
    """Reconcile SQLite-persisted incidents and approvals across orchestrator restarts."""
    orch_store.init_orchestrator_db()
    orch_store.sync_expired_approvals()

    for inc_dict in orch_store.find_mid_execution_incidents():
        st = IncidentState(**inc_dict)
        old_status = st.status.value if isinstance(st.status, IncidentStatus) else str(st.status)
        st.status = IncidentStatus.interrupted
        st.interrupted_from = old_status
        try:
            backend = get_target()
            reobs = backend.observe(st.incident_id) if backend.backend_name == "docker" else get_current_metrics(st.incident_id)
            st.metrics = reobs
            reobs_note = f"re-observed status='{reobs.get('status')}'"
        except Exception as obs_err:
            reobs_note = f"re-observation unavailable ({obs_err})"
        log_event(
            st,
            f"Orchestrator restarted while incident was in '{old_status}'; marked interrupted and {reobs_note} (never auto-re-executed).",
        )

    incidents_db.clear()
    for row_dict in orch_store.load_all_incidents():
        st_loaded = IncidentState(**row_dict)
        incidents_db[st_loaded.incident_id] = st_loaded


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global main_event_loop
    main_event_loop = asyncio.get_running_loop()
    recover_state_on_startup()
    yield


app = FastAPI(title="Aegis Orchestrator", lifespan=_lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.post("/incidents", response_model=IncidentState)
async def create_incident(req: IncidentCreateRequest, _: str = Depends(require_aegis_key)):
    if orch_store.load_incident_state(req.incident_id) is not None or req.incident_id in incidents_db:
        raise HTTPException(status_code=400, detail="Incident ID already exists")

    state = IncidentState(
        incident_id=req.incident_id,
        description=req.description,
        status=IncidentStatus.detecting,
    )
    _persist_state(state)
    log_event(state, f"Incident '{req.incident_id}' created: {req.description}")

    thread = threading.Thread(target=process_incident_flow, args=(state, req.desired_action_type))
    thread.start()
    return state


@app.get("/incidents/{incident_id}", response_model=IncidentState)
def get_incident(incident_id: str, _: str = Depends(require_aegis_key)):
    orch_store.sync_expired_approvals(incident_id)
    row = orch_store.load_incident_state(incident_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    st = IncidentState(**row)
    incidents_db[incident_id] = st
    return st


@app.get("/incidents", response_model=List[IncidentState])
def list_incidents(_: str = Depends(require_aegis_key)):
    orch_store.sync_expired_approvals()
    rows = orch_store.load_all_incidents()
    out: List[IncidentState] = []
    for row in rows:
        st = IncidentState(**row)
        incidents_db[st.incident_id] = st
        out.append(st)
    return out


@app.post("/incidents/{incident_id}/confirm", response_model=IncidentState)
def confirm_incident_approval(incident_id: str, aegis_key: str = Depends(require_aegis_key)):
    with _get_incident_lock(incident_id):
        outcome, token, msg = orch_store.claim_pending_approval_and_transition(incident_id)
        if outcome == "not_found":
            raise HTTPException(status_code=404, detail=msg or "Incident not found")

        row = orch_store.load_incident_state(incident_id)
        assert row is not None
        state = IncidentState(**row)
        incidents_db[incident_id] = state

        if outcome == "expired":
            log_event(state, "Approval token expired before confirmation; incident marked expired.")
            raise HTTPException(status_code=409, detail=msg or "Approval token has expired")
        if outcome != "claimed" or not token:
            raise HTTPException(status_code=409, detail=msg or f"Incident is in '{state.status}' state")

        log_event(state, "Sending approval confirmation to Policy Gateway")
        try:
            resp = httpx.post(
                f"{GATEWAY_URL}/confirm/{token}",
                headers={"X-Aegis-Key": aegis_key},
                timeout=10.0,
            )
            resp.raise_for_status()
            c_data = resp.json()
            result = c_data.get("result")

            if result == "approved":
                log_event(state, "Policy Gateway confirmed approval")
                thread = threading.Thread(target=execute_remediation_and_verify, args=(state,))
                thread.start()
            elif result == "expired":
                state.status = IncidentStatus.expired
                orch_store.purge_approval_token(incident_id, "expired")
                log_event(state, "Approval token has expired")
            else:
                state.status = IncidentStatus.failed
                orch_store.purge_approval_token(incident_id, "failed")
                log_event(state, f"Approval confirmation returned '{result}'")
        except Exception as e:
            state.status = IncidentStatus.failed
            orch_store.purge_approval_token(incident_id, "failed")
            log_event(state, f"Policy Gateway unreachable or error: {e}")
        return state


@app.post("/incidents/{incident_id}/reject", response_model=IncidentState)
def reject_incident_approval(incident_id: str, aegis_key: str = Depends(require_aegis_key)):
    with _get_incident_lock(incident_id):
        outcome, token, msg = orch_store.reject_pending_approval_and_transition(incident_id)
        if outcome == "not_found":
            raise HTTPException(status_code=404, detail=msg or "Incident not found")

        row = orch_store.load_incident_state(incident_id)
        assert row is not None
        state = IncidentState(**row)
        incidents_db[incident_id] = state

        if outcome == "expired":
            log_event(state, "Approval token expired before rejection; incident marked expired.")
            raise HTTPException(status_code=409, detail=msg or "Approval token has expired")
        if outcome != "claimed" or not token:
            raise HTTPException(status_code=409, detail=msg or f"Incident is in '{state.status}' state")

        gw_note = ""
        try:
            resp = httpx.post(
                f"{GATEWAY_URL}/reject/{token}",
                headers={"X-Aegis-Key": aegis_key},
                timeout=10.0,
            )
            resp.raise_for_status()
            gw_note = f" (gateway={resp.json().get('result')})"
        except Exception as exc:
            gw_note = f" (gateway notification warning: {exc})"

        state.status = IncidentStatus.rejected
        log_event(state, f"Operator rejected proposed action; approval invalidated and token purged{gw_note}.")
        return state


_FORBIDDEN_SNAPSHOT_KEYS = {"fault", "active_fault", "target_service", "ground_truth", "incident_id", "injected_at"}


def _sanitize_snapshot_for_ui(raw_snap: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitize observed snapshot like Detective sees, stripping ground-truth keys and excluding loadgen."""
    clean = copy.deepcopy(raw_snap or {})
    for k in list(clean.keys()):
        if k.lower() in _FORBIDDEN_SNAPSHOT_KEYS or "token" in k.lower() or "key" in k.lower():
            clean.pop(k, None)

    svcs = clean.get("services")
    if isinstance(svcs, dict):
        svcs.pop("loadgen", None)
        for svc_name in list(svcs.keys()):
            if svc_name not in ("web", "orders", "store"):
                svcs.pop(svc_name, None)
                continue
            sdata = svcs.get(svc_name)
            if not isinstance(sdata, dict):
                continue
            for sk in list(sdata.keys()):
                if sk.lower() in _FORBIDDEN_SNAPSHOT_KEYS or "token" in sk.lower():
                    sdata.pop(sk, None)
            if "recent_log_lines" in sdata:
                sdata["recent_log_lines"] = sanitize_log_lines(sdata.get("recent_log_lines") or [], max_lines=12, max_line_len=240)
            if "log_lines" in sdata:
                sdata["log_lines"] = sanitize_log_lines(sdata.get("log_lines") or [], max_lines=12, max_line_len=240)

    if isinstance(clean.get("recent_log_lines"), list):
        filtered = [ln for ln in clean["recent_log_lines"] if not str(ln).lstrip().startswith("[loadgen]")]
        clean["recent_log_lines"] = sanitize_log_lines(filtered, max_lines=12, max_line_len=240)
    if isinstance(clean.get("log_lines"), list):
        clean["log_lines"] = sanitize_log_lines(clean["log_lines"], max_lines=12, max_line_len=240)
    return clean


@app.get("/target/snapshot")
def get_target_snapshot(_: str = Depends(require_aegis_key)):
    backend = get_target()
    try:
        raw_snap = backend.observe("default")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Target observation unavailable: {exc}") from exc

    raw_topo = get_service_topology()
    ui_services = [s for s in (raw_topo.get("services") or ["web", "orders", "store"]) if s != "loadgen"]
    ui_deps: Dict[str, List[str]] = {}
    for svc in ui_services:
        ui_deps[svc] = [d for d in (raw_topo.get("dependencies", {}).get(svc) or []) if d != "loadgen"]
    topology = {
        "services": ui_services,
        "dependencies": ui_deps,
        "call_chain": " -> ".join(ui_services),
    }

    return {
        "target_mode": backend.backend_name,
        "available_faults": backend.available_faults(),
        "topology": topology,
        "snapshot": _sanitize_snapshot_for_ui(raw_snap),
    }


@app.post("/target/faults/{fault_type}")
def proxy_inject_fault(
    fault_type: str,
    incident_id: str = "default",
    service: Optional[str] = None,
    severity: float = 1.0,
    _: str = Depends(require_aegis_key),
):
    backend = get_target()
    if backend.backend_name == "docker":
        try:
            res = backend.inject_fault(fault_type, service=service, severity=severity)
            return {
                "status": "injected",
                "target_mode": "docker",
                "fault_type": fault_type,
                "target_service": res.get("target"),
                "inject_seconds": res.get("inject_seconds"),
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Docker lab fault injection failed: {exc}") from exc

    service_key = os.getenv("AEGIS_SERVICE_KEY", "").strip()
    if not service_key:
        raise HTTPException(status_code=503, detail="Service authentication key not configured")
    try:
        resp = httpx.post(
            f"{TARGET_SYSTEM_URL}/faults/{fault_type}",
            params={"incident_id": incident_id},
            headers={"X-Aegis-Key": service_key},
            timeout=10.0,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Target system unreachable: {exc}") from exc
    if resp.status_code >= 400:
        detail = None
        try:
            detail = resp.json().get("detail")
        except Exception:
            detail = resp.text
        raise HTTPException(status_code=resp.status_code, detail=detail or "Target fault injection failed")
    return resp.json()


@app.post("/target/reset")
def proxy_reset_target(
    incident_id: str = "default",
    _: str = Depends(require_aegis_key),
):
    backend = get_target()
    if backend.backend_name == "docker":
        try:
            res = backend.reset()
            return {"status": "reset", "target_mode": "docker", "result": res}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Docker lab reset failed: {exc}") from exc

    service_key = os.getenv("AEGIS_SERVICE_KEY", "").strip()
    if not service_key:
        raise HTTPException(status_code=503, detail="Service authentication key not configured")
    try:
        resp = httpx.post(
            f"{TARGET_SYSTEM_URL}/reset",
            params={"incident_id": incident_id},
            headers={"X-Aegis-Key": service_key},
            timeout=10.0,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Target system unreachable: {exc}") from exc
    if resp.status_code >= 400:
        detail = None
        try:
            detail = resp.json().get("detail")
        except Exception:
            detail = resp.text
        raise HTTPException(status_code=resp.status_code, detail=detail or "Target reset failed")
    return resp.json()


@app.get("/llm-call-counters")
def get_llm_call_counters(_: str = Depends(require_aegis_key)):
    return llm_call_counters


async def _authenticate_websocket(websocket: WebSocket) -> bool:
    for param_name in ("key", "aegis_key", "x_aegis_key", "token"):
        if param_name in websocket.query_params:
            await websocket.close(code=1008)
            return False

    origin = websocket.headers.get("origin")
    if origin is not None and origin not in ALLOWED_ORIGINS:
        await websocket.close(code=1008)
        return False

    await websocket.accept()
    expected = os.getenv("AEGIS_APPROVAL_KEY")
    if not expected:
        await websocket.close(code=1008)
        return False

    try:
        first_msg = await asyncio.wait_for(websocket.receive_text(), timeout=5.0)
    except Exception:
        await websocket.close(code=1008)
        return False

    provided_key: Optional[str] = None
    try:
        parsed = json.loads(first_msg)
        if isinstance(parsed, dict):
            raw_val = parsed.get("x_aegis_key") or parsed.get("aegis_key") or parsed.get("key")
            if isinstance(raw_val, str):
                provided_key = raw_val
        elif isinstance(parsed, str):
            provided_key = parsed
    except Exception:
        provided_key = first_msg

    if not provided_key or not hmac.compare_digest(provided_key.encode("utf-8"), expected.encode("utf-8")):
        await websocket.close(code=1008)
        return False
    return True


@app.websocket("/ws/incidents/{incident_id}")
async def websocket_incident_endpoint(websocket: WebSocket, incident_id: str):
    if not await _authenticate_websocket(websocket):
        return
    if incident_id not in manager.incident_listeners:
        manager.incident_listeners[incident_id] = []
    manager.incident_listeners[incident_id].append(websocket)

    orch_store.sync_expired_approvals(incident_id)
    row = orch_store.load_incident_state(incident_id)
    if row is not None:
        st = IncidentState(**row)
        incidents_db[incident_id] = st
        await websocket.send_json({
            "event_type": "init",
            "incident_id": incident_id,
            "status": st.status.value if isinstance(st.status, IncidentStatus) else str(st.status),
            "state": st.model_dump()
        })
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect_incident(incident_id, websocket)
    except Exception:
        manager.disconnect_incident(incident_id, websocket)


@app.websocket("/ws/incidents")
async def websocket_broadcast_endpoint(websocket: WebSocket):
    global main_event_loop
    main_event_loop = asyncio.get_running_loop()
    if not await _authenticate_websocket(websocket):
        return
    manager.broadcast_listeners.append(websocket)
    orch_store.sync_expired_approvals()
    rows = orch_store.load_all_incidents()
    await websocket.send_json({
        "event_type": "init",
        "incidents": rows,
    })
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect_broadcast(websocket)
    except Exception:
        manager.disconnect_broadcast(websocket)
