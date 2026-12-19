"""Dependency-aware Detective Agent with code-level evidence verification."""

import json
import os
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agents.llm import OutputValidationError, call_structured_llm
from agents.sanitize import (
    format_untrusted_logs_block,
    sanitize_log_lines,
    split_snapshot_facts_and_logs,
)

DEFAULT_SERVICE_TOPOLOGY: Dict[str, Any] = {
    "services": ["loadgen", "web", "orders", "store"],
    "dependencies": {
        "loadgen": ["web"],
        "web": ["orders"],
        "orders": ["store"],
        "store": [],
    },
    "call_chain": "loadgen -> web -> orders -> store",
    "actionable_services": ["web", "orders", "store"],
}


def get_service_topology() -> Dict[str, Any]:
    raw = os.getenv("AEGIS_TOPOLOGY_JSON")
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                return loaded
        except Exception:
            pass
    return dict(DEFAULT_SERVICE_TOPOLOGY)


class EvidenceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service: str = Field(max_length=64)
    source: Literal["log", "metric"]
    quote_or_field: str = Field(max_length=240)
    why: str = Field(max_length=300)

    @field_validator("service", "quote_or_field", "why")
    def validate_non_empty_field(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("Evidence field must be a non-empty string")
        return v.strip()


class DetectiveDiagnosis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root_cause_service: str = Field(default="orders", max_length=64)
    root_cause: str = Field(max_length=500)
    evidence: List[EvidenceItem] = Field(default_factory=list, max_length=10)
    affected_services: List[str] = Field(default_factory=list, max_length=10)
    confidence: Literal["low", "medium", "high"] = "low"
    alternatives: List[str] = Field(default_factory=list, max_length=5)
    verified_evidence_count: int = 0
    dropped_evidence_count: int = 0

    @field_validator("alternatives", mode="before")
    def normalize_alternatives(cls, v):
        if v is None:
            return []
        items = list(v) if isinstance(v, (list, tuple)) else [v]
        normalized: List[str] = []
        for item in items[:5]:
            if isinstance(item, str):
                text = item.strip()
            elif isinstance(item, dict):
                svc = str(item.get("service", "")).strip()
                reason = str(
                    item.get("reason")
                    or item.get("cause")
                    or item.get("hypothesis")
                    or item.get("description")
                    or ""
                ).strip()
                if svc and reason:
                    text = f"{svc}: {reason}"
                elif reason:
                    text = reason
                else:
                    text = "; ".join(f"{k}={val}" for k, val in item.items()).strip()
            else:
                text = str(item).strip()
            if text:
                normalized.append(text[:300])
        return normalized

    @field_validator("root_cause", "root_cause_service")
    def validate_non_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("Field must be a non-empty string")
        return v.strip()

    @field_validator("confidence", mode="before")
    def normalize_confidence(cls, v):
        if isinstance(v, (int, float)):
            score = float(v)
            if score >= 0.8:
                return "high"
            if score >= 0.5:
                return "medium"
            return "low"
        if isinstance(v, str):
            norm = v.strip().lower()
            if norm in ("low", "medium", "high"):
                return norm
        raise ValueError("confidence must be one of 'low', 'medium', 'high'")


DETECTIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "root_cause_service": {
            "type": "string",
            "description": "Originating root-cause service name (e.g., web, orders, store; never blame downstream caller when upstream failed)",
        },
        "root_cause": {
            "type": "string",
            "description": "Clear root-cause technical explanation grounded in observed logs and metrics",
        },
        "evidence": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "service": {"type": "string"},
                    "source": {"type": "string", "enum": ["log", "metric"]},
                    "quote_or_field": {
                        "type": "string",
                        "description": "Exact substring from recent_log_lines (if log) or exact metric field name / key=val (if metric)",
                    },
                    "why": {"type": "string"},
                },
                "required": ["service", "source", "quote_or_field", "why"],
                "additionalProperties": False,
            },
        },
        "affected_services": {
            "type": "array",
            "items": {"type": "string"},
            "description": "All impacted services including downstream fault owner and upstream symptom callers",
        },
        "confidence": {
            "type": "string",
            "enum": ["low", "medium", "high"],
        },
        "alternatives": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": [
        "root_cause_service",
        "root_cause",
        "evidence",
        "affected_services",
        "confidence",
        "alternatives",
    ],
    "additionalProperties": False,
}


def _values_match(actual: Any, claimed_raw: str) -> bool:
    claimed = claimed_raw.strip().strip("'\"")
    if str(actual).lower() == claimed.lower():
        return True
    cleaned_num = claimed.rstrip("%").strip()
    if cleaned_num.lower().endswith("ms"):
        cleaned_num = cleaned_num[:-2].strip()
    try:
        return abs(float(actual) - float(cleaned_num)) <= 0.5
    except Exception:
        return False


