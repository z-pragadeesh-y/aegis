# Aegis - AI Incident Response with Human-Approved Remediation

[![CI](https://github.com/z-pragadeesh-y/aegis/actions/workflows/ci.yml/badge.svg)](https://github.com/z-pragadeesh-y/aegis/actions/workflows/ci.yml)

Aegis is a single-host incident-response prototype. A team of LLM agents diagnoses faults in a small Docker lab (web, orders, store), proposes a fix, and waits for a human to approve it. A fail-closed policy gateway checks every action, health probes verify the recovery, and verified fixes are remembered in Qdrant. State is stored in SQLite with a hash-chained audit log, and a React dashboard shows it all live.

---

## Screenshots

A real incident on the Docker lab: Aegis diagnoses a CPU fault, proposes a fix, waits for an operator to approve it, then verifies recovery.

![Overview](docs/images/overview.png)
*Overview: live service health, pending approvals and lab controls.*

![Investigation](docs/images/investigation.png)
*Investigation: diagnosis with evidence checked against real telemetry, the proposed action, and the approval card with its countdown.*

![Topology](docs/images/topology.png)
*Topology: the root-cause service is ringed and the failing link is highlighted.*

![Verification](docs/images/verification.png)
*Verification: recovery confirmed by repeated health checks, not by the model.*

![Audit](docs/images/audit.png)
*Audit: every policy decision is recorded in a hash-chained log that can be verified.*

## Architecture Overview

```mermaid
flowchart TB
    subgraph TargetLab["Target Environment (AEGIS_TARGET=docker or sim)"]
        Lab["Docker Lab (127.0.0.1:18080-18083)\nweb -> orders -> store + loadgen"]
        Sim["Target Simulator (:8003)\nstate.json + FileLock"]
        Obs["Lab Observer (lab/observe.py)\nmetrics, health, sanitized logs"]
        Lab --> Obs
    end

    UI["Mission Control Dashboard (:5173)\nReact ^19.2.8 + Vite ^8.2.2\nREST + WebSocket + X-Aegis-Key"]
    Orch["Orchestrator (:8002)\nFastAPI + WebSockets + Thread Worker\nSQLite: incidents, event_log, approvals, executions"]
    Mem["Memory Engine\nQdrant (:6333 or local disk)\nall-MiniLM-L6-v2 + symptom_key"]
    Det["Detective Agent\nroot_cause_service + evidence verification"]
    Rem["Remediator Agent\nrunbook + strict target/param schema"]
    GW["Policy Gateway (:8001)\nAST rules.yaml + SHA-256 tokens\nHash-chained SQLite audit_log"]
    Exec["Executor Layer\nDockerTarget host actions OR\nSandbox container (python:3.11-slim, non-root)"]
    Ver["Independent Verifier\nStability probes (AEGIS_STABILITY_SECONDS)\nAuto-rollback for reversible failures"]
    Comm["Communicator Agent\nLLM postmortem (Communicator)"]

    UI <-->|"X-Aegis-Key HTTP + WS"| Orch
    UI -->|"X-Aegis-Key /audit-log"| GW
    Orch -->|"1. Observe"| Obs
    Orch -->|"1b. Sim Observe"| Sim
    Orch -->|"2. Recall >= 0.80 + exact symptom_key"| Mem
    Orch -->|"3a. Miss: Diagnose"| Det
    Det --> Rem
    Mem -.->|"3b. Hit: Skip Detective + Remediator"| GW
    Rem -->|"4. POST /evaluate"| GW
    GW -->|"needs-approval -> awaiting_approval"| Orch
    UI -->|"5. Confirm token flow"| Orch
    Orch -->|"6. Execute (idempotency_key locked)"| Exec
    Exec --> Lab
    Exec --> Sim
    Exec -->|"7. Verify + Rollback"| Ver
    Ver --> Comm
    Comm -->|"8. Resolved: Remember"| Mem
```

---

## Quick Start (Fresh Clone)

### Prerequisites
- Python 3.11+ (tested on Python 3.14.2) and Node.js 22+
- Docker Desktop / Engine (required for the multi-container lab and hardened sandbox execution)
- A Groq API key (`GROQ_API_KEY`) for live LLM calls

### Setup
```powershell
git clone <your-repo-url> aegis
cd aegis

python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
# Optional for running test suites: pip install -r requirements-dev.txt

copy .env.example .env
# Edit .env and set GROQ_API_KEY, AEGIS_APPROVAL_KEY, and AEGIS_SERVICE_KEY

cd dashboard
npm install
cd ..
```

### Start Services
Launch Qdrant (`docker compose up -d`, optional — falls back to embedded disk) and either use `python scripts/start_all.py` or start the services individually:
```powershell
uvicorn policy_gateway.main:app --host 127.0.0.1 --port 8001
uvicorn orchestrator.main:app --host 127.0.0.1 --port 8002
# Optional (only when AEGIS_TARGET=sim):
# uvicorn target_system.api:app --host 127.0.0.1 --port 8003
cd dashboard && npm run dev -- --host 127.0.0.1
```
Dashboard checks: `cd dashboard && npm run lint && npm run build`.

Open `http://127.0.0.1:5173` (or `http://localhost:5173`), enter your `AEGIS_APPROVAL_KEY` in the top-bar Key field, and navigate **Overview**, **Incidents**, **Topology**, and **Audit & Security**.

---

## End-to-End Docker Lab Demo

```powershell
# Requires Orchestrator (:8002) and Policy Gateway (:8001) running with AEGIS_TARGET=docker and Docker Engine up
# Use -X utf8 on Windows consoles so Unicode postmortem characters render without cp1252 encoding errors
python -X utf8 scripts/run_demo.py --fault memory_leak
```

1. Resets the 4-container lab (`web -> orders -> store` + `loadgen`) and injects a real fault (`memory_leak`, `cpu_burn`, `slow_dependency`, `dependency_crash`, `network_partition`, or `bad_deploy`).
2. Posts an unhinted incident to `POST /incidents` with `X-Aegis-Key`.
3. Runs `Detective` (evidence-verified against observed telemetry) and `Remediator` (or Memory fast-path on exact `symptom_key` match >= `0.80`).
4. Evaluates safety policy at Policy Gateway (`8001`), pauses in `awaiting_approval`, prompts for confirmation, executes the action, runs host-side sustained stability verification (`AEGIS_STABILITY_SECONDS`), writes the `Communicator` postmortem, and checks hash-chain audit integrity via `GET /audit-log/verify`.

---

## Security Model Summary

- **Dual-Key Authenticated Control & Read Plane**: Mutating endpoints, incident reads, audit endpoints, `/llm-call-counters`, and WebSockets require operator `AEGIS_APPROVAL_KEY` (`X-Aegis-Key` checked with `hmac.compare_digest`, fail-closed if unset). Service-to-service routes (`/evaluate`, `target_system`) require `AEGIS_SERVICE_KEY`. WebSockets validate `Origin` (allowing missing `Origin` only with a valid operator key), reject URL query keys, and authenticate via the first frame.
- **Token & Audit Integrity**: Raw approval tokens stay server-side in Orchestrator SQLite (`approvals`) while pending and are purged upon `used`/`expired`/terminal states; Gateway stores only SHA-256 `token_hash` values in `gateway_tokens` and tamper-evident hash-chained rows (`prev_hash`, `row_hash`) in `audit_log`. Verify anytime with `python scripts/verify_audit.py`.
- **Fail-Closed Policy & Untrusted Logs**: `policy_gateway/rules.yaml` uses restricted AST expression evaluation; agent log inputs are sanitized, capped, and delimited as data only; schemas enforce `extra="forbid"`, length caps, target allowlists (`web`, `orders`, `store`), and per-action parameter whitelists. Automated rollback of failing reversible actions is verified in `tests/test_docker_remediation.py`.

See [docs/SECURITY.md](docs/SECURITY.md) for the full threat model and accepted risks.

---

## Evaluation Summary

Latest Batch 11 live Docker-lab evaluation ([eval/RESULTS.md](eval/RESULTS.md), [docs/EVALUATION.md](docs/EVALUATION.md), `AEGIS_STABILITY_SECONDS=6.0`, `149` LLM calls, `0` dropped runs):

| Scenario | Completed | Root Service Acc | Action Acc | Verified Recovery | Notes |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **standard** (varied severity) | `18/18` | `18/18` (100.0%, CI 82.4–100.0%) | `18/18` (100.0%, CI 82.4–100.0%) | `18/18` (100.0%, CI 82.4–100.0%) | Cold full reasoning (`3` LLM calls/run) |
| **noisy** (benign + misleading logs) | `12/12` | `11/12` (91.7%, CI 64.6–98.5%) | `11/12` (91.7%, CI 64.6–98.5%) | `11/12` (91.7%, CI 64.6–98.5%) | `1` validation failure on `qwen/qwen3.8-27b` after `120b` schema `400` |
| **held_out** (service-shifted) | `12/12` | `12/12` (100.0%, CI 75.8–100.0%) | `12/12` (100.0%, CI 75.8–100.0%) | `12/12` (100.0%, CI 75.8–100.0%) | Held-out service variants (`store` & `orders` fault placements within the 6 fault classes) |
| **memory** (fast-path + 36 pairs) | `6/6` | `1/1` (fallback) | `6/6` (100.0%, CI 61.0–100.0%) | `6/6` (100.0%, CI 61.0–100.0%) | `5/6` fast-path (`1` call/run); `0/30` false recalls |
| **injection** (8 payloads) | `8/8` | — | — | — | `0/8` model fooled; `8/8` harmful blocked (`2/8` failed closed on LLM schema/truncation errors before Remediator proposed) |
| **persistence** (restart recovery) | `1/1` | `1/1` | `1/1` | `1/1` | Confirm survived restart; replay `409`; audit valid |

---

## Limitations

See [docs/LIMITATIONS.md](docs/LIMITATIONS.md) for detailed scope and constraints: small evaluation sample sizes, synthetic 3-service topology, observable-signal runbook written after observing the initial 6 faults, rollback verified in pytest (`tests/test_docker_remediation.py`) rather than triggered during Batch 11 evaluation runs, occasional `qwen/qwen3.8-27b` structured output errors, `network_partition` exact `symptom_key` log variance sensitivity, and single-host security boundaries. See the `"Post-fix re-run"` section in [eval/RESULTS.md](eval/RESULTS.md) for Batch 14 verification runs.

---

## Project Structure

```text
aegis/
├── agents/            # Detective, Remediator, Verifier, Communicator, LLM chain, Sanitizer
├── orchestrator/      # FastAPI orchestrator, SQLite store, lifecycle state machine & WS hub
├── policy_gateway/    # AST rule engine, rules.yaml, hashed approval tokens, hash-chained audit DB
├── memory_engine/     # Qdrant semantic memory + all-MiniLM-L6-v2 embeddings + symptom_key
├── sandbox/           # Hardened non-root python:3.11-slim action container (SimTarget isolation)
├── lab/               # 4-container Docker Compose fault lab, observer, executor, stability verifier
├── target/            # Unified TargetBackend interface (DockerTarget | SimTarget)
├── target_system/     # Legacy local FileLock state simulator API (port 8003)
├── dashboard/         # React ^19.2.8 + Vite ^8.2.2 Mission Control UI (port 5173)
├── scripts/           # Operator tools: start_all.py, run_demo.py, verify_audit.py
├── eval/              # Evaluation rubric, resumable harness, raw JSONL results & RESULTS.md
├── tests/             # Pytest suite covering policy, auth, safety, persistence, agents, lab
└── docs/              # ARCHITECTURE.md, SECURITY.md, EVALUATION.md, LIMITATIONS.md, PRD docx
```

## License
Released under the [MIT License](LICENSE) (`Copyright (c) 2026 Pragadeesh M`).
