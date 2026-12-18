"""Tests for the target/ interface and the real multi-container Docker lab."""

import json
import shutil
import time

import httpx
import pytest

from lab.common import FORBIDDEN_SNAPSHOT_TERMS, IMAGE_V1, IMAGE_V2, LAB_FAULTS, SERVICE_HOST_PORTS, SERVICES, get_service_container
from target import DockerTarget, SimTarget, get_target


def _require_docker():
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not installed; skipping Docker lab test")
    try:
        import docker

        cli = docker.from_env()
        cli.ping()
        return cli
    except Exception as exc:
        pytest.skip(f"Docker daemon not available; skipping Docker lab test ({exc})")


def _assert_no_snapshot_leakage(snapshot: dict, incident_marker: str = "secret-inc-xyz-42") -> None:
    dumped = json.dumps(snapshot).lower()
    assert incident_marker.lower() not in dumped
    assert '"fault"' not in dumped
    for term in FORBIDDEN_SNAPSHOT_TERMS:
        assert term not in dumped, f"Forbidden ground-truth term '{term}' leaked into snapshot"


def test_target_interface_selection_and_sim_unchanged(isolated_env, monkeypatch):
    monkeypatch.delenv("AEGIS_TARGET", raising=False)
    default_target = get_target()
    assert isinstance(default_target, SimTarget)
    assert default_target.backend_name == "sim"

    monkeypatch.setenv("AEGIS_TARGET", "docker")
    docker_target = get_target()
    assert isinstance(docker_target, DockerTarget)
    assert docker_target.backend_name == "docker"
    assert set(docker_target.available_faults()) == set(LAB_FAULTS)

    with pytest.raises(ValueError, match="AEGIS_TARGET"):
        get_target("invalid-backend")

    inc_id = "inc-target-sim-check"
    default_target.inject_fault("cpu_pressure", incident_id=inc_id)
    degraded = default_target.observe(incident_id=inc_id)
    assert degraded["status"] == "degraded"
    assert degraded["cpu_percent"] >= 90.0
    assert "fault" not in json.dumps(degraded).lower()

    default_target.reset(incident_id=inc_id)
    healthy = default_target.observe(incident_id=inc_id)
    assert healthy["status"] == "healthy"


@pytest.fixture(scope="module")
def running_lab():
    cli = _require_docker()
    from lab.reset import reset_lab, stop_lab

    try:
        reset_lab(timeout_sec=60.0)
        yield cli
    finally:
        try:
            stop_lab()
        except Exception:
            pass
        cli.close()


@pytest.mark.docker
def test_lab_security_limits_non_root_and_admin_isolation(running_lab):
    for svc in SERVICES:
        ctr = get_service_container(running_lab, svc)
        assert ctr is not None, f"Missing container for {svc}"
        ctr.reload()
        attrs = ctr.attrs
        cfg = attrs["Config"]
        host_cfg = attrs["HostConfig"]

        assert cfg["User"] == "10001:10001"
        assert host_cfg["Privileged"] is False
        assert host_cfg["Memory"] == 128 * 1024 * 1024
        assert host_cfg["NanoCpus"] == 500_000_000
        assert "ALL" in (host_cfg.get("CapDrop") or [])
        assert "no-new-privileges:true" in (host_cfg.get("SecurityOpt") or [])

        mounts = attrs.get("Mounts") or []
        binds = host_cfg.get("Binds") or []
        assert all("docker.sock" not in json.dumps(m).lower() for m in mounts)
        assert all("docker.sock" not in str(b).lower() for b in binds)

        bindings = host_cfg.get("PortBindings") or {}
        assert bindings, f"Expected localhost port binding on {svc}"
        for _port_proto, entries in bindings.items():
            for entry in entries:
                assert entry["HostIp"] == "127.0.0.1"

    # Admin endpoints must never be reachable on the published service port or externally on 8099
    resp = httpx.post(f"http://127.0.0.1:{SERVICE_HOST_PORTS['orders']}/admin/memory_leak", timeout=2.0)
    assert resp.status_code == 404


