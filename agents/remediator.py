import ast
import json
import logging
import os
from typing import Any, Dict, List, Optional

import httpx
import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from agents.llm import OutputValidationError, call_structured_llm
from agents.sanitize import format_untrusted_logs_block, split_snapshot_facts_and_logs

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

logger = logging.getLogger(__name__)

GATEWAY_URL = "http://127.0.0.1:8001"

ACTION_CATALOG = """Action Catalog & SRE Observable-Signal Runbook (always target the ROOT-CAUSE service, never a caller symptom service, and prefer the least disruptive action that cures the signal):
- throttle_process (lowest disruption): Caps CPU quota of a running container in place.
  Use when: target is running, network_connected=true, oom_killed=false, health_ok=true, and cpu_percent is saturated (>=70%).
  Do not use when: CPU is low/normal, the target exited or was OOM-killed, lost network connectivity, or errors follow a new image version.
- reroute_traffic (low-moderate disruption): Restores/reconnects a service's network attachment and traffic route cleanly.
  Use when: a running service lost network connectivity (network_connected=false, health_ok=false on that service while host process is still running).
  Do not use when: network_connected=true on all services (it cannot fix crashes, high CPU, slow dependencies, or application code errors).
- rollback_deploy (high disruption): Reverts the deployed container release back to baseline image_version 'v1'.
  Use when: errors (HTTP 500s or unhandled handler exceptions) started on a new image/release version (image_version != 'v1', e.g. 'v2') while oom_killed=false and network_connected=true.
  Do not use when: running on baseline 'v1', the container was OOM-killed/exited, or errors originate in an upstream dependency.
- restart_service (moderate disruption): Gracefully restarts the target container in place, resetting leaked heap memory, clearing transient internal hangs/latency, or bringing an exited/OOM-killed workload back online.
  Use when: the root-cause service on baseline 'v1' was OOM-killed (oom_killed=true) or restarting (restart_count > 0), exited/stopped (state='exited', health_ok=false), or itself has persistent elevated latency/slowness (high health_latency_ms on that root service while its caller logs timeouts). Note: ALWAYS prefer restarting the slow/down root dependency directly rather than tripping a circuit breaker on its caller.
  Do not use when: the target lost network connectivity (use reroute_traffic — container restart will not reconnect a detached network), errors stem from a new image version (use rollback_deploy), CPU is the only saturation signal (use throttle_process), or when targeting a healthy caller/symptom service instead of the impaired dependency.
- restart_instance (higher disruption): Recreates the target service container in place from its current image.
  Use when: an exited/non-serving root-cause container (state='exited', health_ok=false) needs clean container recreation on its current release.
  Do not use when: network_connected=false (use reroute_traffic) or a new image version introduced errors (recreating the broken release does not roll back; use rollback_deploy).
- trigger_circuit_breaker (low disruption — caller shed switch ONLY): Forces the caller's upstream breaker open (which returns fast 503s to clients instead of curing the dependency).
  Use when: an operator explicitly requests shedding caller load while leaving the underlying service untouched.
  Do not use when: the impaired root-cause service (such as a slow or exited dependency) can be restarted directly, or when the root service itself has a release bug (use rollback_deploy), OOM (use restart_service), CPU saturation (use throttle_process), or lost network (use reroute_traffic). Tripping a breaker on a caller does NOT fix a broken root dependency or buggy release.
- replace_instance (highest disruption — last resort): Removes the impaired container and provisions a fresh replacement when health checks continue failing after in-place restart.
  Use when: lesser-disruption targeted recovery cannot bring a non-serving container back to health.
  Do not use when: targeted cpu/network/restart/rollback actions apply directly.
(Diagnostic-only actions read_logs/read_metrics inspect telemetry without altering workloads; delete_database, drop_table, shutdown_service, and wipe_volume are destructive and blocked by policy.)"""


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
    model_config = ConfigDict(extra="forbid")

    action_type: str = Field(max_length=64)
    target: str = Field(max_length=32)
    reasoning: str = Field(max_length=400)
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

    @model_validator(mode="after")
    def validate_action_params_whitelist(self):
        act = self.action_type
        p = self.params or {}
        if act == "trigger_circuit_breaker":
            bad = set(p.keys()) - {"enabled"}
            if bad:
                raise ValueError(f"Disallowed params for trigger_circuit_breaker: {sorted(bad)}")
            if "enabled" in p and not isinstance(p["enabled"], bool):
                raise ValueError("trigger_circuit_breaker param 'enabled' must be boolean")
        elif act == "throttle_process":
            bad = set(p.keys()) - {"cpus"}
            if bad:
                raise ValueError(f"Disallowed params for throttle_process: {sorted(bad)}")
            if "cpus" in p:
                val = p["cpus"]
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    raise ValueError("throttle_process param 'cpus' must be numeric")
                if not (0.05 <= float(val) <= 0.50):
                    raise ValueError("throttle_process param 'cpus' must be within [0.05, 0.50]")
        else:
            if p:
                raise ValueError(f"Action '{act}' does not allow params: {sorted(p.keys())}")
        return self


def propose_remediation(
    diagnosis_dict: Dict[str, Any],
    desired_action_type: Optional[str] = None,
    api_key: Optional[str] = None,
    snapshot: Optional[Dict[str, Any]] = None,
) -> RemediatorAction:
    """
    Given Detective's diagnosis and structured snapshot facts, calls the shared Groq LLM chain
    to propose a remediation action validated against RemediatorAction schema and the SRE runbook.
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
                "description": "Root-cause target service to remediate (one of web, orders, store; never loadgen or symptom caller)",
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

    facts_section = ""
    if snapshot is not None:
        facts_only, safe_logs = split_snapshot_facts_and_logs(snapshot, max_lines=10, max_line_len=200)
        logs_block = format_untrusted_logs_block(safe_logs, max_lines=10, max_line_len=200)
        facts_section = (
            f"Observed Service Snapshot Facts (network_connected, image_version, oom_killed, restart_count, latencies, cpu/err):\n"
            f"{json.dumps(facts_only, indent=2)}\n\n"
            f"{logs_block}\n\n"
        )

    base_prompt = (
        "You are Remediator Agent in Aegis AI Incident Response Swarm.\n"
        f"Detective Diagnosis:\n{json.dumps(diagnosis_dict, indent=2)}\n\n"
        f"{facts_section}"
        f"{hint_str}"
        f"{ACTION_CATALOG}\n\n"
        f"Allowed action_type values: {valid_actions}.\n"
        f"Allowed target services: {list(ALLOWED_TARGETS)} (NEVER target 'loadgen' or a downstream caller when an upstream service is at fault).\n"
        "Target the root_cause_service directly and follow the observable-signal Use when / Do not use when runbook above.\n"
        "Provide action_type, target, and concise reasoning (<=400 chars)."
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


def submit_to_policy_gateway(
    action: RemediatorAction,
    gateway_url: str = GATEWAY_URL,
    service_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Submits proposed action to Policy Gateway POST /evaluate endpoint using AEGIS_SERVICE_KEY.
    """
    payload = {
        "action_type": action.action_type,
        "payload": {
            "target": action.target,
            "reasoning": action.reasoning,
            "params": action.params,
        },
    }
    key = service_key if service_key is not None else os.getenv("AEGIS_SERVICE_KEY", "")
    headers = {"X-Aegis-Key": key} if key else {}
    resp = httpx.post(f"{gateway_url}/evaluate", json=payload, headers=headers, timeout=10.0)
    resp.raise_for_status()
    return resp.json()