def _verify_single_evidence(item: EvidenceItem, metrics_payload: Dict[str, Any]) -> bool:
    services_map = metrics_payload.get("services")
    svc = item.service.strip().lower()
    q = item.quote_or_field.strip()
    if not q:
        return False

    if item.source == "log":
        if len(q) < 4:
            return False
        candidate_lines: List[str] = []
        if isinstance(services_map, dict):
            if svc in services_map and isinstance(services_map[svc], dict):
                raw_svc_logs = services_map[svc].get("recent_log_lines") or []
                candidate_lines.extend(str(ln) for ln in raw_svc_logs)
                candidate_lines.extend(sanitize_log_lines(raw_svc_logs, max_lines=50, max_line_len=500))
            top_prefix = f"[{svc}]"
            for ln in metrics_payload.get("recent_log_lines") or []:
                s_ln = str(ln)
                if s_ln.lower().startswith(top_prefix):
                    candidate_lines.append(s_ln)
                    candidate_lines.extend(sanitize_log_lines([s_ln], max_lines=10, max_line_len=500))
        else:
            flat_logs = metrics_payload.get("recent_log_lines") or metrics_payload.get("log_lines") or []
            candidate_lines.extend(str(ln) for ln in flat_logs)
            candidate_lines.extend(sanitize_log_lines(flat_logs, max_lines=50, max_line_len=500))
        return any(q in line for line in candidate_lines)

    # source == "metric"
    if isinstance(services_map, dict):
        if svc in services_map and isinstance(services_map[svc], dict):
            target_dict = services_map[svc]
        elif svc in ("overall", "system", "cluster"):
            target_dict = metrics_payload
        else:
            return False
    else:
        target_dict = metrics_payload

    for prefix in (f"services.{svc}.", f"{svc}."):
        if q.lower().startswith(prefix):
            q = q[len(prefix):].strip()

    if "=" in q or ":" in q:
        sep = "=" if "=" in q else ":"
        key_part, val_part = q.split(sep, 1)
        key_part = key_part.strip()
        if key_part not in target_dict:
            return False
        return _values_match(target_dict[key_part], val_part)

    return q in target_dict


def verify_diagnosis_evidence(diag: DetectiveDiagnosis, metrics_payload: Dict[str, Any]) -> DetectiveDiagnosis:
    """
    Code-level evidence integrity check:
    Drops any evidence quote/field not present in the snapshot;
    if zero verified evidence remains, forces confidence to 'low'.
    """
    verified: List[EvidenceItem] = []
    dropped = 0
    for item in diag.evidence:
        if _verify_single_evidence(item, metrics_payload):
            verified.append(item)
        else:
            dropped += 1

    forced_conf = diag.confidence if len(verified) > 0 else "low"
    return diag.model_copy(
        update={
            "evidence": verified,
            "confidence": forced_conf,
            "verified_evidence_count": len(verified),
            "dropped_evidence_count": dropped,
        }
    )


def analyze_incident(
    metrics_payload: Dict[str, Any],
    api_key: Optional[str] = None,
    topology: Optional[Dict[str, Any]] = None,
) -> DetectiveDiagnosis:
    """
    Analyzes telemetry snapshot using configured service dependency topology and verifies
    all returned evidence against actual snapshot logs/metrics in code.
    """
    topo = topology or get_service_topology()
    facts_only, safe_logs = split_snapshot_facts_and_logs(metrics_payload, max_lines=12, max_line_len=240)
    logs_block = format_untrusted_logs_block(safe_logs, max_lines=12, max_line_len=240)
    prompt = (
        "You are Detective Agent in Aegis AI Incident Response Swarm.\n"
        f"Configured Service Dependency Topology:\n{json.dumps(topo, indent=2)}\n\n"
        "Use the topology to separate the originating ROOT CAUSE service from upstream CALLER/SYMPTOM services:\n"
        "- For example, if 'store' stops or becomes slow, 'orders' and 'web' will report upstream timeout/502 errors, "
        "so root_cause_service is 'store' while affected_services lists all impacted services.\n"
        "- Never blame 'loadgen' as the root_cause_service unless all downstream services are healthy and only loadgen fails.\n"
        "- Every evidence entry must cite either:\n"
        "  * source='log': an EXACT substring from the sanitized log block (copied verbatim), OR\n"
        "  * source='metric': an EXACT metric field name (e.g. oom_killed, cpu_percent, network_connected, health_latency_ms, error_rate, state, image_version) "
        "or field=value directly present on that service in the structured metrics JSON.\n\n"
        f"Structured Telemetry Facts:\n{json.dumps(facts_only, indent=2)}\n\n"
        f"{logs_block}\n"
    )
    raw_diag = call_structured_llm(
        agent_name="Detective Agent",
        system_prompt=(
            "You are a specialist dependency-aware SRE Detective agent. "
            "Output strict JSON with fields: root_cause_service, root_cause, evidence (list of {service, source, quote_or_field, why}), "
            "affected_services (list), confidence (low|medium|high), alternatives (list)."
        ),
        user_prompt=prompt,
        schema_name="detective_diagnosis",
        json_schema=DETECTIVE_SCHEMA,
        model_cls=DetectiveDiagnosis,
        api_key=api_key,
    )
    return verify_diagnosis_evidence(raw_diag, metrics_payload)