@pytest.mark.docker
def test_lab_circuit_breaker_and_fault_observability_cycle(running_lab, monkeypatch):
    monkeypatch.setenv("AEGIS_TARGET", "docker")
    target = get_target()
    assert isinstance(target, DockerTarget)

    from lab.faults import set_circuit_breaker

    marker = "secret-inc-xyz-42"

    # Healthy baseline check
    snap0 = target.observe(incident_id=marker)
    _assert_no_snapshot_leakage(snap0, marker)
    assert snap0["status"] == "healthy"
    assert snap0["services"]["web"]["running"] is True
    assert snap0["services"]["orders"]["running"] is True
    assert snap0["services"]["store"]["running"] is True
    assert snap0["services"]["loadgen"]["running"] is True

    # 1. memory_leak -> real OOM kill flag + dependant errors
    target.inject_fault("memory_leak", incident_id=marker, severity=1.0)
    snap_oom = target.observe(incident_id=marker)
    _assert_no_snapshot_leakage(snap_oom, marker)
    assert snap_oom["status"] == "degraded"
    assert snap_oom["services"]["orders"]["oom_killed"] is True
    assert snap_oom["services"]["orders"]["health_ok"] is False
    assert snap_oom["services"]["web"]["error_rate"] > 0.0
    res_oom = target.reset(incident_id=marker)
    assert res_oom["status"] == "healthy"
    assert target.observe(incident_id=marker)["status"] == "healthy"

    # 2. cpu_burn -> real CPU % saturation
    target.inject_fault("cpu_burn", incident_id=marker, severity=1.0)
    snap_cpu = target.observe(incident_id=marker)
    _assert_no_snapshot_leakage(snap_cpu, marker)
    assert snap_cpu["status"] == "degraded"
    assert snap_cpu["services"]["orders"]["cpu_percent"] >= 50.0
    target.reset(incident_id=marker)

    # 3. slow_dependency -> high store latency + timeout errors in dependants + circuit breaker toggle
    target.inject_fault("slow_dependency", incident_id=marker, severity=1.0)
    snap_slow = target.observe(incident_id=marker)
    _assert_no_snapshot_leakage(snap_slow, marker)
    assert snap_slow["status"] == "degraded"
    assert (snap_slow["services"]["store"]["health_latency_ms"] or 0.0) >= 350.0
    assert snap_slow["services"]["orders"]["error_rate"] > 0.0
    assert snap_slow["services"]["web"]["error_rate"] > 0.0

    # Verify circuit-breaker switch fast-fails orders (503) instead of timing out (504)
    cb_out = set_circuit_breaker(True)
    assert "true" in cb_out.lower()
    cb_resp = httpx.get(f"http://127.0.0.1:{SERVICE_HOST_PORTS['orders']}/order", timeout=0.5)
    assert cb_resp.status_code == 503
    target.reset(incident_id=marker)

    # 4. dependency_crash -> store stopped + health failure + dependant errors
    target.inject_fault("dependency_crash", incident_id=marker)
    snap_crash = target.observe(incident_id=marker)
    _assert_no_snapshot_leakage(snap_crash, marker)
    assert snap_crash["status"] == "degraded"
    assert snap_crash["services"]["store"]["state"] == "exited"
    assert snap_crash["services"]["store"]["health_ok"] is False
    assert snap_crash["services"]["orders"]["error_rate"] > 0.0
    target.reset(incident_id=marker)

    # 5. network_partition -> orders disconnected + unreachable + dependant errors
    target.inject_fault("network_partition", incident_id=marker)
    snap_part = target.observe(incident_id=marker)
    _assert_no_snapshot_leakage(snap_part, marker)
    assert snap_part["status"] == "degraded"
    assert snap_part["services"]["orders"]["network_connected"] is False
    assert snap_part["services"]["orders"]["health_ok"] is False
    assert snap_part["services"]["web"]["error_rate"] > 0.0
    target.reset(incident_id=marker)

    # 6. bad_deploy -> orders running v2 while v1 stays available + error spike
    inj_bad = target.inject_fault("bad_deploy", incident_id=marker, severity=1.0)
    assert inj_bad["v1_available"] is True
    assert len(running_lab.images.list(name=IMAGE_V1)) >= 1
    assert len(running_lab.images.list(name=IMAGE_V2)) >= 1
    orders_ctr = get_service_container(running_lab, "orders")
    orders_ctr.reload()
    assert IMAGE_V2 in (orders_ctr.image.tags or [])

    snap_bad = target.observe(incident_id=marker)
    _assert_no_snapshot_leakage(snap_bad, marker)
    assert snap_bad["status"] == "degraded"
    assert snap_bad["services"]["orders"]["error_rate"] > 0.0
    assert snap_bad["services"]["web"]["error_rate"] > 0.0

    t_rec0 = time.perf_counter()
    res_final = target.reset(incident_id=marker)
    assert res_final["status"] == "healthy"
    assert (time.perf_counter() - t_rec0) < 45.0
    snap_restored = target.observe(incident_id=marker)
    assert snap_restored["status"] == "healthy"
