"""Launch local Aegis stack (Qdrant, Policy Gateway, Target Stub, Orchestrator, Dashboard) and check health."""

import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")


def _probe(url: str, headers: dict | None = None, timeout: float = 5.0) -> bool:
    try:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 400
    except Exception:
        return False


def _wait_ready(name: str, url: str, headers: dict | None = None, timeout_s: float = 120.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _probe(url, headers=headers):
            print(f"[READY] {name} -> {url}")
            return True
        time.sleep(0.5)
    print(f"[TIMEOUT] {name} did not respond at {url} within {timeout_s:.0f}s")
    return False


def main() -> int:
    key = os.getenv("AEGIS_APPROVAL_KEY", "").strip()
    if not key:
        print("ERROR: AEGIS_APPROVAL_KEY is not set in environment or .env.", file=sys.stderr)
        return 1
    svc_key = os.getenv("AEGIS_SERVICE_KEY", "").strip()
    if not svc_key:
        print("ERROR: AEGIS_SERVICE_KEY is not set in environment or .env.", file=sys.stderr)
        return 1
    if not os.getenv("GROQ_API_KEY", "").strip():
        print("WARNING: GROQ_API_KEY is unset; cold reasoning LLM calls will fail.", file=sys.stderr)

    target_mode = (os.getenv("AEGIS_TARGET") or "sim").strip().lower()
    py = sys.executable

    # Best-effort Qdrant container startup if docker is available
    if shutil.which("docker"):
        subprocess.run(
            ["docker", "compose", "up", "-d"],
            cwd=str(ROOT_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    procs: list[tuple[str, subprocess.Popen]] = []
    npm_exe = "npm.cmd" if os.name == "nt" else "npm"
    hdrs = {"X-Aegis-Key": key}
    svc_hdrs = {"X-Aegis-Key": svc_key}
    stopping = False

    def _terminate_tree(name: str, proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        print(f"[STOP] {name} (pid={proc.pid})")
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                proc.terminate()

    def _shutdown(*_args) -> None:
        nonlocal stopping
        if stopping:
            return
        stopping = True
        for name, proc in reversed(procs):
            _terminate_tree(name, proc)
        for _, proc in reversed(procs):
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        cmds = [
            ("Policy Gateway (8001)", [py, "-m", "uvicorn", "policy_gateway.main:app", "--host", "127.0.0.1", "--port", "8001"], ROOT_DIR),
            ("Orchestrator (8002)", [py, "-m", "uvicorn", "orchestrator.main:app", "--host", "127.0.0.1", "--port", "8002"], ROOT_DIR),
        ]
        if target_mode == "sim":
            cmds.append(("Target System API (8003)", [py, "-m", "uvicorn", "target_system.api:app", "--host", "127.0.0.1", "--port", "8003"], ROOT_DIR))
        cmds.append(("Mission Control Dashboard (5173)", [npm_exe, "run", "dev", "--", "--host", "127.0.0.1"], ROOT_DIR / "dashboard"))

        popen_kwargs: dict = {}
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        for name, cmd, cwd in cmds:
            print(f"[START] {name}: {' '.join(cmd)}")
            procs.append((name, subprocess.Popen(cmd, cwd=str(cwd), **popen_kwargs)))

        ok = True
        ok &= _wait_ready("Policy Gateway", "http://127.0.0.1:8001/audit-log/verify", headers=hdrs)
        ok &= _wait_ready("Orchestrator", "http://127.0.0.1:8002/incidents", headers=hdrs)
        if target_mode == "sim":
            ok &= _wait_ready("Target System API", "http://127.0.0.1:8003/metrics/default", headers=svc_hdrs)
        ok &= _wait_ready("Dashboard", "http://127.0.0.1:5173")

        if _probe("http://127.0.0.1:6333/healthz"):
            print("[READY] Qdrant (6333) -> http://127.0.0.1:6333")
        else:
            print("[INFO] Qdrant (6333) not reachable; memory_engine will use local embedded disk storage.")

        if not ok:
            print("One or more services failed to start cleanly. Stopping children.", file=sys.stderr)
            _shutdown()
            return 1

        print(f"\nAegis is running (AEGIS_TARGET={target_mode}). Press Ctrl+C to stop.")
        while True:
            for name, proc in procs:
                rc = proc.poll()
                if rc is not None:
                    print(f"[EXIT] {name} exited unexpectedly with code {rc}", file=sys.stderr)
                    _shutdown()
                    return rc or 1
            time.sleep(1.0)
    except KeyboardInterrupt:
        _shutdown()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
