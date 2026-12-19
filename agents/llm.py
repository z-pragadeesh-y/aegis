"""Shared Groq LLM client with AEGIS_MODELS chain, rate-limit vs daily-quota handling, and model logging."""

import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Type, TypeVar

import groq
from dotenv import load_dotenv
from pydantic import BaseModel

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

logger = logging.getLogger(__name__)


class OutputValidationError(ValueError):
    """Raised when an LLM response fails JSON or Pydantic schema validation."""
    pass

DEFAULT_BASE_MODELS: List[str] = ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
T = TypeVar("T", bound=BaseModel)

_STATE_LOCK = threading.Lock()
_DAILY_EXHAUSTED_UNTIL: Dict[str, float] = {}
_DISCOVERED_QWEN_BY_KEY: Dict[str, Optional[str]] = {}
_TLS = threading.local()


def reset_llm_state() -> None:
    """Clear daily cooldowns, discovered Qwen cache, and thread-local model tracker."""
    with _STATE_LOCK:
        _DAILY_EXHAUSTED_UNTIL.clear()
        _DISCOVERED_QWEN_BY_KEY.clear()
    _TLS.last_model_used = None


def get_last_model_used() -> Optional[str]:
    """Return the model ID (or 'deterministic') recorded by the latest call on this thread."""
    return getattr(_TLS, "last_model_used", None)


def set_last_model_used(model_name: Optional[str]) -> None:
    """Record the model ID (or 'deterministic') on the current thread."""
    _TLS.last_model_used = model_name


def is_model_daily_exhausted(model_name: str, now: Optional[float] = None) -> bool:
    ts = time.time() if now is None else now
    with _STATE_LOCK:
        until = _DAILY_EXHAUSTED_UNTIL.get(model_name, 0.0)
    return until > ts


def mark_model_daily_exhausted(model_name: str, reset_seconds: float) -> float:
    until = time.time() + max(60.0, float(reset_seconds))
    with _STATE_LOCK:
        _DAILY_EXHAUSTED_UNTIL[model_name] = until
    return until


def _parse_duration_seconds(text: str) -> Optional[float]:
    if not text:
        return None
    hours = 0.0
    mins = 0.0
    secs = 0.0
    matched = False
    m_h = re.search(r"(\d+(?:\.\d+)?)\s*h", text, re.IGNORECASE)
    if m_h:
        hours = float(m_h.group(1))
        matched = True
    m_m = re.search(r"(\d+(?:\.\d+)?)\s*m(?!s)", text, re.IGNORECASE)
    if m_m:
        mins = float(m_m.group(1))
        matched = True
    m_ms = re.search(r"(\d+(?:\.\d+)?)\s*ms", text, re.IGNORECASE)
    if m_ms:
        secs += float(m_ms.group(1)) / 1000.0
        matched = True
    m_s = re.search(r"(\d+(?:\.\d+)?)\s*s", text, re.IGNORECASE)
    if m_s:
        secs += float(m_s.group(1))
        matched = True
    if not matched:
        return None
    return hours * 3600.0 + mins * 60.0 + secs


def _extract_retry_after_header(exc: Exception) -> Optional[float]:
    resp = getattr(exc, "response", None)
    if resp is None:
        return None
    headers = getattr(resp, "headers", None)
    if not headers or not hasattr(headers, "get"):
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def classify_rate_limit(exc: Exception) -> Optional[str]:
    """
    Classify an exception as 'daily' (RPD/TPD), 'rpm' (short per-minute 429), or None.
    """
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    is_429 = ("ratelimit" in name) or ("429" in msg) or ("rate_limit" in msg) or ("rate limit" in msg)
    if not is_429:
        return None

    daily_markers = ("per day", "rpd", "tpd", "requests per day", "tokens per day")
    if any(m in msg for m in daily_markers):
        return "daily"

    ra = _extract_retry_after_header(exc)
    if ra is not None and ra > 90.0:
        return "daily"

    parsed = _parse_duration_seconds(msg)
    if parsed is not None and parsed > 90.0:
        return "daily"

    return "rpm"


def _compute_rpm_wait_seconds(exc: Exception, attempt: int) -> float:
    ra = _extract_retry_after_header(exc)
    if ra is not None and 0.0 < ra <= 90.0:
        return min(ra + 0.25, 60.0)
    m = re.search(r"try again in\s+([0-9hms.\s]+)", str(exc), re.IGNORECASE)
    if m:
        parsed = _parse_duration_seconds(m.group(1))
        if parsed is not None and 0.0 < parsed <= 90.0:
            return min(parsed + 0.25, 60.0)
    schedule = [1.5, 3.0, 6.0]
    return schedule[min(attempt, len(schedule) - 1)]


