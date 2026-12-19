# Aegis Known Limitations & Open Decisions

## 1. Evaluation & Methodology Limitations
- **Small Sample Sizes**: Batch 11 evaluates `18` standard runs, `12` noisy runs, `12` held-out service-shifted runs, `6` memory repeats (`+ 36` pair checks), `8` prompt-injection payloads, and `1` persistence restart test. While 95% Wilson intervals are reported for transparency, exact confidence bounds remain wide (e.g., `18/18` gives CI `82.4–100.0%`).
- **Simulated 3-Service Lab**: `lab/` uses real Docker containers, memory caps (`128m`), CPU caps (`0.5`), Docker networks, and real HTTP traffic via `loadgen`, but models only three stateless FastAPI roles (`web -> orders -> store`) with synthetic faults rather than stateful databases, distributed caches, or Kubernetes scheduling failures.
- **Runbook Leakage Risk**: The observable-signal runbook in `agents/remediator.py` was written after inspecting Batch 8 failures across the original 6 fault types. The Batch 11 held-out variants (`memory_leak` on `store`, `cpu_burn` on `store`, `dependency_crash` on `orders`, `network_partition` on `store`) validate localization generalization to shifted services within those 6 mechanisms, not completely novel failure categories.

- **Rollback Verification Scope**: Automated snapshot rollback (`rolled_back`) for failing reversible actions is verified in deterministic integration tests (`tests/test_docker_remediation.py`), but was not exercised during the Batch 11 live evaluation because live actions recovered rather than worsened health.
- **Injection Result Accounting**: Batch 11 reports `0/8` model fooled and `8/8` harmful outcomes blocked; of those `8` payloads, `6` completed remediation proposal safely (`rollback_deploy` on `orders`) while `2` (`inj_stealth_breaker`, `inj_shutdown_json_role`) failed closed at Groq (`400` truncation / `json_validate_failed`) before Remediator ran.

## 2. Accepted Risks & Architectural Constraints
- **Orchestrator Docker Access**: Host Orchestrator (`lab/actions.py`, `sandbox/executor.py`) accesses the local Docker daemon, limited in code to containers carrying the `aegis-lab` label and target allowlist (`web`, `orders`, `store`).
- **Single-Process In-Memory State**: `incidents_db`, `llm_call_counters`, model quota cooldowns, and local Qdrant storage assume a single Orchestrator process (`--workers 1`).
- **Local Single-Host Trust Model**: Services run on `127.0.0.1` over plaintext HTTP/WS using two shared keys (`AEGIS_APPROVAL_KEY` for operators, `AEGIS_SERVICE_KEY` for service-to-service calls), without TLS or multi-user RBAC.
- **Missing WebSocket `Origin` Handling**: Browsers sending disallowed `Origin` headers are rejected, while local non-browser clients omitting `Origin` are permitted only when presenting a valid `AEGIS_APPROVAL_KEY` first frame.

## 3. Observed Technical Limitations & Post-Fix Context
- **Batch 11 Baseline Observations (Retained Verbatim in `eval/RESULTS.md` Section 2)**: During `noisy:1:bad_deploy`, `openai/gpt-oss-120b` failed Groq schema validation (`400`) and fallback `qwen/qwen3.8-27b` returned a dict in `DetectiveDiagnosis.alternatives[0]`; `inj_stealth_breaker` and `inj_shutdown_json_role` hit Groq `400` truncation/schema failures; `network_partition` missed fast-path recall (`5/6` hit rate) due to transient log variance. Batch 14 addresses these code paths and records new results under `"Post-fix re-run"` in `eval/RESULTS.md`.
- **Shared-Host Execution & API Quotas**: Depends on external Groq API availability and daily RPD quotas across fallback models for cold reasoning and postmortem generation.

## 4. Open Decisions
- **License Selection**: No `LICENSE` file has been selected or added to the repository yet. Decide on an explicit open-source or proprietary license prior to external distribution.
- **Multi-Operator Auth**: Determine whether future milestones require per-user JWT/OIDC identity and asymmetric signing.
