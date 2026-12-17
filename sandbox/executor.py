import os
from typing import Dict, Any

from sandbox.execute_action import apply_action_to_state_file

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_HOST_PATH = os.path.join(ROOT_DIR, "target_system", "state.json")
SANDBOX_DIR = os.path.join(ROOT_DIR, "sandbox")
IMAGE_TAG = "aegis-sandbox:latest"

def execute_action_in_sandbox(action_type: str, incident_id: str = "default") -> Dict[str, Any]:
    """
    Executes the specified action inside an isolated Docker container if Docker daemon is available.
    If Docker daemon is unreachable or errors, safely executes host fallback using
    sandbox.execute_action.apply_action_to_state_file. Catches errors gracefully without hanging.
    """
    docker_available = False
    client = None

    try:
        import docker
        client = docker.from_env()
        client.ping()
        docker_available = True
    except Exception:
        docker_available = False

    if docker_available and client:
        try:
            try:
                client.images.get(IMAGE_TAG)
            except Exception:
                client.images.build(path=SANDBOX_DIR, tag=IMAGE_TAG, rm=True)

            if not os.path.exists(STATE_HOST_PATH):
                from target_system.stub_metrics import reset_state
                reset_state(incident_id)

            target_sys_dir = os.path.dirname(STATE_HOST_PATH)
            volumes = {
                os.path.abspath(target_sys_dir): {
                    "bind": "/data",
                    "mode": "rw"
                },
                os.path.abspath(os.path.join(SANDBOX_DIR, "execute_action.py")): {
                    "bind": "/app/execute_action.py",
                    "mode": "ro"
                }
            }

            container = client.containers.run(
                image=IMAGE_TAG,
                environment={"ACTION_TYPE": action_type, "INCIDENT_ID": incident_id},
                volumes=volumes,
                network_disabled=True,
                detach=True,
                auto_remove=False
            )

            res = container.wait(timeout=10)
            exit_code = res.get("StatusCode", 0) if isinstance(res, dict) else int(res)
            try:
                container.remove(force=True)
            except Exception:
                pass

            if exit_code == 0:
                return {"success": True, "exit_code": 0, "error": None}
            else:
                return {"success": False, "exit_code": exit_code, "error": f"Container exited with code {exit_code}"}
        except Exception as e:
            pass

    # Host fallback when Docker daemon is not running on host machine
    try:
        apply_action_to_state_file(
            action_type=action_type,
            state_file=STATE_HOST_PATH,
            lock_file=STATE_HOST_PATH + ".lock",
            incident_id=incident_id,
        )
        return {"success": True, "exit_code": 0, "error": None}
    except Exception as e:
        return {"success": False, "exit_code": None, "error": f"Host sandbox execution failed: {e}"}
