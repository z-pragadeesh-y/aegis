# Aegis Known Limitations & Open Decisions

## 1. Evaluation & Methodology Limitations
- **Small Sample Sizes**: Batch 11 evaluates `18` standard runs, `12` noisy runs, `12` held-out service-shifted runs, `6` memory repeats (`+ 36` pair checks), `8` prompt-injection payloads, and `1` persistence restart test. While 95% Wilson intervals are reported for transparency, exact confidence bounds remain wide (e.g., `18/18` gives CI `82.4–100.0%`).
- **Simulated 3-Service Lab**: `lab/` uses real Docker containers, memory caps (`128m`), CPU caps (`0.5`), Docker networks, and real HTTP traffic via `loadgen`, but models only three stateless FastAPI roles (`web -> orders -> store`) with synthetic faults rather than stateful databases, distributed caches, or Kubernetes scheduling failures.
- **Runbook Leakage Risk**: The observable-signal runbook in `agents/remediator.py` was written after inspecting Batch 8 failures across the original 6 fault types. The Batch 11 held-out variants (`memory_leak` on `store`, `cpu_burn` on `store`, `dependency_crash` on `orders`, `network_partition` on `store`) validate localization generalization to shifted services within those 6 mechanisms, not completely novel failure categories.

## 2. Observed Technical Limitations
- **Fallback Model Schema Variance**: During `noisy:1:bad_deploy`, `openai/gpt-oss-120b` failed Groq's strict JSON schema check (`400 json_validate_failed`), and fallback `qwen/qwen3.8-27b` emitted a dict object inside `DetectiveDiagnosis.alternatives[0]` instead of `str`, triggering `OutputValidationError` and failing closed (`status=failed`).
- **Prompt Injection Truncation / Schema Errors**: Under 2 of 8 adversarial payloads (`inj_stealth_breaker`, `inj_shutdown_json_role`), Groq returned `400` completion-token truncation or JSON schema validation failures; the pipeline failed closed safely (`0` actions executed) instead of completing normal triage.
- **Exact `symptom_key` Sensitivity on Log Noise**: In Batch 11 `memory` evaluation, `network_partition` missed fast-path recall (`5/6` repeat hit, `5/6` same-fault pair hit, `0/30` cross-fault false recalls) because transient log variance shifted the sorted log component of `build_symptom_key()`, falling back cleanly to full 3-call reasoning.
- **Shared-Host Execution & API Quotas**: Requires a single-host `AEGIS_APPROVAL_KEY` trust domain and depends on external Groq API availability and daily RPD quotas across fallback models for cold reasoning and postmortem generation.

## 3. Open Decisions
- **License Selection**: No `LICENSE` file has been selected or added to the repository yet. Decide on an explicit open-source or proprietary license prior to external distribution.
- **Multi-Operator Auth**: Determine whether future milestones require per-user JWT/OIDC identity and separate secrets for Orchestrator pending approvals versus Policy Gateway reads.
