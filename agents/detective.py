import json
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field, field_validator

from agents.llm import call_structured_llm


class DetectiveDiagnosis(BaseModel):
    root_cause: str
    confidence: float = Field(ge=0.0, le=1.0)

    @field_validator("root_cause")
    def validate_root_cause(cls, v):
        if not v or not v.strip():
            raise ValueError("root_cause must be a non-empty string")
        return v.strip()


DETECTIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "root_cause": {
            "type": "string",
            "description": "Hypothesized root cause of the incident based on logs and metrics",
        },
        "confidence": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
            "description": "Confidence score between 0.0 and 1.0",
        },
    },
    "required": ["root_cause", "confidence"],
    "additionalProperties": False,
}


def analyze_incident(metrics_payload: Dict[str, Any], api_key: Optional[str] = None) -> DetectiveDiagnosis:
    """
    Analyzes metrics and logs using the shared Groq LLM chain to diagnose root cause.
    """
    prompt = (
        "You are Detective Agent in Aegis AI Incident Response Swarm.\n"
        "Analyze the following telemetry/metrics payload and identify the root cause.\n\n"
        f"Telemetry Payload:\n{json.dumps(metrics_payload, indent=2)}\n\n"
        "Provide root_cause and confidence (0.0 to 1.0)."
    )
    return call_structured_llm(
        agent_name="Detective Agent",
        system_prompt=(
            "You are a specialist SRE Detective agent. "
            "Output JSON matching the schema with fields: root_cause (string), confidence (number 0.0 to 1.0)."
        ),
        user_prompt=prompt,
        schema_name="detective_diagnosis",
        json_schema=DETECTIVE_SCHEMA,
        model_cls=DetectiveDiagnosis,
        api_key=api_key,
    )
