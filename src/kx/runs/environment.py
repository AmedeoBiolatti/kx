"""Execution environment of a run, recorded for reproducibility."""

from __future__ import annotations

import hashlib
import json
import platform
import socket
import subprocess
import sys
from importlib import metadata
from pathlib import Path


def packages() -> list[str]:
    seen = {}
    for d in metadata.distributions():
        name = d.metadata["Name"]
        if name and name.lower() not in seen:
            seen[name.lower()] = f"{name}=={d.version}"
    return sorted(seen.values(), key=str.lower)


def gpus() -> list[str]:
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()] if r.returncode == 0 else []


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def repeat_key(env):
    """Runs with different input bytes or working directories cannot be seed repeats."""
    if not isinstance(env, dict) or not env.get("replay"):
        return None
    plan = env["replay"]
    try:
        files = sorted((i.get("uid", "data"), i["path"], i["sha256"]) for i in plan["inputs"])
        code = [i["sha256"] for i in plan["code"]]
        return _sha(json.dumps([plan["cwd"], plan["data"], files, code, env.get("uv_lock")]).encode())
    except (KeyError, TypeError, AttributeError):
        return "unknown"


def record_runtime(directory: Path):
    """Capture the Python that calls kx inside exec. The launcher can be a different venv or machine."""
    from kx.runs.objects import atomic_json
    path = directory / "env/runtime.json"
    if path.exists():
        return
    try:
        pkgs = packages()
        atomic_json(path, {"python": sys.version.split()[0], "platform": platform.platform(),
                           "packages": _sha("\n".join(pkgs).encode()), "installed": pkgs})
    except (OSError, ValueError):
        pass  # missing environment details shouldn't prevent a command from logging its result


def capture(root: Path) -> tuple[dict, list[str]]:
    """(summary stored with the run, full package list written to the run dir)."""
    pkgs = packages()
    lock = root / "uv.lock"
    summary = {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "platform": platform.platform(),
        "host": socket.gethostname(),
        "packages": _sha("\n".join(pkgs).encode()),
        "uv_lock": _sha(lock.read_bytes()) if lock.exists() else None,
        "gpus": gpus(),
    }
    return summary, pkgs
