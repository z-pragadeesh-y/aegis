"""SQLite persistence layer for Aegis Orchestrator (incidents, event_log, approvals, idempotent executions)."""

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_orchestrator_db_path() -> str:
    env_val = os.getenv("ORCHESTRATOR_DB_PATH")
    if not env_val:
        # Co-locate beside SQLITE_DB_PATH if set (helps isolated test tmp_paths)
        audit_env = os.getenv("SQLITE_DB_PATH")
        if audit_env:
            env_val = os.path.join(os.path.dirname(os.path.abspath(audit_env)), "aegis_orchestrator.db")
        else:
            env_val = os.path.join(ROOT_DIR, "audit_log", "aegis_orchestrator.db")
    if not os.path.isabs(env_val):
        env_val = os.path.normpath(os.path.join(ROOT_DIR, env_val))
    os.makedirs(os.path.dirname(env_val), exist_ok=True)
    return env_val


DB_PATH = resolve_orchestrator_db_path()
_DB_WRITE_LOCK = threading.RLock()


def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_orchestrator_db(db_path: Optional[str] = None) -> None:
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incidents (
                    incident_id TEXT PRIMARY KEY,
                    description TEXT NOT NULL,
                    status TEXT NOT NULL,
                    desired_action_type TEXT,
                    metrics_json TEXT,
                    diagnosis_json TEXT,
                    proposed_action_json TEXT,
                    policy_verdict_json TEXT,
                    verification_json TEXT,
                    needs_human_review INTEGER NOT NULL DEFAULT 0,
                    recalled_memory_point_id TEXT,
                    postmortem TEXT,
                    interrupted_from TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS event_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    incident_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    entry TEXT NOT NULL,
                    FOREIGN KEY (incident_id) REFERENCES incidents(incident_id)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS approvals (
                    incident_id TEXT PRIMARY KEY,
                    token TEXT NOT NULL,
                    expires_at TEXT,
                    status TEXT NOT NULL,
                    deciding_rule TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (incident_id) REFERENCES incidents(incident_id)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS executions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    incident_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    target TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (incident_id) REFERENCES incidents(incident_id)
                );
                """
            )
            conn.commit()


def _dumps_opt(val: Optional[Dict[str, Any]]) -> Optional[str]:
    return json.dumps(val) if val is not None else None


def _loads_opt(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    return json.loads(raw)


def _row_to_state_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    events = [
        r["entry"]
        for r in conn.execute(
            "SELECT entry FROM event_log WHERE incident_id = ? ORDER BY id ASC",
            (row["incident_id"],),
        ).fetchall()
    ]
    app_row = conn.execute(
        "SELECT expires_at FROM approvals WHERE incident_id = ?",
        (row["incident_id"],),
    ).fetchone()
    return {
        "incident_id": row["incident_id"],
        "description": row["description"],
        "status": row["status"],
        "metrics": _loads_opt(row["metrics_json"]),
        "diagnosis": _loads_opt(row["diagnosis_json"]),
        "proposed_action": _loads_opt(row["proposed_action_json"]),
        "policy_verdict": _loads_opt(row["policy_verdict_json"]),
        "verification": _loads_opt(row["verification_json"]),
        "needs_human_review": bool(row["needs_human_review"]),
        "recalled_memory_point_id": row["recalled_memory_point_id"],
        "postmortem": row["postmortem"],
        "interrupted_from": row["interrupted_from"],
        "approval_expires_at": app_row["expires_at"] if app_row is not None else None,
        "event_log": events,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def save_incident_state(state_dict: Dict[str, Any], db_path: Optional[str] = None) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            conn.execute(
                """
                INSERT INTO incidents (
                    incident_id, description, status, desired_action_type,
                    metrics_json, diagnosis_json, proposed_action_json,
                    policy_verdict_json, verification_json,
                    needs_human_review, recalled_memory_point_id, postmortem,
                    interrupted_from, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(incident_id) DO UPDATE SET
                    description = excluded.description,
                    status = excluded.status,
                    metrics_json = excluded.metrics_json,
                    diagnosis_json = excluded.diagnosis_json,
                    proposed_action_json = excluded.proposed_action_json,
                    policy_verdict_json = excluded.policy_verdict_json,
                    verification_json = excluded.verification_json,
                    needs_human_review = excluded.needs_human_review,
                    recalled_memory_point_id = excluded.recalled_memory_point_id,
                    postmortem = excluded.postmortem,
                    interrupted_from = excluded.interrupted_from,
                    updated_at = excluded.updated_at
                """,
                (
                    state_dict["incident_id"],
                    state_dict["description"],
                    str(state_dict["status"].value if hasattr(state_dict["status"], "value") else state_dict["status"]),
                    state_dict.get("desired_action_type"),
                    _dumps_opt(state_dict.get("metrics")),
                    _dumps_opt(state_dict.get("diagnosis")),
                    _dumps_opt(state_dict.get("proposed_action")),
                    _dumps_opt(state_dict.get("policy_verdict")),
                    _dumps_opt(state_dict.get("verification")),
                    1 if state_dict.get("needs_human_review") else 0,
                    state_dict.get("recalled_memory_point_id"),
                    state_dict.get("postmortem"),
                    state_dict.get("interrupted_from"),
                    state_dict.get("created_at") or now,
                    state_dict.get("updated_at") or now,
                ),
            )
            conn.commit()


def append_event_log_db(incident_id: str, timestamp: str, entry: str, db_path: Optional[str] = None) -> None:
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            conn.execute(
                "INSERT INTO event_log (incident_id, timestamp, entry) VALUES (?, ?, ?)",
                (incident_id, timestamp, entry),
            )
            conn.execute(
                "UPDATE incidents SET updated_at = ? WHERE incident_id = ?",
                (timestamp, incident_id),
            )
            conn.commit()


_TERMINAL_STATUSES = {"done", "failed", "expired", "interrupted", "rejected"}


def purge_approval_token(incident_id: str, new_status: Optional[str] = None, db_path: Optional[str] = None) -> None:
    """Erase raw token plaintext once an approval reaches a terminal state."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            if new_status is not None:
                conn.execute(
                    "UPDATE approvals SET token = '', status = ?, updated_at = ? WHERE incident_id = ?",
                    (new_status, now_iso, incident_id),
                )
            else:
                conn.execute(
                    "UPDATE approvals SET token = '', updated_at = ? WHERE incident_id = ?",
                    (now_iso, incident_id),
                )
            conn.commit()


def save_state_with_event(
    state_dict: Dict[str, Any],
    timestamp: str,
    entry: str,
    db_path: Optional[str] = None,
) -> None:
    """Atomically persist incident snapshot and append its event_log row in one transaction."""
    status_val = str(state_dict["status"].value if hasattr(state_dict["status"], "value") else state_dict["status"])
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO incidents (
                    incident_id, description, status, desired_action_type,
                    metrics_json, diagnosis_json, proposed_action_json,
                    policy_verdict_json, verification_json,
                    needs_human_review, recalled_memory_point_id, postmortem,
                    interrupted_from, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(incident_id) DO UPDATE SET
                    description = excluded.description,
                    status = excluded.status,
                    metrics_json = excluded.metrics_json,
                    diagnosis_json = excluded.diagnosis_json,
                    proposed_action_json = excluded.proposed_action_json,
                    policy_verdict_json = excluded.policy_verdict_json,
                    verification_json = excluded.verification_json,
                    needs_human_review = excluded.needs_human_review,
                    recalled_memory_point_id = excluded.recalled_memory_point_id,
                    postmortem = excluded.postmortem,
                    interrupted_from = excluded.interrupted_from,
                    updated_at = excluded.updated_at
                """,
                (
                    state_dict["incident_id"],
                    state_dict["description"],
                    status_val,
                    state_dict.get("desired_action_type"),
                    _dumps_opt(state_dict.get("metrics")),
                    _dumps_opt(state_dict.get("diagnosis")),
                    _dumps_opt(state_dict.get("proposed_action")),
                    _dumps_opt(state_dict.get("policy_verdict")),
                    _dumps_opt(state_dict.get("verification")),
                    1 if state_dict.get("needs_human_review") else 0,
                    state_dict.get("recalled_memory_point_id"),
                    state_dict.get("postmortem"),
                    state_dict.get("interrupted_from"),
                    state_dict.get("created_at") or timestamp,
                    timestamp,
                ),
            )
            conn.execute(
                "INSERT INTO event_log (incident_id, timestamp, entry) VALUES (?, ?, ?)",
                (state_dict["incident_id"], timestamp, entry),
            )
            if status_val in _TERMINAL_STATUSES:
                conn.execute(
                    "UPDATE approvals SET token = '', status = CASE WHEN status = 'pending' THEN ? ELSE status END, updated_at = ? WHERE incident_id = ? AND token != ''",
                    ("expired" if status_val == "expired" else "failed" if status_val in ("failed", "interrupted") else "used", timestamp, state_dict["incident_id"]),
                )
            conn.commit()


def load_incident_state(incident_id: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            row = conn.execute(
                "SELECT * FROM incidents WHERE incident_id = ?",
                (incident_id,),
            ).fetchone()
            if row is None:
                return None
            return _row_to_state_dict(conn, row)


def load_all_incidents(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            rows = conn.execute("SELECT * FROM incidents ORDER BY created_at ASC").fetchall()
            return [_row_to_state_dict(conn, r) for r in rows]


def save_pending_approval(
    incident_id: str,
    token: str,
    expires_at: Optional[str],
    deciding_rule: Optional[str],
    db_path: Optional[str] = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            conn.execute(
                """
                INSERT INTO approvals (incident_id, token, expires_at, status, deciding_rule, created_at, updated_at)
                VALUES (?, ?, ?, 'pending', ?, ?, ?)
                ON CONFLICT(incident_id) DO UPDATE SET
                    token = excluded.token,
                    expires_at = excluded.expires_at,
                    status = 'pending',
                    deciding_rule = excluded.deciding_rule,
                    updated_at = excluded.updated_at
                """,
                (incident_id, token, expires_at, deciding_rule, now, now),
            )
            conn.commit()


def get_approval_record(incident_id: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            row = conn.execute("SELECT * FROM approvals WHERE incident_id = ?", (incident_id,)).fetchone()
            return dict(row) if row is not None else None


def _is_expired_iso(expires_at: Optional[str], now: Optional[datetime] = None) -> bool:
    if not expires_at:
        return False
    ref = now or datetime.now(timezone.utc)
    try:
        dt = datetime.fromisoformat(expires_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return ref > dt
    except Exception:
        return True


def claim_pending_approval_and_transition(
    incident_id: str,
    db_path: Optional[str] = None,
) -> Tuple[str, Optional[str], Optional[str]]:
    """
    Atomically claim a valid pending approval in SQLite and move incident to 'executing_action'.
    Returns (outcome, token, detail_message) where outcome is one of:
      'claimed', 'not_found', 'expired', 'wrong_status', 'no_token'.
    """
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            inc = conn.execute(
                "SELECT status FROM incidents WHERE incident_id = ?",
                (incident_id,),
            ).fetchone()
            if inc is None:
                conn.rollback()
                return "not_found", None, "Incident not found"

            cur_status = inc["status"]
            app = conn.execute(
                "SELECT token, expires_at, status FROM approvals WHERE incident_id = ?",
                (incident_id,),
            ).fetchone()

            if cur_status != "awaiting_approval":
                conn.rollback()
                return "wrong_status", None, f"Incident is in '{cur_status}' state, not 'awaiting_approval'"

            if app is None:
                conn.rollback()
                return "no_token", None, "No approval token found on incident"

            if app["status"] == "expired" or _is_expired_iso(app["expires_at"], now_dt):
                conn.execute(
                    "UPDATE approvals SET status = 'expired', token = '', updated_at = ? WHERE incident_id = ?",
                    (now_iso, incident_id),
                )
                conn.execute(
                    "UPDATE incidents SET status = 'expired', updated_at = ? WHERE incident_id = ?",
                    (now_iso, incident_id),
                )
                conn.commit()
                return "expired", None, "Approval token has expired"

            if app["status"] != "pending":
                conn.rollback()
                return "no_token", None, f"Approval token already '{app['status']}'"

            raw_token = app["token"]
            cur_upd = conn.execute(
                "UPDATE approvals SET status = 'used', token = '', updated_at = ? WHERE incident_id = ? AND status = 'pending'",
                (now_iso, incident_id),
            )
            if cur_upd.rowcount != 1:
                conn.rollback()
                return "wrong_status", None, "Concurrent approval claim lost race"

            conn.execute(
                "UPDATE incidents SET status = 'executing_action', updated_at = ? WHERE incident_id = ? AND status = 'awaiting_approval'",
                (now_iso, incident_id),
            )
            conn.commit()
            return "claimed", raw_token, None


def reject_pending_approval_and_transition(
    incident_id: str,
    db_path: Optional[str] = None,
) -> Tuple[str, Optional[str], Optional[str]]:
    """
    Atomically reject a pending approval in SQLite, purge raw token, and transition incident to 'rejected'.
    Returns (outcome, token, detail_message) where outcome is one of:
      'claimed', 'not_found', 'expired', 'wrong_status', 'no_token'.
    """
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            inc = conn.execute(
                "SELECT status FROM incidents WHERE incident_id = ?",
                (incident_id,),
            ).fetchone()
            if inc is None:
                conn.rollback()
                return "not_found", None, "Incident not found"

            cur_status = inc["status"]
            if cur_status != "awaiting_approval":
                conn.rollback()
                return "wrong_status", None, f"Incident is in '{cur_status}' state, not 'awaiting_approval'"

            app = conn.execute(
                "SELECT token, expires_at, status FROM approvals WHERE incident_id = ?",
                (incident_id,),
            ).fetchone()
            if app is None:
                conn.rollback()
                return "no_token", None, "No approval token found on incident"

            if app["status"] == "expired" or _is_expired_iso(app["expires_at"], now_dt):
                conn.execute(
                    "UPDATE approvals SET status = 'expired', token = '', updated_at = ? WHERE incident_id = ?",
                    (now_iso, incident_id),
                )
                conn.execute(
                    "UPDATE incidents SET status = 'expired', updated_at = ? WHERE incident_id = ?",
                    (now_iso, incident_id),
                )
                conn.commit()
                return "expired", None, "Approval token has expired"

            if app["status"] != "pending":
                conn.rollback()
                return "wrong_status", None, f"Approval already '{app['status']}'"

            raw_token = app["token"]
            cur_upd = conn.execute(
                "UPDATE approvals SET status = 'rejected', token = '', updated_at = ? WHERE incident_id = ? AND status = 'pending'",
                (now_iso, incident_id),
            )
            if cur_upd.rowcount != 1:
                conn.rollback()
                return "wrong_status", None, "Concurrent approval update lost race"

            conn.execute(
                "UPDATE incidents SET status = 'rejected', updated_at = ? WHERE incident_id = ? AND status = 'awaiting_approval'",
                (now_iso, incident_id),
            )
            conn.commit()
            return "claimed", raw_token, None


def sync_expired_approvals(incident_id: Optional[str] = None, db_path: Optional[str] = None) -> List[str]:
    """Check awaiting_approval incidents whose token TTL passed; mark both approval & incident 'expired'."""
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    expired_ids: List[str] = []
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            query = (
                "SELECT i.incident_id, a.expires_at, a.status AS app_status "
                "FROM incidents i LEFT JOIN approvals a ON i.incident_id = a.incident_id "
                "WHERE i.status = 'awaiting_approval'"
            )
            params: Tuple[Any, ...] = ()
            if incident_id is not None:
                query += " AND i.incident_id = ?"
                params = (incident_id,)
            rows = conn.execute(query, params).fetchall()
            for r in rows:
                app_status = r["app_status"]
                if app_status == "expired" or (r["expires_at"] and _is_expired_iso(r["expires_at"], now_dt)):
                    iid = r["incident_id"]
                    conn.execute(
                        "UPDATE approvals SET status = 'expired', token = '', updated_at = ? WHERE incident_id = ?",
                        (now_iso, iid),
                    )
                    conn.execute(
                        "UPDATE incidents SET status = 'expired', updated_at = ? WHERE incident_id = ?",
                        (now_iso, iid),
                    )
                    conn.execute(
                        "INSERT INTO event_log (incident_id, timestamp, entry) VALUES (?, ?, ?)",
                        (iid, now_iso, f"[{now_iso}] Approval token expired; incident status transitioned to 'expired'."),
                    )
                    expired_ids.append(iid)
            conn.commit()
    return expired_ids


def acquire_execution_record(
    incident_id: str,
    action_type: str,
    target: str,
    params: Dict[str, Any],
    db_path: Optional[str] = None,
) -> Optional[str]:
    """
    Insert a unique execution idempotency record ('incident_id:action_type:target').
    Returns the idempotency_key on first insert, or None if already executed/recorded.
    """
    idem_key = f"{incident_id}:{action_type}:{target}"
    now_iso = datetime.now(timezone.utc).isoformat()
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO executions (
                        idempotency_key, incident_id, action_type, target,
                        params_json, status, result_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'started', NULL, ?, ?)
                    """,
                    (idem_key, incident_id, action_type, target, json.dumps(params or {}), now_iso, now_iso),
                )
                conn.commit()
                return idem_key
            except sqlite3.IntegrityError:
                conn.rollback()
                return None


def update_execution_record(
    idempotency_key: str,
    status: str,
    result: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            conn.execute(
                "UPDATE executions SET status = ?, result_json = ?, updated_at = ? WHERE idempotency_key = ?",
                (status, _dumps_opt(result), now_iso, idempotency_key),
            )
            conn.commit()


def load_executions_for_incident(incident_id: str, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM executions WHERE incident_id = ? ORDER BY id ASC",
                (incident_id,),
            ).fetchall()
            return [dict(r) for r in rows]


def find_mid_execution_incidents(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return incidents whose persisted status was mid-execution at shutdown/crash."""
    with _DB_WRITE_LOCK:
        with _connect(db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM incidents WHERE status IN ('executing_action', 'remediating', 'verifying', 'communicating')"
            ).fetchall()
            return [_row_to_state_dict(conn, r) for r in rows]
