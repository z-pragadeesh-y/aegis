# Aegis Live Evaluation Results

## Method
Ran `eval/run_eval.py` against live orchestrator, policy gateway, memory engine, and real Groq APIs (`desired_action_type` omitted, unique neutral IDs `eval-<split>-<idx>-<hex>`, fixed neutral description) with real hardened Docker (`aegis-sandbox:latest`, Docker `29.6.1`) and isolated temp SQLite/state/in-memory Qdrant (`recall` threshold `0.80`). Embedding model `all-MiniLM-L6-v2` warmed once before timed runs (`10.0s`). Machine times (`POST->awaiting`, `confirm->done`) exclude human wait and backoff sleeps (`0.0s` excluded; all `429` hits were daily `RPD` caps routed straight to fallback). No prompt, threshold, or app code was modified; zero runs were dropped (`eval/results.json`).

## Summary Results (`x/y`)
| Split | Runs | Action Correct | Diagnosis Correct | Verified Resolved | Recall Hits | False Recalls | LLM Calls (D/R/V/C) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Cold Path (1a)** | 30 | `18/30` (60.0%) | `30/30` (100.0%) | `18/30` (60.0%) | `0/30` | `0/30` | `120` (30/30/30/30) |
| **Hard Set (1b, no logs)** | 30 | `11/30` (36.7%) | `17/30` (56.7%) | `11/30` (36.7%) | `0/30` | `0/30` | `90` (30/20/20/20) |
| **Memory Seed (1c-i)** | 18 | `0/18` (0.0%) | `0/18` (0.0%) | `0/18` (0.0%) | `0/18` | `0/18` | `18` attempted (18/0/0/0) |
| **Memory Repeats (1c-iii)** | 18 | `0/18` (0.0%) | `0/18` (0.0%) | `0/18` (0.0%) | `0/18` | `0/18` | `18` attempted (18/0/0/0) |
| **Memory 36-Pair (1c-ii)** | 36 | N/A | N/A | N/A | `0/6` same-fault | `0/30` cross-fault | `0` (all `seed_not_resolved`) |

**Per-Fault Breakdown (`x/y`) — Cold / Hard:**
- `memory_pressure`: Cold act `4/5`, diag `5/5`, res `4/5` | Hard act `3/5`, diag `4/5`, res `3/5`
- `cpu_pressure`: Cold act `0/5`, diag `5/5`, res `0/5` | Hard act `0/5`, diag `4/5`, res `0/5`
- `latency_injection`: Cold act `3/5`, diag `5/5`, res `3/5` | Hard act `3/5`, diag `3/5`, res `3/5`
- `packet_loss`: Cold act `2/5`, diag `5/5`, res `2/5` | Hard act `3/5`, diag `3/5`, res `3/5`
- `pod_failure`: Cold act `5/5`, diag `5/5`, res `5/5` | Hard act `2/5`, diag `3/5`, res `2/5`
- `connection_pool`: Cold act `4/5`, diag `5/5`, res `4/5` | Hard act `0/5`, diag `0/5`, res `0/5`

**Answering Models (200 succeeded / 234 failed attempts):** `openai/gpt-oss-20b`: `100` (`90` Cold, `10` Hard `#01-#04`); `openai/gpt-oss-120b`: `100` (`30` Cold, `70` Hard `#01-#20`); `qwen/qwen3.6-27b`: `0` answered (`92` HTTP `404 model_not_found`).

**Machine Time (seconds, Cold vs Memory):** Cold (`n=30`): `POST->awaiting` median `8.36s` / p95 `15.58s`, `confirm->done` median `15.90s` / p95 `22.54s`, total median `24.65s` / p95 `32.91s`. Hard (`n=20` pre-quota): `POST->awaiting` median `14.31s` / p95 `16.09s`, `confirm->done` median `15.89s` / p95 `16.63s`, total median `30.75s` / p95 `32.19s`. Memory Path: `N/A` (blocked by quota).

## Failures & Discovered Bugs
- **Remediator un-hinted action selection (`12/30` Cold, `9/20` pre-quota Hard):** Without `desired_action_type`, `agents/remediator.py` has no fault-to-action mapping, causing `0/5` Cold & `0/5` Hard on `cpu_pressure` (`restart_instance`/`restart_service`/`replace_instance` chosen instead of `throttle_process`) plus misses on `packet_loss` (`3/5` Cold), `latency_injection` (`2/5` Cold), `memory_pressure` (`1/5` Cold), `connection_pool` (`1/5` Cold).
- **Hard Set misdiagnosis (`0/3` pre-quota `connection_pool`):** Removing fixed logs caused Detective to misdiagnose `connection_pool` as generic CPU/resource saturation, yielding `replace_instance`.
- **Broken fallback model & RPD quota (`46/96` runs failed at Detective):** `openai/gpt-oss-20b` (`96` RPD 429s) hit `100` RPD at Hard `#04` and `openai/gpt-oss-120b` (`46` RPD 429s) hit `100` RPD at Hard `#20`; all 4 agents' 3rd fallback `qwen/qwen3.6-27b` returned `HTTP 404 model_not_found` (`92` calls), blocking Hard `#21-#30`, all `18` `memory_seed` runs, and all `18` `memory_repeat` runs.

## Limitations
- **Simulated target:** Metrics/remediations mutate isolated `state.json` via Docker rather than real cluster workloads.
- **Fixed log lines & identical description:** Static per-fault log lines make Cold diagnosis artificially trivial (`30/30` Cold vs `0/3` Hard `connection_pool`) and make `memory_engine` vector + `symptom_key` matching near exact lookup under fixed neutral descriptions.
- **Small sample & API quota:** Only `5` Cold / `5` Hard / `3` Memory runs per fault, and Groq `on_demand` `100` RPD/model blocked live execution of the Memory section (`1c`).
