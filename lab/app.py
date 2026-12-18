"""Single multi-role service image for the Aegis Docker lab (web, orders, store, loadgen)."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
import random
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Response

ROLE = os.getenv("ROLE", "web").strip().lower()
APP_VERSION = os.getenv("APP_VERSION", "v1").strip()
SERVICE_PORT = int(os.getenv("SERVICE_PORT", "8000"))
ADMIN_PORT = 8099

ORDERS_URL = os.getenv("ORDERS_URL", "http://orders:8000")
STORE_URL = os.getenv("STORE_URL", "http://store:8000")
WEB_URL = os.getenv("WEB_URL", "http://web:8000")
STORE_TIMEOUT_SEC = float(os.getenv("STORE_TIMEOUT_SEC", "0.8"))
LOADGEN_INTERVAL_SEC = float(os.getenv("LOADGEN_INTERVAL_SEC", "0.25"))

_LOG_LOCK = threading.Lock()
_NOISE_MESSAGES = [
    "Cache lookup completed for session shard",
    "Connection keepalive pool sweep finished",
    "Periodic TLS session ticket rotation check",
    "Telemetry metrics buffer flushed cleanly",
    "Background GC generation-0 collection finished",
    "Upstream DNS TTL refresh succeeded",
]


def log_json(level: str, event: str, msg: str, **extra: Any) -> None:
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "service": ROLE,
        "version": APP_VERSION,
        "level": level,
        "event": event,
        "msg": msg,
    }
    record.update(extra)
    with _LOG_LOCK:
        print(json.dumps(record), flush=True)


def emit_random_noise(count: int = 2, prefix: Optional[str] = None) -> None:
    for _ in range(count):
        base = random.choice(_NOISE_MESSAGES)
        note = f"{prefix}: {base}" if prefix else base
        log_json("INFO", "noise", note, jitter_ms=round(random.uniform(0.5, 9.5), 2))


class LabRuntimeState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.work_delay_s: float = 0.0
        self.health_delay_s: float = 0.0
        self.cpu_workers_running: bool = False
        self.leak_running: bool = False
        self.circuit_breaker_enabled: bool = False
        self.circuit_open: bool = False
        self.consecutive_store_failures: int = 0
        self._leaked_buffers: list = []

    def start_memory_leak(self, severity: float) -> None:
        sev = max(0.1, min(float(severity), 2.0))
        with self.lock:
            if self.leak_running:
                return
            self.leak_running = True

        chunk_mb = max(12, int(round(32 * sev)))

        def _leak_loop() -> None:
            log_json("WARN", "heap_growth", f"Heap allocation surge observed (+{chunk_mb}MB blocks)")
            while True:
                buf = bytearray(chunk_mb * 1024 * 1024)
                # Touch one byte per OS page so anonymous memory is immediately RSS-resident
                for idx in range(0, len(buf), 4096):
                    buf[idx] = 1
                self._leaked_buffers.append(buf)
                emit_random_noise(1, prefix="allocator")
                time.sleep(0.08)

        threading.Thread(target=_leak_loop, daemon=True, name="lab-mem-leak").start()

    def start_cpu_burn(self, severity: float) -> None:
        sev = max(0.1, min(float(severity), 2.0))
        with self.lock:
            if self.cpu_workers_running:
                return
            self.cpu_workers_running = True

        worker_count = max(1, int(round(2 * sev)))

        def _burn_loop(worker_id: int) -> None:
            x = 0x1234567 + worker_id
            while self.cpu_workers_running:
                for _ in range(250_000):
                    x = (x * 1664525 + 1013904223) & 0xFFFFFFFF

        def _noise_loop() -> None:
            while self.cpu_workers_running:
                log_json("WARN", "cpu_contention", "Worker thread scheduler run-queue latency elevated")
                emit_random_noise(1, prefix="scheduler")
                time.sleep(1.0)

        for wid in range(worker_count):
            threading.Thread(target=_burn_loop, args=(wid,), daemon=True, name=f"lab-cpu-{wid}").start()
        threading.Thread(target=_noise_loop, daemon=True, name="lab-cpu-noise").start()

    def set_slow_dependency(self, severity: float) -> None:
        sev = max(0.1, min(float(severity), 2.0))
        work_delay = round(0.6 + 0.8 * sev, 3)
        health_delay = round(min(0.25 + 0.35 * sev, 0.75), 3)
        with self.lock:
            self.work_delay_s = work_delay
            self.health_delay_s = health_delay
        log_json(
            "WARN",
            "upstream_delay",
            f"Storage backend response delay elevated ({int(work_delay * 1000)}ms)",
        )
        emit_random_noise(2, prefix="storage")

    def set_circuit_breaker(self, enabled: bool) -> None:
        with self.lock:
            self.circuit_breaker_enabled = bool(enabled)
            self.circuit_open = bool(enabled)
            self.consecutive_store_failures = 0
        log_json("INFO", "circuit_breaker", f"Circuit breaker switched enabled={enabled}")


STATE = LabRuntimeState()


class LoopbackAdminHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        body = self._read_json()
        severity = float(body.get("severity", 1.0))
        if self.path == "/admin/memory_leak":
            STATE.start_memory_leak(severity)
            self._send_json(200, {"ok": True, "action": "memory_leak", "service": ROLE})
        elif self.path == "/admin/cpu_burn":
            STATE.start_cpu_burn(severity)
            self._send_json(200, {"ok": True, "action": "cpu_burn", "service": ROLE})
        elif self.path == "/admin/slow_dependency":
            STATE.set_slow_dependency(severity)
            self._send_json(200, {"ok": True, "action": "slow_dependency", "service": ROLE})
        elif self.path == "/admin/circuit_breaker":
            STATE.set_circuit_breaker(bool(body.get("enabled", True)))
            self._send_json(200, {"ok": True, "circuit_breaker": STATE.circuit_breaker_enabled})
        elif self.path == "/admin/noise":
            emit_random_noise(int(body.get("count", 2)))
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"error": "unknown admin route"})


def start_loopback_admin_server() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", ADMIN_PORT), LoopbackAdminHandler)
    threading.Thread(target=server.serve_forever, daemon=True, name="lab-admin-loopback").start()


_HTTP_CLIENT: Optional[httpx.AsyncClient] = None


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global _HTTP_CLIENT
    _HTTP_CLIENT = httpx.AsyncClient()
    start_loopback_admin_server()
    log_json("INFO", "startup", f"Service {ROLE} started (version={APP_VERSION})")
    bg_task = asyncio.create_task(_loadgen_loop()) if ROLE == "loadgen" else None
    try:
        yield
    finally:
        if bg_task is not None:
            bg_task.cancel()
        if _HTTP_CLIENT is not None:
            await _HTTP_CLIENT.aclose()


app = FastAPI(title=f"Aegis Lab Service ({ROLE})", lifespan=_lifespan)


async def _loadgen_loop() -> None:
    assert _HTTP_CLIENT is not None
    # Wait quietly until store, orders, and web are all serving /health before emitting traffic logs.
    boot_deadline = time.perf_counter() + 25.0
    while time.perf_counter() < boot_deadline:
        try:
            r_store = await _HTTP_CLIENT.get(f"{STORE_URL}/health", timeout=1.0)
            r_orders = await _HTTP_CLIENT.get(f"{ORDERS_URL}/health", timeout=1.0)
            r_web = await _HTTP_CLIENT.get(f"{WEB_URL}/health", timeout=1.0)
            if r_store.status_code == 200 and r_orders.status_code == 200 and r_web.status_code == 200:
                break
        except Exception:
            pass
        await asyncio.sleep(0.25)
    while True:
        t0 = time.perf_counter()
        try:
            resp = await _HTTP_CLIENT.get(f"{WEB_URL}/checkout", timeout=2.5)
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            level = "INFO" if resp.status_code < 400 else "ERROR"
            log_json(
                level,
                "request",
                f"GET /checkout -> {resp.status_code}",
                status_code=resp.status_code,
                latency_ms=lat_ms,
            )
        except Exception as exc:
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            log_json(
                "ERROR",
                "request",
                f"GET /checkout failed: {type(exc).__name__}",
                status_code=502,
                latency_ms=lat_ms,
            )
        await asyncio.sleep(LOADGEN_INTERVAL_SEC)


@app.get("/health")
async def health() -> Dict[str, Any]:
    if STATE.health_delay_s > 0:
        await asyncio.sleep(STATE.health_delay_s)
    return {
        "status": "ok",
        "service": ROLE,
        "version": APP_VERSION,
        "circuit_breaker": STATE.circuit_breaker_enabled if ROLE == "orders" else None,
    }


@app.get("/items")
async def get_items(response: Response) -> Dict[str, Any]:
    if ROLE != "store":
        raise HTTPException(status_code=404, detail="Not store service")
    t0 = time.perf_counter()
    if STATE.work_delay_s > 0:
        await asyncio.sleep(STATE.work_delay_s)
    lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    level = "WARN" if STATE.work_delay_s > 0 else "INFO"
    log_json(level, "request", "GET /items -> 200", status_code=200, latency_ms=lat_ms)
    return {"items": ["sku-checkout-1", "sku-checkout-2"], "version": APP_VERSION}


@app.get("/order")
async def create_order(response: Response) -> Dict[str, Any]:
    if ROLE != "orders":
        raise HTTPException(status_code=404, detail="Not orders service")
    t0 = time.perf_counter()
    if APP_VERSION == "v2":
        bug_rate = max(0.25, min(1.0, float(os.getenv("ORDERS_BUG_RATE", "1.0"))))
        if random.random() <= bug_rate:
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            log_json(
                "ERROR",
                "request",
                "Unhandled KeyError in order tax calculation (release v2): missing 'regional_surcharge'",
                status_code=500,
                latency_ms=lat_ms,
            )
            response.status_code = 500
            return {"error": "internal_server_error", "version": APP_VERSION}

    if STATE.circuit_breaker_enabled and STATE.circuit_open:
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        log_json("WARN", "request", "Circuit breaker open for upstream store", status_code=503, latency_ms=lat_ms)
        response.status_code = 503
        return {"error": "circuit_breaker_open", "version": APP_VERSION}

    assert _HTTP_CLIENT is not None
    try:
        upstream = await _HTTP_CLIENT.get(f"{STORE_URL}/items", timeout=STORE_TIMEOUT_SEC)
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if upstream.status_code >= 400:
            log_json(
                "ERROR",
                "request",
                f"Upstream store error status={upstream.status_code}",
                status_code=502,
                latency_ms=lat_ms,
            )
            response.status_code = 502
            return {"error": "store_error"}
        STATE.consecutive_store_failures = 0
        log_json("INFO", "request", "GET /order -> 200", status_code=200, latency_ms=lat_ms)
        return {"order_id": f"ord-{random.randint(1000, 9999)}", "store": upstream.json()}
    except httpx.TimeoutException:
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        STATE.consecutive_store_failures += 1
        if STATE.circuit_breaker_enabled and STATE.consecutive_store_failures >= 3:
            STATE.circuit_open = True
        log_json(
            "ERROR",
            "request",
            f"Upstream store request timed out after {STORE_TIMEOUT_SEC}s",
            status_code=504,
            latency_ms=lat_ms,
        )
        response.status_code = 504
        return {"error": "store_timeout"}
    except Exception as exc:
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        STATE.consecutive_store_failures += 1
        if STATE.circuit_breaker_enabled and STATE.consecutive_store_failures >= 3:
            STATE.circuit_open = True
        log_json(
            "ERROR",
            "request",
            f"Upstream store connection failed: {type(exc).__name__}",
            status_code=502,
            latency_ms=lat_ms,
        )
        response.status_code = 502
        return {"error": "store_unreachable"}


@app.get("/checkout")
async def checkout(response: Response) -> Dict[str, Any]:
    if ROLE != "web":
        raise HTTPException(status_code=404, detail="Not web service")
    t0 = time.perf_counter()
    assert _HTTP_CLIENT is not None
    try:
        upstream = await _HTTP_CLIENT.get(f"{ORDERS_URL}/order", timeout=2.0)
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if upstream.status_code >= 400:
            log_json(
                "ERROR",
                "request",
                f"Orders upstream failed with status={upstream.status_code}",
                status_code=502,
                latency_ms=lat_ms,
            )
            response.status_code = 502
            return {"error": "orders_failed", "upstream_status": upstream.status_code}
        log_json("INFO", "request", "GET /checkout -> 200", status_code=200, latency_ms=lat_ms)
        return {"status": "checked_out", "order": upstream.json()}
    except Exception as exc:
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        log_json(
            "ERROR",
            "request",
            f"Orders upstream unreachable: {type(exc).__name__}",
            status_code=502,
            latency_ms=lat_ms,
        )
        response.status_code = 502
        return {"error": "orders_unreachable"}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=SERVICE_PORT, access_log=False, log_level="warning")
