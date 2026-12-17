import os
import json
import copy
import hashlib
from typing import Dict, Any
from dotenv import load_dotenv
from filelock import FileLock

from sandbox.execute_action import apply_action_to_state_file, BASELINE_DEGRADED_STATE

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

RUNTIME_DIR = os.path.join(ROOT_DIR, "target_system", "runtime")
STATE_HOST_PATH = os.path.join(RUNTIME_DIR, "state.json")
SANDBOX_DIR = os.path.join(ROOT_DIR, "sandbox")
IMAGE_TAG = "aegis-sandbox:latest"
SANDBOX_HASH_LABEL = "aegis.sandbox.hash"


def compute_sandbox_hash(sandbox_dir: str = SANDBOX_DIR) -> str:
    """Computes deterministic SHA-256 over sandbox image build files."""
    hasher = hashlib.sha256()
    for fname in sorted(os.listdir(sandbox_dir)):
        if fname == "__pycache__" or fname.endswith(".pyc"):
            continue
        fpath = os.path.join(sandbox_dir, fname)
        if not os.path.isfile(fpath):
            continue
        hasher.update(fname.encode("utf-8"))
        with open(fpath, "rb") as fp:
            hasher.update(fp.read())
    return hasher.hexdigest()


def ensure_sandbox_image(
    client,
    sandbox_dir: str = SANDBOX_DIR,
    image_tag: str = IMAGE_TAG,
) -> bool:
    """Rebuilds image if missing or if any sandbox file hash changed. Returns True if rebuilt."""
    expected_hash = compute_sandbox_hash(sandbox_dir)
    needs_build = False
    try:
        img = client.images.get(image_tag)
        labels = getattr(img, "labels", None) or {}
        if labels.get(SANDBOX_HASH_LABEL) != expected_hash:
            needs_build = True
    except Exception:
        needs_build = True

    if needs_build:
        client.images.build(
            path=sandbox_dir,
            tag=image_tag,
            rm=True,
            forcerm=True,
            labels={SANDBOX_HASH_LABEL: expected_hash},
        )
        return True
    return False


def _ensure_state_file_exists(state_path: str, incident_id: str):
    runtime_dir = os.path.dirname(os.path.abspath(state_path))
    os.makedirs(runtime_dir, exist_ok=True)
    if not os.path.exists(state_path):
        with FileLock(state_path + ".lock", timeout=10.0):
            if not os.path.exists(state_path):
                with open(state_path, "w", encoding="utf-8") as f:
                    json.dump({incident_id: copy.deepcopy(BASELINE_DEGRADED_STATE)}, f, indent=2)


def execute_action_in_sandbox(action_type: str, incident_id: str = "default") -> Dict[str, Any]:
    """
    Executes action in 'docker' (default) or 'host' mode based on AEGIS_SANDBOX_MODE.
    In 'docker' mode, unavailable Docker or container failures return failure (never falls back to host).
    Containers are hardened and always removed in finally, including on timeout.
    """
    mode = (os.getenv("AEGIS_SANDBOX_MODE") or "docker").strip().lower()
    if mode not in ("docker", "host"):
        return {
            "success": False,
            "mode": mode,
            "exit_code": None,
            "error": f"Invalid AEGIS_SANDBOX_MODE '{mode}'. Expected 'docker' or 'host'.",
        }

    if mode == "host":
        try:
            _ensure_state_file_exists(STATE_HOST_PATH, incident_id)
            apply_action_to_state_file(
                action_type=action_type,
                state_file=STATE_HOST_PATH,
                lock_file=STATE_HOST_PATH + ".lock",
                incident_id=incident_id,
            )
            return {"success": True, "mode": "host", "exit_code": 0, "error": None}
        except Exception as e:
            return {"success": False, "mode": "host", "exit_code": None, "error": f"Host sandbox execution failed: {e}"}

    container = None
    try:
        import docker
        client = docker.from_env()
        client.ping()
        ensure_sandbox_image(client, sandbox_dir=SANDBOX_DIR, image_tag=IMAGE_TAG)

        _ensure_state_file_exists(STATE_HOST_PATH, incident_id)
        runtime_dir = os.path.abspath(os.path.dirname(os.path.abspath(STATE_HOST_PATH)))
        volumes = {
            runtime_dir: {
                "bind": "/data",
                "mode": "rw",
            }
        }

        container = client.containers.run(
            image=IMAGE_TAG,
            environment={"ACTION_TYPE": action_type, "INCIDENT_ID": incident_id},
            volumes=volumes,
            network_disabled=True,
            read_only=True,
            user="10001:10001",
            mem_limit="128m",
            memswap_limit="128m",
            nano_cpus=500_000_000,
            pids_limit=64,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            detach=True,
            auto_remove=False,
        )

        res = container.wait(timeout=10)
        exit_code = res.get("StatusCode", 0) if isinstance(res, dict) else int(res)
        if exit_code == 0:
            return {"success": True, "mode": "docker", "exit_code": 0, "error": None}
        return {
            "success": False,
            "mode": "docker",
            "exit_code": exit_code,
            "error": f"Container exited with code {exit_code}",
        }
    except Exception as e:
        return {"success": False, "mode": "docker", "exit_code": None, "error": f"Docker sandbox error: {e}"}
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass
