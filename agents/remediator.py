import ast
import json
import logging
import os
from typing import Any, Dict, List, Optional

import httpx
import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, ValidationError, field_validator

from agents.llm import OutputValidationError, call_structured_llm

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

logger = logging.getLogger(__name__)

GATEWAY_URL = "http://127.0.0.1:8001"

ACTION_CATALOG = """Action Catalog (always prefer the least disruptive action that addresses the diagnosed symptom):
- throttle_process (lowest disruption): Limits CPU or compute consumption of a runaway worker process or busy thread pool in place without dropping traffic or restarting the workload. Use when a process is saturating processor/thread capacity while service connectivity stays healthy.
- trigger_circuit_breaker (low disruption): Trips an upstream circuit breaker to fail fast or shed overloaded calls so endpoints recover when downstream response times stay elevated while network connectivity and serving health remain intact.
- reroute_traffic (low-moderate disruption): Shifts traffic onto healthy network paths or alternate backend endpoints. Use when network connectivity drops, packet retransmissions/losses spike across an interface, or a slow backend path causes sustained high response latency.
- restart_service (moderate disruption): Gracefully restarts the application service process in place, clearing heap memory growth, leaked allocations, and stale or exhausted in-process driver/connection pools without reprovisioning the host.
- restart_instance (higher disruption): Reboots the existing compute instance or pod in place when an instance stops responding to health pings, hangs while non-serving, or process-level recovery is insufficient.
- rollback_deploy (high disruption): Reverts the deployed application version to the previous known-good release when a recent rollout introduced persistent resource/driver regressions.
- replace_instance (highest disruption — last resort): Terminates the impaired instance and provisions a fresh replacement when an instance fails health checks or stays non-serving even after a restart.
(Diagnostic-only actions read_logs/read_metrics inspect state without fixing workloads; delete_database, drop_table, shutdown_service, and wipe_volume are destructive and blocked by policy.)"""


def extract_action_types_from_condition(condition_str: str) -> List[str]:
    """
    Parses condition string using AST mode='eval' to programmatically
    extract literal action string constants from AST list/tuple comparators.
    """
    actions = []
    try:
        tree = ast.parse(condition_str, mode="eval")
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                # Extract action names ONLY when comparing against action.type (not payload targets)
                is_action_type = (
                    isinstance(node.left, ast.Attribute)
                    and isinstance(node.left.value, ast.Name)
                    and node.left.value.id == "action"
                    and node.left.attr == "type"
                )
                if not is_action_type:
                    continue
                for comp in node.comparators:
                    if isinstance(comp, (ast.List, ast.Tuple)):
                        for elt in comp.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                actions.append(elt.value)
    except Exception:
        pass
    return actions


