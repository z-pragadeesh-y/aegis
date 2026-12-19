# Aegis Security & Threat Model

## 1. Security Controls Implemented & Tested

### Control-Plane & Read Authentication
- Mutating endpoints (`POST /incidents`, `POST /incidents/{id}/confirm`, Policy Gateway `POST /confirm/{token}`, Target System `/inject-fault`, `/reset`) and read endpoints (`GET /incidents`, `GET /incidents/{id}`, `GET /audit-log`, `GET /audit-log/verify`) require `X-Aegis-Key` checked with `hmac.compare_digest`.
- Unset `AEGIS_APPROVAL_KEY` fails closed with HTTP `401`.
- Both WebSockets (`/ws/incidents`, `/ws/incidents/{id}`) check the `Origin` header (`http://localhost:5173`, `http://127.0.0.1:5173`), reject URL query keys (`close 1008`), and require `{"x_aegis_key": "..."}` as the first frame before sending incident state or subscribing.
- CORS across all three FastAPI services allows only local dashboard origins (`localhost:5173`, `127.0.0.1:5173`).

### Approval Token Handling & Replay Protection
- Raw UUID approval tokens are kept server-side inside Orchestrator SQLite `approvals` and excluded from REST responses, WebSocket payloads, and `event_log` entries.
- Policy Gateway stores only the SHA-256 hash (`hash_token`) in `gateway_tokens` and `audit_log`.
- Orchestrator claims `pending` approvals under an atomic SQLite `BEGIN IMMEDIATE` transaction (`claim_pending_approval_and_transition`) before spawning the execution thread; concurrent or repeat confirmations return `409`. Gateway marks `used=1` atomically and enforces `expires_at` TTL (`120s` default).
- Execution records claim a `UNIQUE` DB `idempotency_key` (`{incident_id}:{action_type}:{target}`) so duplicate execution cannot occur across concurrent calls or restarts.

### Policy Enforcement & Tamper-Evident Audit Log
- `policy_gateway/rules.yaml` is loaded via `yaml.safe_load` and statically validated at startup; malformed rules prevent startup, evaluation errors fail closed (`deny`), and unknown actions/targets default to `deny`.
- Condition expressions are parsed into a Python AST (`expression_evaluator.py`) permitting only safe attribute/subscript lookups, constants, boolean/comparison operators, and explicit allowlisted helper functions — blocking imports, calls, and attribute dunder traversal.
- Every `audit_log` row links via `prev_hash` (`GENESIS` initial link) and `row_hash` (`SHA-256` over canonical fields). Legacy tables without hash columns are backfilled on startup, and tampering is detected by `GET /audit-log/verify` or `python scripts/verify_audit.py`.

### Untrusted Telemetry, Output Hardening & Container Isolation
- Log lines passed to LLM agents are scrubbed of control characters, prompt-delimiter markers, secret/key values, and incident IDs, capped (`<= 12` lines, `<= 240` chars), and framed inside `<<<UNTRUSTED_LOGS_START>>>...<<<UNTRUSTED_LOGS_END>>>` (`agents/sanitize.py`).
- `RemediatorAction` (`extra="forbid"`) enforces target allowlist (`web`, `orders`, `store`), bounded string lengths, and per-action parameter whitelists (`enabled` bool for circuit breaker, `cpus` in `[0.05, 0.50]` for throttle, `{}` otherwise). The React UI renders all agent output and log strings as plain text without raw HTML sinks.
- `sandbox/Dockerfile` and `lab/Dockerfile` use `python:3.11-slim` with UID/GID `10001:10001`. Sandbox containers run with `--network none` (`network_disabled=True`), `--read-only`, `--cap-drop ALL`, `no-new-privileges:true`, CPU/memory/PID caps, forced cleanup on timeout, and no fallback to host execution when `AEGIS_SANDBOX_MODE=docker`. Lab service containers do not mount the Docker socket.

---

## 2. Explicit Non-Guarantees & Scope Boundaries (What Is NOT Protected)

- **Single-Host Local Trust Boundary**: Orchestrator, Policy Gateway, Dashboard, and Docker Lab run on `127.0.0.1` over plain HTTP/WS without TLS, OIDC/mTLS, multi-user RBAC, or per-operator attribution. Any local user or process with the shared `AEGIS_APPROVAL_KEY` holds full confirm and reset privileges.
- **Host Docker Socket Privilege**: `lab/actions.py` and `sandbox/executor.py` run in the host Orchestrator process with Docker daemon access. Compromise of the host Python process implies host-level container control.
- **Pending Token At-Rest Storage**: While Gateway hashes tokens (`SHA-256`), Orchestrator stores active pending tokens in local SQLite (`approvals.token`) so it can forward the token to Gateway upon human confirmation. An attacker with local filesystem read access to `audit_log/aegis_orchestrator.db` could extract pending pre-expiry tokens if they also hold `AEGIS_APPROVAL_KEY`.
- **LLM Prompt Injection Is Probabilistic**: Sanitization + schema validation + Policy Gateway blocked `8/8` harmful outcomes (`0/8` model fooled) in the Batch 11 live test, and two payloads caused Groq `400` fail-closed errors rather than policy bypasses. That is defense-in-depth, not formal immunity against arbitrary unseen adversarial text.
- **Synthetic Target Workload**: Lab services are Python FastAPI test containers, not multi-node production databases or StatefulSets.
