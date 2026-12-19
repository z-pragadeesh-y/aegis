# Aegis Evaluation Guide

## 1. Test & Evaluation Files
- **Locked Rubric**: [eval/rubric.md](../eval/rubric.md) & [eval/rubric.py](../eval/rubric.py)
- **Resumable Live Harness**: [eval/run_eval.py](../eval/run_eval.py)
- **Latest Results**: [eval/RESULTS.md](../eval/RESULTS.md) & [eval/results.jsonl](../eval/results.jsonl)
- **Historical Baselines**: [eval/baseline_results.md](../eval/baseline_results.md), [eval/batch8_smoke_results.json](../eval/batch8_smoke_results.json), [eval/batch9_live_results.json](../eval/batch9_live_results.json)

---

## 2. How to Rerun the Live Evaluation

Prerequisites:
- Docker Desktop / Engine running (images `aegis-lab:v1`, `aegis-lab:v2` built automatically on first fault injection).
- `GROQ_API_KEY` set in `.env`.

```powershell
# Fresh run across all 6 scenarios (57 live Docker incidents + 36 memory pair checks):
.\venv\Scripts\python.exe -u eval/run_eval.py --fresh --stability-seconds 6.0

# Cap live LLM calls per run (stops cleanly and marks remaining scenarios not_run):
.\venv\Scripts\python.exe -u eval/run_eval.py --fresh --daily-budget 90

# Resume an interrupted or budget-capped run on a later day (reuses completed results.jsonl + Qdrant state):
.\venv\Scripts\python.exe -u eval/run_eval.py --stability-seconds 6.0
```

Notes:
- Each completed run appends immediately to `eval/results.jsonl`; quota failures and `--daily-budget` stops are tagged `status="not_run"` so they are retried on resume rather than misclassified as agent errors.
- Per-scenario isolation keeps `standard`, `noisy`, `held_out`, `injection`, and `persistence` on empty per-run Qdrant instances, while resolved `standard` incidents populate `eval/.b11_runtime/b11_qdrant` for the `memory` repeat and `36`-pair false-recall scenario.

---

## 3. Running Automated Non-LLM Unit/Integration Tests

```powershell
# Fast CI subset (no Docker daemon needed, 0 live LLM calls):
.\venv\Scripts\python.exe -m pytest -m "not docker" -v

# Complete test suite including Docker sandbox & Docker lab integration (requires Docker daemon):
.\venv\Scripts\python.exe -m pytest -v
```
