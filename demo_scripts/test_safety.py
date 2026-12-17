import os
import sys
import gc
import json
import time
import shutil
import tempfile
import threading
import subprocess
from unittest.mock import patch

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


def run_safety_tests():
    print("=== Aegis Batch 3 Safety & Hardened Docker Suite ===")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        temp_db = os.path.join(tmpdir, "safety_audit.db")
        temp_runtime = os.path.join(tmpdir, "runtime")
        os.makedirs(temp_runtime, exist_ok=True)
        temp_state = os.path.join(temp_runtime, "state.json")
        temp_lock = temp_state + ".lock"

        orig_sqlite = os.environ.get("SQLITE_DB_PATH")
        orig_key = os.environ.get("AEGIS_APPROVAL_KEY")
        orig_mode = os.environ.get("AEGIS_SANDBOX_MODE")
        os.environ["SQLITE_DB_PATH"] = temp_db
        test_key = "aegis-batch3-safety-key-7d1e"
        os.environ["AEGIS_APPROVAL_KEY"] = test_key

        try:
            with patch("dotenv.load_dotenv", return_value=False):
                from fastapi.testclient import TestClient
                import policy_gateway.main as gw_main
                import orchestrator.main as orch_main
                import target_system.stub_metrics as stub_metrics
                import target_system.faults as faults
                import sandbox.executor as executor
                from agents.detective import DetectiveDiagnosis
                from agents.remediator import RemediatorAction
                from agents.verifier import VerifierResult

                with (
                    patch.object(stub_metrics, "STATE_FILE_PATH", temp_state),
                    patch.object(stub_metrics, "LOCK_FILE_PATH", temp_lock),
                    patch.object(executor, "STATE_HOST_PATH", temp_state),
                    TestClient(gw_main.app) as gw_client,
                    TestClient(orch_main.app) as orch_client,
                ):
                    valid_hdrs = {"X-Aegis-Key": test_key}

                    # ----------------------------------------------------------
                    # Test 1: POST /incidents requires X-Aegis-Key (401 without/wrong/unset)
                    # ----------------------------------------------------------
                    req_body = {"incident_id": "inc-unauth-1", "description": "Test auth"}
                    for env_val, hdrs in [
                        (test_key, {}),
                        (test_key, {"X-Aegis-Key": ""}),
                        (test_key, {"X-Aegis-Key": "wrong-key"}),
                        (None, valid_hdrs),
                        ("", valid_hdrs),
                    ]:
                        if env_val is None:
                            os.environ.pop("AEGIS_APPROVAL_KEY", None)
                        else:
                            os.environ["AEGIS_APPROVAL_KEY"] = env_val
                        r = orch_client.post("/incidents", json=req_body, headers=hdrs)
                        assert r.status_code == 401, f"Expected 401 for env={env_val!r}, hdrs={hdrs}, got {r.status_code}"
                    assert "inc-unauth-1" not in orch_main.incidents_db
                    os.environ["AEGIS_APPROVAL_KEY"] = test_key
                    print("[PASS] Test 1: POST /incidents rejects missing, wrong, empty, and unset key with 401")

                    # ----------------------------------------------------------
                    # Test 2: Concurrent confirm atomic (1x 200, Nx 409) + thread-safe gateway tokens
                    # ----------------------------------------------------------
                    exec_counter = {"count": 0}
                    gw_confirm_counter = {"count": 0}
                    exec_lock = threading.Lock()
                    bg_done = threading.Event()

                    def routed_post(url, *args, **kwargs):
                        hdrs = kwargs.get("headers") or {}
                        if url.endswith("/evaluate"):
                            return gw_client.post("/evaluate", json=kwargs.get("json"), headers=hdrs)
                        if "/confirm/" in url:
                            tok = url.split("/confirm/", 1)[1]
                            with exec_lock:
                                gw_confirm_counter["count"] += 1
                            time.sleep(0.1)  # widen race window intentionally
                            return gw_client.post(f"/confirm/{tok}", headers=hdrs)
                        raise AssertionError(f"Unexpected httpx.post URL: {url}")

                    def fake_sandbox_run(action_type: str, incident_id: str = "default"):
                        with exec_lock:
                            exec_counter["count"] += 1
                        time.sleep(0.05)
                        return {"success": True, "mode": "host", "exit_code": 0, "error": None}

                    inc_race = "inc-race-confirm-1"
                    faults.inject_cpu_pressure(inc_race)

                    with (
                        patch("orchestrator.main.memory_recall", return_value=None),
                        patch("orchestrator.main.memory_remember", return_value={"point_id": "m1"}),
                        patch("orchestrator.main.analyze_incident", return_value=DetectiveDiagnosis(root_cause="CPU", confidence=0.9)),
                        patch("orchestrator.main.propose_remediation", return_value=RemediatorAction(action_type="throttle_process", target="svc", reasoning="r")),
                        patch("orchestrator.main.verify_remediation", return_value=VerifierResult(resolved=True, summary="ok", confidence=0.95)),
                        patch("orchestrator.main.generate_postmortem", return_value="postmortem"),
                        patch("orchestrator.main.execute_action_in_sandbox", side_effect=fake_sandbox_run),
                        patch("httpx.post", side_effect=routed_post),
                    ):
                        r_create = orch_client.post(
                            "/incidents",
                            json={"incident_id": inc_race, "description": "CPU spike"},
                            headers=valid_hdrs,
                        )
                        assert r_create.status_code == 200

                        deadline = time.time() + 10.0
                        while time.time() < deadline:
                            st = orch_client.get(f"/incidents/{inc_race}").json()
                            if st.get("status") == "awaiting_approval":
                                break
                            time.sleep(0.02)
                        assert orch_client.get(f"/incidents/{inc_race}").json().get("status") == "awaiting_approval"

                        barrier = threading.Barrier(5)
                        race_results = []
                        race_lock = threading.Lock()

                        def worker():
                            barrier.wait()
                            resp = orch_client.post(f"/incidents/{inc_race}/confirm", headers=valid_hdrs)
                            with race_lock:
                                race_results.append((resp.status_code, resp.json()))

                        threads = [threading.Thread(target=worker) for _ in range(5)]
                        for t in threads:
                            t.start()
                        for t in threads:
                            t.join(timeout=10.0)

                        ok_resps = [r for r in race_results if r[0] == 200]
                        conflict_resps = [r for r in race_results if r[0] == 409]
                        assert len(ok_resps) == 1, f"Expected exactly 1x 200, got {race_results}"
                        assert len(conflict_resps) == 4, f"Expected 4x 409, got {race_results}"
                        assert ok_resps[0][1]["status"] != "awaiting_approval", (
                            f"Confirm left status awaiting_approval: {ok_resps[0][1]}"
                        )

                        # Wait for background completion
                        deadline = time.time() + 10.0
                        final_state = None
                        while time.time() < deadline:
                            cur = orch_client.get(f"/incidents/{inc_race}").json()
                            if cur.get("status") == "done":
                                final_state = cur
                                bg_done.set()
                                break
                            time.sleep(0.02)
                        assert final_state is not None, "Incident never completed after confirm"

                        # Subsequent confirm must also return 409 and never alter incident
                        seq_resp = orch_client.post(f"/incidents/{inc_race}/confirm", headers=valid_hdrs)
                        assert seq_resp.status_code == 409
                        assert orch_client.get(f"/incidents/{inc_race}").json() == final_state
                        assert exec_counter["count"] == 1
                        assert gw_confirm_counter["count"] == 1

                    # Direct gateway token thread-safety race
                    ev = gw_client.post("/evaluate", json={"action_type": "restart_service", "payload": {}}).json()
                    gw_tok = ev["token"]
                    gw_barrier = threading.Barrier(8)
                    gw_outcomes = []

                    def gw_worker():
                        gw_barrier.wait()
                        r = gw_client.post(f"/confirm/{gw_tok}", headers=valid_hdrs).json()["result"]
                        with race_lock:
                            gw_outcomes.append(r)

                    gw_threads = [threading.Thread(target=gw_worker) for _ in range(8)]
                    for t in gw_threads:
                        t.start()
                    for t in gw_threads:
                        t.join(timeout=5.0)
                    assert gw_outcomes.count("approved") == 1
                    assert gw_outcomes.count("not_found") == 7

                    print("[PASS] Test 2: Atomic confirm (1x 200, 4x 409 concurrent, 409 sequential) & thread-safe gateway tokens")

                    # ----------------------------------------------------------
                    # Test 3: Docker-mode failure never runs on host; container removed on timeout; mode logged
                    # ----------------------------------------------------------
                    inc_nodock = "inc-nodock-fail"
                    faults.inject_memory_pressure(inc_nodock)
                    before_nodock = stub_metrics.read_state(inc_nodock)

                    # Default mode (unset) and explicit 'docker' when daemon fails must NOT fall back to host
                    os.environ.pop("AEGIS_SANDBOX_MODE", None)
                    with patch("docker.from_env", side_effect=RuntimeError("daemon down")):
                        fail_res = executor.execute_action_in_sandbox("restart_service", incident_id=inc_nodock)
                    assert fail_res["success"] is False and fail_res["mode"] == "docker"
                    assert stub_metrics.read_state(inc_nodock) == before_nodock, "Docker-mode failure mutated state on host!"

                    # Timeout error must always call container.remove(force=True) and never mutate state
                    class _FakeContainer:
                        def __init__(self):
                            self.removed = False
                        def wait(self, timeout=10):
                            raise TimeoutError("wait timed out")
                        def remove(self, force=False):
                            self.removed = force

                    fake_container = _FakeContainer()
                    fake_client = type(
                        "FakeClient",
                        (),
                        {
                            "ping": lambda self: True,
                            "images": type(
                                "Imgs",
                                (),
                                {
                                    "get": lambda self, tag: type(
                                        "Img",
                                        (),
                                        {"labels": {executor.SANDBOX_HASH_LABEL: executor.compute_sandbox_hash()}},
                                    )()
                                },
                            )(),
                            "containers": type("Cons", (), {"run": lambda self, **kw: fake_container})(),
                        },
                    )()
                    os.environ["AEGIS_SANDBOX_MODE"] = "docker"
                    with patch("docker.from_env", return_value=fake_client):
                        to_res = executor.execute_action_in_sandbox("restart_service", incident_id=inc_nodock)
                    assert to_res["success"] is False and to_res["mode"] == "docker"
                    assert fake_container.removed is True, "Timed-out container was not force-removed"
                    assert stub_metrics.read_state(inc_nodock) == before_nodock

                    # Event log records sandbox mode used (both host success & docker failure)
                    st_mode_log = orch_main.IncidentState(
                        incident_id=inc_nodock,
                        description="Mode log test",
                        status=orch_main.IncidentStatus.awaiting_approval,
                        proposed_action={"action_type": "restart_service", "target": "svc", "reasoning": "r"},
                    )
                    with patch("docker.from_env", side_effect=RuntimeError("daemon down")):
                        orch_main.execute_remediation_and_verify(st_mode_log)
                    assert st_mode_log.status == orch_main.IncidentStatus.failed
                    assert any("mode=docker" in e for e in st_mode_log.event_log), st_mode_log.event_log

                    st_host_log = orch_main.IncidentState(
                        incident_id=inc_nodock,
                        description="Host mode log test",
                        status=orch_main.IncidentStatus.awaiting_approval,
                        proposed_action={"action_type": "restart_service", "target": "svc", "reasoning": "r"},
                    )
                    os.environ["AEGIS_SANDBOX_MODE"] = "host"
                    with (
                        patch("orchestrator.main.verify_remediation", return_value=VerifierResult(resolved=True, summary="ok", confidence=0.95)),
                        patch("orchestrator.main.generate_postmortem", return_value="pm"),
                        patch("orchestrator.main.memory_remember", return_value={"point_id": "m2"}),
                    ):
                        orch_main.execute_remediation_and_verify(st_host_log)
                    assert st_host_log.status == orch_main.IncidentStatus.done
                    assert any("mode=host" in e for e in st_host_log.event_log), st_host_log.event_log

                    # Auto-rebuild hash sensitivity check
                    temp_sbx = os.path.join(tmpdir, "sbx_ctx")
                    os.makedirs(temp_sbx, exist_ok=True)
                    shutil.copy2(os.path.join(executor.SANDBOX_DIR, "Dockerfile"), os.path.join(temp_sbx, "Dockerfile"))
                    shutil.copy2(os.path.join(executor.SANDBOX_DIR, "execute_action.py"), os.path.join(temp_sbx, "execute_action.py"))
                    h1 = executor.compute_sandbox_hash(temp_sbx)
                    with open(os.path.join(temp_sbx, "execute_action.py"), "a", encoding="utf-8") as af:
                        af.write("\n# hash change trigger\n")
                    h2 = executor.compute_sandbox_hash(temp_sbx)
                    assert h1 != h2
                    build_calls = []
                    mock_img_client = type(
                        "ImgClient",
                        (),
                        {
                            "images": type(
                                "ICol",
                                (),
                                {
                                    "get": lambda self, tag: type("Img", (), {"labels": {executor.SANDBOX_HASH_LABEL: h1}})(),
                                    "build": lambda self, **kw: build_calls.append(kw),
                                },
                            )()
                        },
                    )()
                    assert executor.ensure_sandbox_image(mock_img_client, sandbox_dir=temp_sbx, image_tag="test:tag") is True
                    assert len(build_calls) == 1 and build_calls[0]["labels"][executor.SANDBOX_HASH_LABEL] == h2

                    print("[PASS] Test 3: No host fallback in docker mode, timeout cleanup, mode in event_log, hash rebuild check")

                    # ----------------------------------------------------------
                    # Test 4: Gateway rules validation (bad file rejected) + eval error => deny
                    # ----------------------------------------------------------
                    bad_cases = {
                        "missing.yaml": None,
                        "bad_syntax.yaml": "rules:\n  - id: [unclosed",
                        "not_list.yaml": "rules: 123\n",
                        "empty_rules.yaml": "rules: []\n",
                        "bad_verdict.yaml": "rules:\n  - id: r1\n    condition: 'action.type == \"x\"'\n    verdict: allow-all\n",
                        "bad_ast.yaml": "rules:\n  - id: r1\n    condition: '__import__(\"os\").system(\"calc\")'\n    verdict: deny\n",
                        "dup_id.yaml": (
                            "rules:\n"
                            "  - id: dup\n    condition: 'action.type == \"a\"'\n    verdict: deny\n"
                            "  - id: dup\n    condition: 'action.type == \"b\"'\n    verdict: deny\n"
                        ),
                    }
                    for fname, content in bad_cases.items():
                        fpath = os.path.join(tmpdir, fname)
                        if content is not None:
                            with open(fpath, "w", encoding="utf-8") as bf:
                                bf.write(content)
                        rejected = False
                        try:
                            gw_main.load_rules(fpath)
                        except Exception:
                            rejected = True
                        assert rejected, f"Bad rules file '{fname}' was not rejected!"

                    # Startup hook must also refuse bad RULES_FILE_PATH
                    with patch.object(gw_main, "RULES_FILE_PATH", os.path.join(tmpdir, "bad_ast.yaml")):
                        startup_failed = False
                        try:
                            with TestClient(gw_main.app):
                                pass
                        except Exception:
                            startup_failed = True
                        assert startup_failed, "Gateway startup did not fail on bad rules file!"

                    # Runtime rule evaluation error => deny (never falls through to later rules)
                    orig_rules = gw_main.RULES
                    try:
                        gw_main.RULES = [
                            {"id": "broken-runtime-rule", "condition": "action.type in 123", "verdict": "auto-approve"},
                            {"id": "readonly-auto-approve", "condition": "action.type in ['read_logs']", "verdict": "auto-approve"},
                        ]
                        err_eval = gw_client.post("/evaluate", json={"action_type": "read_logs", "payload": {}}).json()
                        assert err_eval["verdict"] == "deny", f"Expected deny on rule eval error, got {err_eval}"
                        assert "rule-eval-error" in err_eval["deciding_rule"]
                    finally:
                        gw_main.RULES = orig_rules

                    print("[PASS] Test 4: Gateway refuses bad rules files at startup and denies on rule evaluation errors")

                    # ----------------------------------------------------------
                    # Test 5: REAL Docker execution, auto-rebuild, state mutation & docker inspect
                    # ----------------------------------------------------------
                    os.environ["AEGIS_SANDBOX_MODE"] = "docker"
                    import docker
                    real_client = docker.from_env()
                    real_client.ping()

                    # Force rebuild if stale, verify hash matches after build
                    executor.ensure_sandbox_image(real_client, sandbox_dir=executor.SANDBOX_DIR, image_tag=executor.IMAGE_TAG)

                    docker_inc = "inc-real-docker-1"
                    faults.inject_memory_pressure(docker_inc)
                    before_docker = stub_metrics.read_state(docker_inc)

                    # Spy on ContainerCollection.run to run docker inspect BEFORE finally removes container
                    import docker.models.containers as docker_containers
                    inspected_snapshots = []
                    orig_containers_run = docker_containers.ContainerCollection.run

                    class _ContainerProxy:
                        def __init__(self, inner):
                            self._inner = inner
                        def wait(self, timeout=10):
                            res = self._inner.wait(timeout=timeout)
                            raw = subprocess.check_output(["docker", "inspect", self._inner.id], text=True)
                            inspected_snapshots.append((self._inner.id, json.loads(raw)[0]))
                            return res
                        def remove(self, force=False):
                            return self._inner.remove(force=force)

                    def spy_run(collection_self, *args, **kwargs):
                        c = orig_containers_run(collection_self, *args, **kwargs)
                        return _ContainerProxy(c)

                    with (
                        patch("docker.from_env", return_value=real_client),
                        patch.object(docker_containers.ContainerCollection, "run", autospec=True, side_effect=spy_run),
                    ):
                        # 5a) Non-matching action inside REAL Docker must NOT fix memory_pressure
                        miss_res = executor.execute_action_in_sandbox("throttle_process", incident_id=docker_inc)
                        assert miss_res["success"] is True and miss_res["mode"] == "docker", miss_res
                        assert stub_metrics.read_state(docker_inc) == before_docker, (
                            f"Non-matching Docker action mutated state: {stub_metrics.read_state(docker_inc)}"
                        )

                        # 5b) Matching action inside REAL Docker fixes memory_pressure -> healthy
                        hit_res = executor.execute_action_in_sandbox("restart_service", incident_id=docker_inc)
                        assert hit_res["success"] is True and hit_res["mode"] == "docker", hit_res
                        after_docker = stub_metrics.read_state(docker_inc)
                        assert after_docker["status"] == "healthy", after_docker
                        assert after_docker["fault"] is None
                        assert after_docker["log_lines"] == stub_metrics.HEALTHY_LOG_LINES

                    assert len(inspected_snapshots) == 2, f"Expected 2 docker inspect captures, got {len(inspected_snapshots)}"
                    cid, info = inspected_snapshots[-1]

                    # Verify container was actually removed by finally
                    remaining = subprocess.check_output(
                        ["docker", "ps", "-a", "--filter", f"id={cid}", "--format", "{{.ID}}"],
                        text=True,
                    ).strip()
                    assert remaining == "", f"Container {cid} still exists after removal!"

                    # Verify hardening fields via real docker inspect output
                    cfg = info["Config"]
                    hcfg = info["HostConfig"]
                    mounts = info["Mounts"]

                    assert cfg["User"] == "10001:10001"
                    assert hcfg["Memory"] == 128 * 1024 * 1024
                    assert hcfg["NanoCpus"] == 500_000_000
                    assert hcfg["PidsLimit"] == 64
                    assert hcfg["CapDrop"] == ["ALL"]
                    assert "no-new-privileges:true" in (hcfg.get("SecurityOpt") or [])
                    assert hcfg["ReadonlyRootfs"] is True
                    assert cfg["NetworkDisabled"] is True
                    assert len(mounts) == 1
                    src_norm = os.path.normcase(mounts[0]["Source"])
                    expected_norm = os.path.normcase(os.path.abspath(temp_runtime))
                    tmp_token = os.path.normcase(os.path.basename(tmpdir))
                    assert src_norm == expected_norm or (tmp_token in src_norm and src_norm.endswith("runtime")), (
                        f"Unexpected mount source: {mounts[0]['Source']} (expected {temp_runtime})"
                    )
                    assert mounts[0]["Destination"] == "/data"
                    assert mounts[0]["RW"] is True

                    inspect_summary = {
                        "User": cfg["User"],
                        "Memory": hcfg["Memory"],
                        "MemorySwap": hcfg["MemorySwap"],
                        "NanoCpus": hcfg["NanoCpus"],
                        "PidsLimit": hcfg["PidsLimit"],
                        "CapDrop": hcfg["CapDrop"],
                        "SecurityOpt": hcfg["SecurityOpt"],
                        "ReadonlyRootfs": hcfg["ReadonlyRootfs"],
                        "NetworkDisabled": cfg["NetworkDisabled"],
                        "Mounts": [{"Source": m["Source"], "Destination": m["Destination"], "RW": m["RW"]} for m in mounts],
                    }
                    print("[PASS] Test 5: Real Docker test (miss unchanged, match healthy) & docker inspect verified:")
                    print("DOCKER_INSPECT=" + json.dumps(inspect_summary))
        finally:
            gc.collect()
            if orig_sqlite is None:
                os.environ.pop("SQLITE_DB_PATH", None)
            else:
                os.environ["SQLITE_DB_PATH"] = orig_sqlite
            if orig_key is None:
                os.environ.pop("AEGIS_APPROVAL_KEY", None)
            else:
                os.environ["AEGIS_APPROVAL_KEY"] = orig_key
            if orig_mode is None:
                os.environ.pop("AEGIS_SANDBOX_MODE", None)
            else:
                os.environ["AEGIS_SANDBOX_MODE"] = orig_mode

    print("\nALL 5 SAFETY & HARDENED DOCKER TESTS PASSED!")


if __name__ == "__main__":
    run_safety_tests()
