import os
import json
import hmac
import threading
import sqlite3
import uuid
import yaml
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional
from fastapi import FastAPI, Header, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from dotenv import load_dotenv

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

pending_tokens: Dict[str, Dict[str, Any]] = {}
tokens_lock = threading.Lock()

def require_aegis_key(
    x_aegis_key: Optional[str] = Header(default=None, alias="X-Aegis-Key"),
) -> str:
    expected = os.getenv("AEGIS_APPROVAL_KEY")
    if not expected or x_aegis_key is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not hmac.compare_digest(x_aegis_key.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return x_aegis_key

def get_db_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_db_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                action_type TEXT NOT NULL,
                action_payload TEXT NOT NULL,
                verdict TEXT NOT NULL,
                deciding_rule TEXT NOT NULL,
                token TEXT
            );
        """)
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
            raise ValueError(f"Rule '{rule_id}' has invalid verdict '{verdict}' (expected one of {sorted(ALLOWED_VERDICTS)})")

        validated_rules.append({"id": rule_id, "condition": cond, "verdict": verdict})
    return validated_rules

RULES = load_rules()

def insert_audit_log(
    action_type: str,
    payload: dict,
    verdict: str,
    deciding_rule: str,
    token: Optional[str] = None,
    timestamp: Optional[str] = None
):
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).isoformat()
    payload_json = json.dumps(payload)
    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO audit_log (timestamp, action_type, action_payload, verdict, deciding_rule, token)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (timestamp, action_type, payload_json, verdict, deciding_rule, token)
        )
        conn.commit()

app = FastAPI(title="Aegis Policy Gateway")

@app.on_event("startup")
def validate_rules_on_startup():
    global RULES
    RULES = load_rules()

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
def evaluate_action(req: EvaluateRequest):
    context = {
        "action": {
            "type": req.action_type,
            "payload": req.payload
        },
        "payload": req.payload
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
        expires_at = now + timedelta(seconds=APPROVAL_TOKEN_TTL_SECONDS)
        expires_at_iso = expires_at.isoformat()
        
        with tokens_lock:
            pending_tokens[token] = {
                "action_type": req.action_type,
                "payload": req.payload,
                "deciding_rule": deciding_rule,
                "expires_at": expires_at
            }
        
        insert_audit_log(
            action_type=req.action_type,
            payload=req.payload,
            verdict="needs-approval",
            deciding_rule=deciding_rule,
            token=token,
            timestamp=now_iso
        )
        
        return EvaluateResponse(
            verdict=verdict,
            deciding_rule=deciding_rule,
            token=token,
            expires_at=expires_at_iso
        )
    else:
        insert_audit_log(
            action_type=req.action_type,
            payload=req.payload,
            verdict=verdict,
            deciding_rule=deciding_rule,
            token=None,
            timestamp=now_iso
        )
        
        return EvaluateResponse(
            verdict=verdict,
            deciding_rule=deciding_rule,
            token=None,
            expires_at=None
        )

@app.post("/confirm/{token}", response_model=ConfirmResponse)
def confirm_action(token: str, _: str = Depends(require_aegis_key)):
    with tokens_lock:
        info = pending_tokens.pop(token, None)
    if info is None:
        return ConfirmResponse(result="not_found")
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    
    if now > info["expires_at"]:
        result = "expired"
    else:
        result = "approved"
        
    insert_audit_log(
        action_type=info["action_type"],
        payload=info["payload"],
        verdict=result,
        deciding_rule=info["deciding_rule"],
        token=token,
        timestamp=now_iso
    )
    
    return ConfirmResponse(result=result)

@app.get("/audit-log")
def get_audit_log(limit: int = 50):
    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            SELECT id, timestamp, action_type, action_payload, verdict, deciding_rule
            FROM audit_log
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,)
        )
        rows = cursor.fetchall()
        result = []
        for r in rows:
            result.append({
                "id": r["id"],
                "timestamp": r["timestamp"],
                "action_type": r["action_type"],
                "action_payload": r["action_payload"],
                "verdict": r["verdict"],
                "deciding_rule": r["deciding_rule"]
            })
        return result