def _compute_daily_reset_seconds(exc: Exception) -> float:
    ra = _extract_retry_after_header(exc)
    if ra is not None and ra > 0.0:
        return ra
    m = re.search(r"try again in\s+([0-9hms.\s]+)", str(exc), re.IGNORECASE)
    if m:
        parsed = _parse_duration_seconds(m.group(1))
        if parsed is not None and parsed > 0.0:
            return parsed
    return 3600.0


def discover_qwen_model(client: Any, api_key: str) -> Optional[str]:
    """Query Groq models endpoint once per key and return an available Qwen chat model ID if listed."""
    with _STATE_LOCK:
        if api_key in _DISCOVERED_QWEN_BY_KEY:
            return _DISCOVERED_QWEN_BY_KEY[api_key]

    found: Optional[str] = None
    try:
        listing = client.models.list()
        data = getattr(listing, "data", None) or []
        qwen_ids: List[str] = []
        for item in data:
            mid = getattr(item, "id", None)
            if not isinstance(mid, str):
                continue
            low = mid.lower()
            if "qwen" in low and "guard" not in low and "whisper" not in low and "orpheus" not in low:
                qwen_ids.append(mid)
        if qwen_ids:
            # Prefer highest version lexicographically (e.g. qwen/qwen3.8-27b over older versions)
            found = sorted(qwen_ids, reverse=True)[0]
    except Exception as exc:
        logger.debug("[LLM] Could not query Groq models endpoint for Qwen discovery: %s", exc)
        found = None

    with _STATE_LOCK:
        _DISCOVERED_QWEN_BY_KEY[api_key] = found
    return found


def resolve_model_chain(client: Any, api_key: str) -> List[str]:
    """
    Build ordered model fallback chain from AEGIS_MODELS env var, or default:
    openai/gpt-oss-20b, openai/gpt-oss-120b, plus a listed Qwen model if available.
    """
    env_models = os.getenv("AEGIS_MODELS", "").strip()
    if env_models:
        parsed = [m.strip() for m in env_models.split(",") if m.strip()]
        if parsed:
            return parsed

    chain = list(DEFAULT_BASE_MODELS)
    qwen_id = discover_qwen_model(client, api_key)
    if qwen_id and qwen_id not in chain:
        chain.append(qwen_id)
    return chain


def _strip_reasoning_and_fences(content: str) -> str:
    text = content or ""
    if "<think>" in text and "</think>" in text:
        text = text.split("</think>")[-1].strip()
    elif "</think>" in text:
        text = text.split("</think>")[-1].strip()
    if "```json" in text:
        text = text.split("```json", 1)[1].split("```", 1)[0].strip()
    elif "```" in text:
        text = text.split("```", 1)[1].split("```", 1)[0].strip()
    return text.strip()


def _backoff_sleep(seconds: float) -> None:
    """Wrapper over time.sleep so callers can intercept LLM backoff without hooking stdlib time.sleep."""
    time.sleep(seconds)


def _is_retryable_400_or_truncation(exc: Exception) -> bool:
    """Return True for Groq 400 json_validate_failed or token-truncation errors worth one retry."""
    msg = str(exc).lower()
    name = type(exc).__name__.lower()
    if "json_validate_failed" in msg or "failed to validate json" in msg:
        return True
    is_400 = ("400" in msg) or ("badrequest" in name)
    if is_400 and (
        "json" in msg
        or "max completion tokens" in msg
        or "max_completion_tokens" in msg
        or "truncat" in msg
    ):
        return True
    return False


def _should_switch_immediately(exc: Exception) -> bool:
    msg = str(exc).lower()
    name = type(exc).__name__.lower()
    return (
        "404" in msg
        or "model_not_found" in msg
        or "notfound" in name
        or "400" in msg
        or "badrequest" in name
        or "json" in msg
    )


