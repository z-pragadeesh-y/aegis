import json
import os
from typing import Any, Dict, Optional

import groq  # preserved so tests patching agents.verifier.groq.Groq affect shared helper
from pydantic import BaseModel, ConfigDict, Field, field_validator

from agents.llm import call_structured_llm, set_last_model_used
from agents.sanitize import format_untrusted_logs_block, split_snapshot_facts_and_logs


class VerifierResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolved: bool
    summary: str = Field(max_length=500)
    confidence: float = Field(ge=0.0, le=1.0)

    @field_validator("summary")
    def validate_summary(cls, v):
        if not v or not v.strip():
            raise ValueError("summary must be a non-empty string")
        return v.strip()


VERIFIER_SCHEMA = {
    "type": "object",
    "properties": {
        "resolved": {
            "type": "boolean",
            "description": "Whether the remediation action resolved the incident",
        },
        "summary": {
            "type": "string",
            "description": "Brief human-readable explanation of the verification outcome",
        },
        "confidence": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
            "description": "Confidence score between 0.0 and 1.0",
        },
    },
    "required": ["resolved", "summary", "confidence"],
    "additionalProperties": False,
}


def is_verifier_llm_enabled() -> bool:
    """Return True only when AEGIS_VERIFIER_LLM=1 enables LLM explanation generation."""
    return os.getenv("AEGIS_VERIFIER_LLM", "0").strip() == "1"


def verify_remediation(
    action_type: str,
    before_metrics: Dict[str, Any],
    after_metrics: Dict[str, Any],
    api_key: Optional[str] = None,
) -> VerifierResult:
    """
    Deterministically computes resolved=(after status == 'healthy').
    LLM explanation call is off by default and enabled only when AEGIS_VERIFIER_LLM=1.
    """
    after_status = str(after_metrics.get("status", "")).strip().lower()
    det_resolved = after_status == "healthy"

    if not is_verifier_llm_enabled():
        set_last_model_used("deterministic")
        if det_resolved:
            summary = (
                f"Deterministic verification passed: '{action_type}' restored status='healthy' "
                f"(cpu={after_metrics.get('cpu_percent')}%, err={after_metrics.get('error_rate')})."
            )
        else:
            summary = (
                f"Deterministic verification failed: after '{action_type}', "
                f"status is '{after_status}' (not 'healthy')."
            )
        return VerifierResult(resolved=det_resolved, summary=summary, confidence=1.0)

    before_facts, before_logs = split_snapshot_facts_and_logs(before_metrics, max_lines=6, max_line_len=180)
    after_facts, after_logs = split_snapshot_facts_and_logs(after_metrics, max_lines=6, max_line_len=180)
    logs_block = format_untrusted_logs_block(before_logs + after_logs, max_lines=10, max_line_len=180)

    prompt = (
        "You are Verifier Agent in Aegis AI Incident Response Swarm.\n"
        f"Executed Action: '{action_type}'\n"
        f"Before Metrics:\n{json.dumps(before_facts, indent=2)}\n\n"
        f"After Metrics:\n{json.dumps(after_facts, indent=2)}\n\n"
        f"{logs_block}\n\n"
        "Determine if the incident is resolved. Output JSON matching the schema."
    )

    llm_res = call_structured_llm(
        agent_name="Verifier Agent",
        system_prompt=(
            "You are an SRE Verifier agent. "
            "Output JSON with fields: resolved (boolean), summary (string), confidence (number 0.0 to 1.0)."
        ),
        user_prompt=prompt,
        schema_name="verifier_result",
        json_schema=VERIFIER_SCHEMA,
        model_cls=VerifierResult,
        api_key=api_key,
    )

    if llm_res.resolved != det_resolved:
        override_summary = (
            f"{llm_res.summary} [OVERRIDE] Deterministic check set resolved={det_resolved} "
            f"because after status is '{after_status}'"
        )
        return VerifierResult(
            resolved=det_resolved,
            summary=override_summary,
            confidence=min(llm_res.confidence, 0.5) if not det_resolved else llm_res.confidence,
        )

    return llm_res
