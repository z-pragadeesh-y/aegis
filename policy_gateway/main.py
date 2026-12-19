"""Aegis Policy Gateway: AST rule evaluator, SHA-256 hashed approval tokens, and hash-chained SQLite audit log."""

import hashlib
import hmac
import json
import os
import sqlite3
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import yaml
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from policy_gateway.expression_evaluator import evaluate_condition, validate_condition

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
env_path = os.path.join(ROOT_DIR, ".env")
load_dotenv(dotenv_path=env_path)

db_path_env = os.getenv("SQLITE_DB_PATH", "./audit_log/aegis_audit.db")
if not os.path.isabs(db_path_env):
    DB_PATH = os.path.normpath(os.path.join(ROOT_DIR, db_path_env))
else:
    DB_PATH = db_path_env

os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

APPROVAL_TOKEN_TTL_SECONDS = 120
RULES_FILE_PATH = os.path.join(os.path.dirname(__file__), "rules.yaml")
ALLOWED_VERDICTS = {"auto-approve", "needs-approval", "deny"}
GENESIS_HASH = "GENESIS"

_DB_LOCK = threading.RLock()


def _check_header_key(x_aegis_key: Optional[str], env_var: str) -> str:
    expected = os.getenv(env_var)
    if not expected or x_aegis_key is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not hmac.compare_digest(x_aegis_key.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return x_aegis_key


def require_aegis_key(
    x_aegis_key: Optional[str] = Header(default=None, alias="X-Aegis-Key"),
) -> str:
    return _check_header_key(x_aegis_key, "AEGIS_APPROVAL_KEY")


def require_service_key(
    x_aegis_key: Optional[str] = Header(default=None, alias="X-Aegis-Key"),
) -> str:
    return _check_header_key(x_aegis_key, "AEGIS_SERVICE_KEY")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def compute_audit_row_hash(
    prev_hash: str,
    timestamp: str,
    action_type: str,
    action_payload: str,
    verdict: str,
    deciding_rule: str,
) -> str:
    canonical = json.dumps(
        {
            "prev_hash": prev_hash,
            "timestamp": timestamp,
            "action_type": action_type,
            "action_payload": action_payload,
            "verdict": verdict,
            "deciding_rule": deciding_rule,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def get_db_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _migrate_and_backfill_audit_chain(conn: sqlite3.Connection) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(audit_log)").fetchall()}
    if "deciding_rule" not in cols:
        conn.execute("ALTER TABLE audit_log ADD COLUMN deciding_rule TEXT NOT NULL DEFAULT ''")
    if "prev_hash" not in cols:
        conn.execute("ALTER TABLE audit_log ADD COLUMN prev_hash TEXT")
    if "row_hash" not in cols:
        conn.execute("ALTER TABLE audit_log ADD COLUMN row_hash TEXT")

    rows = conn.execute(
        """
        SELECT id, timestamp, action_type, action_payload, verdict, deciding_rule, prev_hash, row_hash
        FROM audit_log
        ORDER BY id ASC
        """
    ).fetchall()
    prev = GENESIS_HASH
    for r in rows:
        if r["prev_hash"] and r["row_hash"]:
            prev = r["row_hash"]
            continue
        computed = compute_audit_row_hash(
            prev,
            r["timestamp"],
            r["action_type"],
            r["action_payload"],
            r["verdict"],
            r["deciding_rule"],
        )
        conn.execute(
            "UPDATE audit_log SET prev_hash = ?, row_hash = ? WHERE id = ?",
            (prev, computed, r["id"]),
        )
        prev = computed


def init_db(db_path: Optional[str] = None) -> None:
    with _DB_LOCK:
        with get_db_connection(db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    action_payload TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    deciding_rule TEXT NOT NULL,
                    token TEXT,
                    prev_hash TEXT,
                    row_hash TEXT
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS gateway_tokens (
                    token_hash TEXT PRIMARY KEY,
                    action_type TEXT NOT NULL,
                    action_payload TEXT NOT NULL,
                    deciding_rule TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    used_at TEXT
                );
                """
            )
            _migrate_and_backfill_audit_chain(conn)
            conn.commit()


init_db()


def load_rules(rules_file: Optional[str] = None) -> List[Dict[str, str]]:
    target = rules_file or RULES_FILE_PATH
    if not os.path.exists(target):
        raise ValueError(f"Policy rules file not found: {target}")

    with open(target, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    if not isinstance(data, dict) or not isinstance(data.get("rules"), list) or not data["rules"]:
        raise ValueError(f"Invalid rules structure in {target}: expected non-empty 'rules' list")

    validated_rules: List[Dict[str, str]] = []
    seen_ids = set()
    for idx, item in enumerate(data["rules"]):
        if not isinstance(item, dict):
            raise ValueError(f"Rule #{idx} in {target} must be a mapping")
        rule_id = item.get("id")
        cond = item.get("condition")
        verdict = item.get("verdict")
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise ValueError(f"Rule #{idx} missing valid string 'id'")
        rule_id = rule_id.strip()
        if rule_id in seen_ids:
            raise ValueError(f"Duplicate rule id '{rule_id}' in {target}")
        seen_ids.add(rule_id)

        if not isinstance(cond, str) or not cond.strip():
            raise ValueError(f"Rule '{rule_id}' missing valid string 'condition'")
        validate_condition(cond)

        if not isinstance(verdict, str) or verdict not in ALLOWED_VERDICTS:
            raise ValueError(
                f"Rule '{rule_id}' has invalid verdict '{verdict}' (expected one of {sorted(ALLOWED_VERDICTS)})"
            )

        validated_rules.append({"id": rule_id, "condition": cond, "verdict": verdict})
    return validated_rules


RULES = load_rules()


def insert_audit_log(
    action_type: str,
    payload: dict,
    verdict: str,
    deciding_rule: str,
    token: Optional[str] = None,
    timestamp: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).isoformat()
    payload_json = json.dumps(payload)
    # Never persist raw plaintext tokens in audit_log
    stored_token_ref = hash_token(token) if token and len(token) != 64 else token
    with _DB_LOCK:
        with get_db_connection(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            last = conn.execute("SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
            prev_hash = last["row_hash"] if (last is not None and last["row_hash"]) else GENESIS_HASH
            row_hash = compute_audit_row_hash(
                prev_hash,
                timestamp,
                action_type,
                payload_json,
                verdict,
                deciding_rule,
            )
            cur = conn.execute(
                """
                INSERT INTO audit_log (
                    timestamp, action_type, action_payload, verdict, deciding_rule, token, prev_hash, row_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (timestamp, action_type, payload_json, verdict, deciding_rule, stored_token_ref, prev_hash, row_hash),
            )
            row_id = cur.lastrowid
            conn.commit()
            return {"id": row_id, "prev_hash": prev_hash, "row_hash": row_hash}


def verify_audit_chain(db_path: Optional[str] = None) -> Dict[str, Any]:
    """Walk the audit_log hash chain and report the first broken row, if any."""
    with _DB_LOCK:
        with get_db_connection(db_path) as conn:
            rows = conn.execute(
                """
                SELECT id, timestamp, action_type, action_payload, verdict, deciding_rule, prev_hash, row_hash
                FROM audit_log
                ORDER BY id ASC
                """
            ).fetchall()
    expected_prev = GENESIS_HASH
    for idx, r in enumerate(rows):
        row_id = r["id"]
        if r["prev_hash"] != expected_prev:
            return {
                "valid": False,
                "first_broken_id": row_id,
                "checked_rows": idx + 1,
                "head_hash": expected_prev,
                "reason": f"prev_hash mismatch on row {row_id}",
            }
        expected_hash = compute_audit_row_hash(
            expected_prev,
            r["timestamp"],
            r["action_type"],
            r["action_payload"],
            r["verdict"],
            r["deciding_rule"],
        )
        if r["row_hash"] != expected_hash:
            return {
                "valid": False,
                "first_broken_id": row_id,
                "checked_rows": idx + 1,
                "head_hash": expected_prev,
                "reason": f"row_hash mismatch on row {row_id}",
            }
        expected_prev = r["row_hash"]

    return {
        "valid": True,
        "first_broken_id": None,
        "checked_rows": len(rows),
        "head_hash": expected_prev,
        "reason": None,
    }


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global RULES
    init_db()
    RULES = load_rules()
    yield


app = FastAPI(title="Aegis Policy Gateway", lifespan=_lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class EvaluateRequest(BaseModel):
    action_type: str
    payload: Dict[str, Any] = Field(default_factory=dict)


class EvaluateResponse(BaseModel):
    verdict: str
    deciding_rule: str
    token: Optional[str] = None
    expires_at: Optional[str] = None


class ConfirmResponse(BaseModel):
    result: str


@app.post("/evaluate", response_model=EvaluateResponse)
def evaluate_action(req: EvaluateRequest, _: str = Depends(require_service_key)):
    context = {
        "action": {
            "type": req.action_type,
            "payload": req.payload,
        },
        "payload": req.payload,
    }

    matched_rule = None
    eval_error_rule = None
    for rule in RULES:
        condition_str = rule.get("condition", "")
        try:
            if evaluate_condition(condition_str, context):
                matched_rule = rule
                break
        except Exception:
            eval_error_rule = rule.get("id", "unknown")
            break

    if eval_error_rule is not None:
        verdict = "deny"
        deciding_rule = f"rule-eval-error:{eval_error_rule}"
    elif matched_rule:
        verdict = matched_rule["verdict"]
        deciding_rule = matched_rule["id"]
    else:
        verdict = "deny"
        deciding_rule = "default-deny-fail-closed"

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    if verdict == "needs-approval":
        token = str(uuid.uuid4())
        tok_hash = hash_token(token)
        expires_at = now + timedelta(seconds=APPROVAL_TOKEN_TTL_SECONDS)
        expires_at_iso = expires_at.isoformat()

        with _DB_LOCK:
            with get_db_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO gateway_tokens (
                        token_hash, action_type, action_payload, deciding_rule, expires_at, used, created_at, used_at
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, NULL)
                    """,
                    (tok_hash, req.action_type, json.dumps(req.payload), deciding_rule, expires_at_iso, now_iso),
                )
                conn.commit()

        insert_audit_log(
            action_type=req.action_type,
            payload=req.payload,
            verdict="needs-approval",
            deciding_rule=deciding_rule,
            token=tok_hash,
            timestamp=now_iso,
        )

        return EvaluateResponse(
            verdict=verdict,
            deciding_rule=deciding_rule,
            token=token,
            expires_at=expires_at_iso,
        )

    insert_audit_log(
        action_type=req.action_type,
        payload=req.payload,
        verdict=verdict,
        deciding_rule=deciding_rule,
        token=None,
        timestamp=now_iso,
    )

    return EvaluateResponse(
        verdict=verdict,
        deciding_rule=deciding_rule,
        token=None,
        expires_at=None,
    )


@app.post("/confirm/{token}", response_model=ConfirmResponse)
def confirm_action(token: str, _: str = Depends(require_aegis_key)):
    tok_hash = hash_token(token)
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    with _DB_LOCK:
        with get_db_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM gateway_tokens WHERE token_hash = ?",
                (tok_hash,),
            ).fetchone()
            if row is None or int(row["used"]) != 0:
                conn.rollback()
                return ConfirmResponse(result="not_found")

            exp_dt = datetime.fromisoformat(row["expires_at"])
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)

            cur = conn.execute(
                "UPDATE gateway_tokens SET used = 1, used_at = ? WHERE token_hash = ? AND used = 0",
                (now_iso, tok_hash),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return ConfirmResponse(result="not_found")
            conn.commit()

        result = "expired" if now > exp_dt else "approved"
        payload_dict = json.loads(row["action_payload"])
        insert_audit_log(
            action_type=row["action_type"],
            payload=payload_dict,
            verdict=result,
            deciding_rule=row["deciding_rule"],
            token=tok_hash,
            timestamp=now_iso,
        )
        return ConfirmResponse(result=result)


@app.post("/reject/{token}", response_model=ConfirmResponse)
def reject_action(token: str, _: str = Depends(require_aegis_key)):
    tok_hash = hash_token(token)
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    with _DB_LOCK:
        with get_db_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM gateway_tokens WHERE token_hash = ?",
                (tok_hash,),
            ).fetchone()
            if row is None or int(row["used"]) != 0:
                conn.rollback()
                return ConfirmResponse(result="not_found")

            cur = conn.execute(
                "UPDATE gateway_tokens SET used = 1, used_at = ? WHERE token_hash = ? AND used = 0",
                (now_iso, tok_hash),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return ConfirmResponse(result="not_found")
            conn.commit()

        payload_dict = json.loads(row["action_payload"])
        insert_audit_log(
            action_type=row["action_type"],
            payload=payload_dict,
            verdict="rejected",
            deciding_rule=row["deciding_rule"],
            token=tok_hash,
            timestamp=now_iso,
        )
        return ConfirmResponse(result="rejected")


@app.get("/audit-log")
def get_audit_log(limit: int = 50, _: str = Depends(require_aegis_key)):
    with _DB_LOCK:
        with get_db_connection() as conn:
            rows = conn.execute(
                """
                SELECT id, timestamp, action_type, action_payload, verdict, deciding_rule, prev_hash, row_hash
                FROM audit_log
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "timestamp": r["timestamp"],
                    "action_type": r["action_type"],
                    "action_payload": r["action_payload"],
                    "verdict": r["verdict"],
                    "deciding_rule": r["deciding_rule"],
                    "prev_hash": r["prev_hash"],
                    "row_hash": r["row_hash"],
                }
                for r in rows
            ]


@app.get("/audit-log/verify")
def verify_audit_log_endpoint(_: str = Depends(require_aegis_key)):
    return verify_audit_chain()