def _execute_with_model_chain(
    agent_name: str,
    build_kwargs_fn,
    parse_fn,
    api_key: Optional[str] = None,
    max_rpm_retries: int = 2,
):
    resolved_key = api_key or os.getenv("GROQ_API_KEY")
    if not resolved_key:
        raise ValueError("GROQ_API_KEY environment variable is missing")

    client = groq.Groq(api_key=resolved_key)
    models_to_try = resolve_model_chain(client, resolved_key)
    errors: List[str] = []

    for model_name in models_to_try:
        if is_model_daily_exhausted(model_name):
            msg = f"{model_name}: skipped (daily quota exhausted until reset)"
            logger.warning("[LLM] %s %s", agent_name, msg)
            errors.append(msg)
            continue

        rpm_attempts = 0
        bad_400_attempts = 0
        other_attempts = 0
        while True:
            try:
                kwargs = build_kwargs_fn(model_name)
                completion = client.chat.completions.create(**kwargs)
                raw_content = completion.choices[0].message.content
                parsed = parse_fn(raw_content)
                answered_model = getattr(completion, "model", None) or model_name
                set_last_model_used(answered_model)
                logger.info("[LLM] agent=%s answered_model=%s", agent_name, answered_model)
                return parsed
            except OutputValidationError:
                raise
            except Exception as exc:
                rl_kind = classify_rate_limit(exc)
                if rl_kind == "daily":
                    reset_sec = _compute_daily_reset_seconds(exc)
                    mark_model_daily_exhausted(model_name, reset_sec)
                    msg = f"{model_name}: daily quota limit hit, skipping until reset ({exc})"
                    logger.warning("[LLM] %s %s", agent_name, msg)
                    errors.append(msg)
                    break

                if rl_kind == "rpm":
                    if rpm_attempts < max_rpm_retries:
                        wait_s = _compute_rpm_wait_seconds(exc, rpm_attempts)
                        logger.warning(
                            "[LLM] %s model=%s short 429 (attempt %d/%d), waiting %.2fs",
                            agent_name,
                            model_name,
                            rpm_attempts + 1,
                            max_rpm_retries,
                            wait_s,
                        )
                        _backoff_sleep(wait_s)
                        rpm_attempts += 1
                        continue
                    msg = f"{model_name}: exhausted short 429 retries ({exc})"
                    errors.append(msg)
                    break

                if _is_retryable_400_or_truncation(exc):
                    if bad_400_attempts < 1:
                        bad_400_attempts += 1
                        logger.warning(
                            "[LLM] %s model=%s retryable 400/truncation (attempt 1/1), retrying once: %s",
                            agent_name,
                            model_name,
                            exc,
                        )
                        _backoff_sleep(0.25)
                        continue
                    errors.append(f"{model_name}: {exc}")
                    break

                if _should_switch_immediately(exc):
                    errors.append(f"{model_name}: {exc}")
                    break

                if other_attempts < 1:
                    other_attempts += 1
                    _backoff_sleep(0.5)
                    continue

                errors.append(f"{model_name}: {exc}")
                break

    raise RuntimeError(
        f"{agent_name} failed — all models in chain {models_to_try} exhausted: " + " | ".join(errors)
    )


def call_structured_llm(
    agent_name: str,
    system_prompt: str,
    user_prompt: str,
    schema_name: str,
    json_schema: Dict[str, Any],
    model_cls: Type[T],
    api_key: Optional[str] = None,
) -> T:
    """Invoke Groq with structured JSON output validation across the configured model fallback chain."""

    def _build_kwargs(model_name: str) -> Dict[str, Any]:
        is_qwen = "qwen" in model_name.lower()
        sys_msg = system_prompt
        usr_msg = user_prompt
        if is_qwen:
            sys_msg = f"{system_prompt} Return ONLY a valid JSON object matching the required keys."
            usr_msg = f"{user_prompt}\nOutput ONLY a valid JSON object."
            response_format: Dict[str, Any] = {"type": "json_object"}
        else:
            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": json_schema,
                },
            }
        return {
            "model": model_name,
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": usr_msg},
            ],
            "max_tokens": 2500 if is_qwen else 1000,
            "response_format": response_format,
        }

    def _parse(raw_content: str) -> T:
        cleaned = _strip_reasoning_and_fences(raw_content)
        try:
            data = json.loads(cleaned)
            return model_cls(**data)
        except Exception as exc:
            raise OutputValidationError(f"Invalid structured output for {agent_name}: {exc}") from exc

    return _execute_with_model_chain(
        agent_name=agent_name,
        build_kwargs_fn=_build_kwargs,
        parse_fn=_parse,
        api_key=api_key,
    )


def call_text_llm(
    agent_name: str,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int = 500,
    api_key: Optional[str] = None,
) -> str:
    """Invoke Groq for plain text generation across the configured model fallback chain."""

    def _build_kwargs(model_name: str) -> Dict[str, Any]:
        is_qwen = "qwen" in model_name.lower()
        return {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": max(max_tokens, 2000) if is_qwen else max_tokens,
        }

    def _parse(raw_content: str) -> str:
        text = _strip_reasoning_and_fences(raw_content)
        if not text:
            raise ValueError("LLM returned empty completion")
        return text

    return _execute_with_model_chain(
        agent_name=agent_name,
        build_kwargs_fn=_build_kwargs,
        parse_fn=_parse,
        api_key=api_key,
    )
