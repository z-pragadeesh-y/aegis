"""Shared constants and Docker/Compose helpers for the Aegis real Docker lab."""

import hashlib
import os
import subprocess
from typing import Any, Dict, List, Optional

import docker

LAB_DIR = os.path.dirname(os.path.abspath(__file__))
COMPOSE_FILE = os.path.join(LAB_DIR, "docker-compose.yml")
COMPOSE_PROJECT = "aegis-lab"
NETWORK_NAME = f"{COMPOSE_PROJECT}_lab_net"
GROUND_TRUTH_PATH = os.path.join(LAB_DIR, "ground_truth.json")

IMAGE_V1 = "aegis-lab:v1"
IMAGE_V2 = "aegis-lab:v2"
IMAGE_LATEST = "aegis-lab:latest"

SERVICES = ("web", "orders", "store", "loadgen")
SERVICE_HOST_PORTS: Dict[str, int] = {
    "web": 18080,
    "orders": 18081,
    "store": 18082,
    "loadgen": 18083,
}

LAB_FAULTS = (
    "memory_leak",
    "cpu_burn",
    "slow_dependency",
    "dependency_crash",
    "network_partition",
    "bad_deploy",
)

FORBIDDEN_SNAPSHOT_TERMS = (
    "memory_leak",
    "cpu_burn",
    "slow_dependency",
    "dependency_crash",
    "network_partition",
    "bad_deploy",
    "memory_pressure",
    "cpu_pressure",
    "latency_injection",
    "packet_loss",
    "pod_failure",
    "connection_pool",
    "ground_truth",
)


def get_docker_client() -> docker.DockerClient:
    return docker.from_env()


def _lab_source_hash() -> str:
    h = hashlib.sha256()
    for fname in ("Dockerfile", "app.py"):
        fpath = os.path.join(LAB_DIR, fname)
        with open(fpath, "rb") as f:
            h.update(f.read())
    return h.hexdigest()


def _image_matches_hash(client: docker.DockerClient, tag: str, src_hash: str) -> bool:
    try:
        img = client.images.get(tag)
        labels = (img.attrs.get("Config") or {}).get("Labels") or {}
        return labels.get("aegis.lab.src_hash") == src_hash
    except Exception:
        return False


def ensure_lab_images(force: bool = False) -> None:
    """Build aegis-lab:v1 (also tagged :latest) and aegis-lab:v2 when missing or sources change."""
    client = get_docker_client()
    src_hash = _lab_source_hash()
    try:
        if force or not _image_matches_hash(client, IMAGE_V1, src_hash):
            img_v1, _ = client.images.build(
                path=LAB_DIR,
                tag=IMAGE_V1,
                rm=True,
                buildargs={"APP_VERSION": "v1"},
                labels={"aegis.lab.src_hash": src_hash, "aegis.lab.version": "v1"},
            )
            img_v1.tag("aegis-lab", tag="latest")
        if force or not _image_matches_hash(client, IMAGE_V2, src_hash):
            client.images.build(
                path=LAB_DIR,
                tag=IMAGE_V2,
                rm=True,
                buildargs={"APP_VERSION": "v2"},
                labels={"aegis.lab.src_hash": src_hash, "aegis.lab.version": "v2"},
            )
    finally:
        client.close()


def run_compose(args: List[str], env_overrides: Optional[Dict[str, str]] = None, timeout: int = 120) -> str:
    cmd = ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", COMPOSE_FILE] + args
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    proc = subprocess.run(
        cmd,
        cwd=LAB_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"docker compose {' '.join(args)} failed (rc={proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout


def get_service_container(client: docker.DockerClient, service: str):
    """Locate the container for a Compose service regardless of Compose naming style."""
    matches = client.containers.list(
        all=True,
        filters={
            "label": [
                f"com.docker.compose.project={COMPOSE_PROJECT}",
                f"com.docker.compose.service={service}",
            ]
        },
    )
    if not matches:
        return None
    return matches[0]


def exec_admin(client: docker.DockerClient, service: str, path: str, payload: Optional[Dict[str, Any]] = None) -> str:
    """Invoke loopback-only admin HTTP endpoint inside container via Docker SDK exec."""
    import json

    container = get_service_container(client, service)
    if container is None:
        raise RuntimeError(f"Service container '{service}' not found in project '{COMPOSE_PROJECT}'")
    container.reload()
    if container.status != "running":
        raise RuntimeError(f"Service container '{service}' is not running (status={container.status})")

    body_json = json.dumps(payload or {})
    script = (
        "import urllib.request, sys; "
        f"req = urllib.request.Request('http://127.0.0.1:8099{path}', "
        f"data={body_json!r}.encode('utf-8'), "
        "headers={'Content-Type': 'application/json'}, method='POST'); "
        "resp = urllib.request.urlopen(req, timeout=5); "
        "print(resp.read().decode('utf-8'))"
    )
    res = container.exec_run(["python", "-c", script], demux=False)
    output = (res.output or b"").decode("utf-8", errors="replace").strip()
    if res.exit_code != 0:
        raise RuntimeError(f"Admin exec failed on '{service}' ({path}): exit={res.exit_code}, out={output}")
    return output