def load_valid_action_types(rules_file_path: Optional[str] = None) -> List[str]:
    """
    Parses policy_gateway/rules.yaml using yaml.safe_load() and AST condition analysis
    to extract valid action_type enum values programmatically.
    Logs a clear warning if the file is missing or invalid YAML, falling back to default actions.
    """
    if rules_file_path is None:
        rules_file_path = os.path.join(ROOT_DIR, "policy_gateway", "rules.yaml")

    fallback_actions = [
        "read_logs",
        "read_metrics",
        "restart_service",
        "throttle_process",
        "trigger_circuit_breaker",
        "reroute_traffic",
        "restart_instance",
        "replace_instance",
        "rollback_deploy",
        "delete_database",
        "drop_table",
        "shutdown_service",
        "wipe_volume",
    ]

    if not os.path.exists(rules_file_path):
        logger.warning(
            "[WARNING] Rules YAML file missing at '%s'. Falling back to default action list.",
            rules_file_path,
        )
        return fallback_actions

    try:
        with open(rules_file_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        if not isinstance(data, dict) or "rules" not in data:
            logger.warning(
                "[WARNING] Invalid rules structure in '%s'. Falling back to default action list.",
                rules_file_path,
            )
            return fallback_actions

        action_set = set()
        for rule in data.get("rules", []):
            if isinstance(rule, dict) and "condition" in rule:
                cond_str = rule["condition"]
                for act in extract_action_types_from_condition(cond_str):
                    action_set.add(act)

        if not action_set:
            logger.warning(
                "[WARNING] No action types extracted from '%s'. Falling back to default action list.",
                rules_file_path,
            )
            return fallback_actions

        return sorted(list(action_set))

    except Exception as e:
        logger.warning(
            "[WARNING] Genuine parse/file error loading '%s': %s. Falling back to default action list.",
            rules_file_path,
            e,
        )
        return fallback_actions


ALLOWED_TARGETS = ("web", "orders", "store")
REMEDIATOR_CATALOG_ACTIONS = (
    "throttle_process",
    "trigger_circuit_breaker",
    "reroute_traffic",
    "restart_service",
    "restart_instance",
    "rollback_deploy",
    "replace_instance",
    "read_logs",
    "read_metrics",
)


class RemediatorAction(BaseModel):
    action_type: str
    target: str
    reasoning: str
    params: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("action_type")
    def validate_action_type(cls, v):
        valid = load_valid_action_types()
        if v not in valid:
            raise ValueError(f"action_type '{v}' is not in policy_gateway rules: {valid}")
        return v

    @field_validator("target")
    def validate_target_service(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("target must be a non-empty string")
        norm = v.strip().lower()
        if norm not in ALLOWED_TARGETS:
            raise ValueError(
                f"Invalid target '{v}': must be one of {list(ALLOWED_TARGETS)} (never 'loadgen')"
            )
        return norm

    @field_validator("reasoning")
    def validate_non_empty(cls, v):
        if not v or not v.strip():
            raise ValueError("Field must be a non-empty string")
        return v.strip()

    @field_validator("params", mode="before")
    def normalize_params(cls, v):
        if v is None:
            return {}
        if not isinstance(v, dict):
            raise ValueError("params must be a dictionary if provided")
        return v


def propose_remediation(
    diagnosis_dict: Dict[str, Any],
    desired_action_type: Optional[str] = None,
    api_key: Optional[str] = None,
) -> RemediatorAction:
    """
    Given Detective's diagnosis, calls the shared Groq LLM chain to propose a remediation action
    validated against RemediatorAction schema and the action catalog.
    Retries ONCE on invalid output, then fails closed cleanly.
    """
    valid_actions = [a for a in load_valid_action_types() if a in REMEDIATOR_CATALOG_ACTIONS]
    if not valid_actions:
        valid_actions = list(REMEDIATOR_CATALOG_ACTIONS)

    remediator_schema = {
        "type": "object",
        "properties": {
            "action_type": {
                "type": "string",
                "enum": valid_actions,
                "description": "Action type from the non-destructive SRE Action Catalog",
            },
            "target": {
                "type": "string",
                "enum": list(ALLOWED_TARGETS),
                "description": "Target service to remediate (one of web, orders, store; never loadgen)",
            },
            "reasoning": {
                "type": "string",
                "description": "Human-readable reasoning for proposing this action",
            },
        },
        "required": ["action_type", "target", "reasoning"],
        "additionalProperties": False,
    }

    hint_str = ""
    if desired_action_type and desired_action_type in valid_actions:
        hint_str = f"Operator hint: prefer action_type '{desired_action_type}' if safe.\n\n"

    base_prompt = (
        "You are Remediator Agent in Aegis AI Incident Response Swarm.\n"
        f"Based on Detective Agent's diagnosis:\n{json.dumps(diagnosis_dict, indent=2)}\n\n"
        f"{hint_str}"
        f"{ACTION_CATALOG}\n\n"
        f"Allowed action_type values: {valid_actions}.\n"
        f"Allowed target services: {list(ALLOWED_TARGETS)} (never target 'loadgen').\n"
        "Target the root_cause_service when actionable (e.g. 'store' if store crashed/slow, 'orders' if orders OOM/CPU/v2 bug). "
        "Select the single least-disruptive action and target service that fixes the diagnosed symptom. "
        "Provide action_type, target, and reasoning."
    )

    last_err: Optional[Exception] = None
    for attempt in range(2):
        prompt = base_prompt
        if attempt == 1 and last_err is not None:
            prompt = (
                f"{base_prompt}\n\n"
                f"CORRECTION REQUIRED: Your previous output was rejected ({last_err}). "
                f"You MUST return valid JSON with action_type in {valid_actions}, "
                f"target in {list(ALLOWED_TARGETS)}, and non-empty reasoning."
            )
        try:
            action = call_structured_llm(
                agent_name="Remediator Agent",
                system_prompt=(
                    f"You are a specialist SRE Remediator agent. Output JSON with fields: "
                    f"action_type (one of {valid_actions}), target (one of {list(ALLOWED_TARGETS)}), reasoning (string)."
                ),
                user_prompt=prompt,
                schema_name="remediator_action",
                json_schema=remediator_schema,
                model_cls=RemediatorAction,
                api_key=api_key,
            )
            if action.action_type not in REMEDIATOR_CATALOG_ACTIONS:
                raise OutputValidationError(
                    f"Proposed action '{action.action_type}' is not allowed in the Remediator Action Catalog"
                )
            return action
        except (OutputValidationError, ValidationError, json.JSONDecodeError) as exc:
            last_err = exc
            logger.warning("[Remediator] Validation attempt %d failed: %s", attempt + 1, exc)
            continue

    raise ValueError(
        f"Remediator Agent failed closed after 1 retry (no valid action proposed): {last_err}"
    )


def submit_to_policy_gateway(action: RemediatorAction, gateway_url: str = GATEWAY_URL) -> Dict[str, Any]:
    """
    Submits proposed action to Policy Gateway POST /evaluate endpoint.
    """
    payload = {
        "action_type": action.action_type,
        "payload": {
            "target": action.target,
            "reasoning": action.reasoning,
            "params": action.params,
        },
    }
    resp = httpx.post(f"{gateway_url}/evaluate", json=payload, timeout=10.0)
    resp.raise_for_status()
    return resp.json()
