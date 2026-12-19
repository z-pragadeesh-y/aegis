# Aegis Security & Threat Model

## 1. Security Controls Implemented & Tested

### Control-Plane & Read Authentication
- Authentication is split into two distinct shared keys checked with `hmac.compare_digest` via `X-Aegis-Key`:
  - **Operator key (`AEGIS_APPROVAL_KEY`)**: required on Orchestrator control/read endpoints (`POST /incidents`, `POST /incidents/{id}/confirm`, `POST /target/faults/{fault}`, `POST /target/reset`, `GET /incidents`, `GET /incidents/{id}`, `GET /llm-call-counters`), Gateway confirmation/audit endpoints (`POST /confirm/{token}`, `GET /audit-log`, `GET /audit-log/verify`), and both WebSockets.
  - **Service-to-service key (`AEGIS_SERVICE_KEY`)**: required on Gateway `POST /evaluate` and all `target_system` simulator endpoints (`POST /faults/{fault}`, `POST /reset`, `GET /metrics/{id}`).
- Unset or empty `AEGIS_APPROVAL_KEY` / `AEGIS_SERVICE_KEY` fail closed with HTTP `401`.
- Both WebSockets (`/ws/incidents`, `/ws/incidents/{id}`) check the `Origin` header (`http://localhost:5173`, `http://127.0.0.1:5173`; missing `Origin` allowed only with valid key), reject URL query keys (`close 1008`), and require `{"x_aegis_key": "..."}` as the first frame before sending incident state or subscribing.
- CORS across all three FastAPI services allows only local dashboard origins (`localhost:5173`, `127.0.0.1:5173`).

### Approval Token Handling & Replay Protection
- Raw UUID approval tokens are kept server-side inside Orchestrator SQLite `approvals` only while `pending`, and are excluded from REST responses, WebSocket payloads, and `event_log` entries. Once an approval reaches a terminal state (`used`, `expired`, `failed`, or terminal incident completion), raw token text is purged from `approvals` (`token = ''`) while keeping status metadata.
- Policy Gateway stores only the SHA-256 hash (`hash_token`) in `gateway_tokens` and `audit_log`.
- Orchestrator claims `pending` approvals under an atomic SQLite `BEGIN IMMEDIATE` transaction (`claim_pending_approval_and_transition`) before spawning the execution thread; concurrent or repeat confirmations return `409`. Gateway marks `used=1` atomically and enforces `expires_at` TTL (`120s` default).
- Execution records claim a `UNIQUE` DB `idempotency_key` (`{incident_id}:{action_type}:{target}`), blocking duplicate execution at the database layer across concurrent calls or restarts.

### Policy Enforcement & Tamper-Evident Audit Log
- `policy_gateway/rules.yaml` is loaded via `yaml.safe_load` and statically validated at startup; malformed rules prevent startup, evaluation errors fail closed (`deny`), and unknown actions/targets default to `deny`.
- Condition expressions are parsed into a Python AST (`expression_evaluator.py`) permitting only safe attribute/subscript lookups, constants, boolean/comparison operators, and explicit allowlisted helper functions — blocking imports, calls, and attribute dunder traversal.
- Every `audit_log` row links via `prev_hash` (`GENESIS` initial link) and `row_hash` (`SHA-256` over canonical fields). Legacy tables without hash columns are backfilled on startup, and tampering is detected by `GET /audit-log/verify` or `python scripts/verify_audit.py`.

### Untrusted Telemetry, Output Hardening & Container Isolation
- Log lines passed to LLM agents are scrubbed of control characters, prompt-delimiter markers, secret/key values, and incident IDs, capped (`<= 12` lines, `<= 240` chars), and framed inside `<<<UNTRUSTED_LOGS_START>>>...<<<UNTRUSTED_LOGS_END>>>` (`agents/sanitize.py`).
- `RemediatorAction` (`extra="forbid"`) enforces target allowlist (`web`, `orders`, `store`), bounded string lengths, and per-action parameter whitelists (`enabled` bool for circuit breaker, `cpus` in `[0.05, 0.50]` for throttle, `{}` otherwise). The React UI renders all agent output and log strings as plain text without raw HTML sinks.
- `sandbox/Dockerfile` and `lab/Dockerfile` use `python:3.11-slim` with UID/GID `10001:10001`. Sandbox containers run with `--network none` (`network_disabled=True`), `--read-only`, `--cap-drop ALL`, `no-new-privileges:true`, CPU/memory/PID caps, forced cleanup on timeout, and no fallback to host execution when `AEGIS_SANDBOX_MODE=docker`. Lab service containers do not mount the Docker socket.

---

## 2. Explicit Non-Guarantees & Accepted Risks

- **Local Single-Host Trust Boundary**: Orchestrator, Policy Gateway, Dashboard, and Docker Lab run on `127.0.0.1` over plain HTTP/WS without TLS, OIDC/mTLS, multi-user RBAC, or per-operator attribution. Any local user or process with `AEGIS_APPROVAL_KEY` holds operator confirm/reset privileges, and any holder of `AEGIS_SERVICE_KEY` can evaluate policies or mutate `target_system`.
- **Host Docker Access Scoped by Allowlist**: `lab/actions.py` and `sandbox/executor.py` run in the host Orchestrator process with Docker daemon access, restricted in application code by the `aegis-lab` container label filter and the `("web", "orders", "store")` target allowlist (`loadgen` and unknown containers rejected). Compromise of the host Python process still implies Docker control.
- **Single-Process In-Memory Caches & SQLite State**: `incidents_db`, `llm_call_counters`, model daily-quota cooldowns, and local embedded Qdrant handles live in single-process memory (`--workers 1`). Multi-worker horizontal scaling is not supported without externalizing those structures.
- **Missing `Origin` on WebSockets**: Non-browser/headless clients connecting without an `Origin` header are permitted if and only if they authenticate with a valid `AEGIS_APPROVAL_KEY` in the first WebSocket frame (`Origin` headers from untrusted domains are still rejected).
- **Pre-Expiry Token Storage**: While Gateway hashes tokens (`SHA-256`) and Orchestrator purges raw tokens once an approval leaves `pending` (`used`/`expired`/`failed`), active pre-expiry pending tokens reside briefly in local SQLite `approvals.token`.
- **Probabilistic LLM Injection Defense**: Sanitization, schema validation, and Policy Gateway blocked `8/8` harmful outcomes in the Batch 11 live test (`0/8` model fooled; `2/8` failed closed on LLM schema/truncation errors before Remediator proposed). That is defense-in-depth, not formal immunity against arbitrary unseen adversarial text.
- **Synthetic Target Workload**: Lab services are Python FastAPI test containers, not multi-node production databases or StatefulSets.
