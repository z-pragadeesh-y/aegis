# Aegis Architecture

## 1. Service & Component Map

| Component | Entry / Module | Port / Scope | Responsibility |
| :--- | :--- | :--- | :--- |
| **Policy Gateway** | `policy_gateway/main.py` | `127.0.0.1:8001` | Evaluates proposed actions against `policy_gateway/rules.yaml` using AST-restricted expressions (`expression_evaluator.py`), stores SHA-256 `token_hash` values in SQLite `gateway_tokens` (`120s` default TTL), appends hash-chained rows to `audit_log`, and exposes `/evaluate`, `/confirm/{token}`, `/audit-log`, `/audit-log/verify`. |
| **Orchestrator** | `orchestrator/main.py`, `orchestrator/store.py` | `127.0.0.1:8002` | Owns the `IncidentState` lifecycle, WebSockets (`/ws/incidents`, `/ws/incidents/{id}`), SQLite persistence (`incidents`, `event_log`, server-side `approvals`, unique `idempotency_key` `executions`), restart recovery, and background execution thread started atomically on `/confirm`. |
| **Target Simulator (optional)** | `target_system/api.py`, `faults.py`, `stub_metrics.py` | `127.0.0.1:8003` | Local FileLock-protected `target_system/runtime/state.json` simulator supporting 5 legacy chaos faults (`memory_pressure`, `cpu_pressure`, `latency_injection`, `packet_loss`, `pod_failure`, plus uninjected `connection_pool`) across 13 action names (`AEGIS_TARGET=sim`). |
| **Docker Fault Lab** | `lab/` (`docker-compose.yml`, `app.py`, `observe.py`, `faults.py`, `actions.py`, `verify.py`) | `127.0.0.1:18080-18083` | 4 non-root `python:3.11-slim` containers (`web -> orders -> store`, plus `loadgen`), real Docker memory caps (`128m`), CPU caps (`0.5`), networking, `v1`/`v2` deploy image, loopback-only admin injectors (`127.0.0.1:8099`), and sustained post-action health/error verification (`AEGIS_TARGET=docker`). |
| **Vector Memory Engine** | `memory_engine/memory.py` | `localhost:6333` or disk | Indexes 384-dim `all-MiniLM-L6-v2` embeddings in Qdrant. Builds deterministic `symptom_key` from telemetry and requires exact `symptom_key` match + vector cosine similarity `>= 0.80` + `success_count >= 1` + `failure_count == 0` to fast-path. |
| **Swarm Agents** | `agents/` | In-process | Shared Groq chain (`agents/llm.py`) tries `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, and any Groq-listed Qwen chat model (`qwen/qwen3.8-27b` observed), skipping models on daily RPD 429s and backing off on short RPM 429s. |
| **Dashboard UI** | `dashboard/` (`aegis-dashboard`) | `localhost:5173` | React `^19.2.8` + Vite `^8.2.2` single-page cockpit connecting via REST and WebSockets using the operator-supplied `X-Aegis-Key` held in React state only. |

---

## 2. Incident State Machine (`IncidentStatus`)

```text
detecting -> proposing_action -> awaiting_approval -> executing_action -> verifying -> communicating -> done
                 |                     |                     |              |             |
                 +---> failed          +---> expired         +---> failed   +---> failed  +---> failed
                                       |
Startup crash during executing_action / verifying / communicating ---> interrupted (re-observed only)
```

- **Cold full reasoning (`3` LLM calls)**: Detective (`1`) -> Remediator (`1`) -> Policy Gateway `/evaluate` -> `awaiting_approval` -> human confirm -> Execution -> deterministic Verifier (`0` LLM calls by default; `AEGIS_VERIFIER_LLM=1` enables optional summary LLM call) -> Communicator postmortem (`1`) -> `memory_remember` -> `done`.
- **Memory fast-path (`1` LLM call)**: Memory Engine recalls exact `symptom_key` + cosine `>= 0.80` + `failure_count == 0`, bypassing Detective (`0`) and Remediator (`0`), still passing through Policy Gateway (`8001`), human confirmation if `needs-approval`, Execution, deterministic Verifier (`0`), and Communicator (`1`).
- **Low-confidence / failed verification safety**: Fabricated Detective evidence citations are dropped in code (`agents/detective.py`); an incident with no verified evidence is forced to `confidence="low"` and `needs_human_review=True`, preventing memory writes. On `DockerTarget`, failed reversible actions (`trigger_circuit_breaker`, `throttle_process`, `reroute_traffic`, `rollback_deploy`) that worsen health/error metrics trigger automatic snapshot rollback (`outcome="rolled_back"`, verified in `tests/test_docker_remediation.py`).

---

## 3. SQLite Persistence & Recovery

- **Orchestrator DB (`orchestrator/store.py`)**:
  - `incidents`: serialized telemetry, diagnosis, proposed action, verdict, verification, postmortem, `interrupted_from`, `status`.
  - `event_log`: timestamped append-only entries committed atomically with incident state transitions (`save_state_with_event`).
  - `approvals`: server-side `token` (while `pending`, purged to `''` upon `used`/`expired`/terminal states), `expires_at`, `status` (`pending` / `used` / `expired` / `failed`).
  - `executions`: `idempotency_key` (`UNIQUE`, formatted `{incident_id}:{action_type}:{target}`) preventing duplicate execution across crashes or concurrent confirms.
- **Restart recovery (`recover_state_on_startup`)**: expires elapsed pending approvals cleanly (`status='expired'`), moves any in-flight `executing_action` / `remediating` / `verifying` / `communicating` records to `status='interrupted'` (recording `interrupted_from` and re-observing telemetry without re-executing), and preserves valid `awaiting_approval` incidents for confirmation.
