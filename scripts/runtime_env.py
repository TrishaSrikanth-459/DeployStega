"""Runtime environment helpers for local experiment scripts."""
from __future__ import annotations

import os
from pathlib import Path


def load_env_file(project_root: Path, filename: str = ".env") -> None:
    env_path = project_root / filename
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if key and key not in os.environ:
            os.environ[key] = value


def apply_memory_limit(default_gb: float = 16.0) -> None:
    raw_limit = os.environ.get("DEPLOYSTEGA_MAX_RAM_GB", str(default_gb)).strip()
    if not raw_limit:
        return
    try:
        limit_bytes = int(float(raw_limit) * 1024 * 1024 * 1024)
    except ValueError:
        print(f"[warn] Ignoring invalid DEPLOYSTEGA_MAX_RAM_GB={raw_limit!r}", flush=True)
        return

    try:
        import resource
    except Exception:
        print("[warn] resource module unavailable; memory limit not applied", flush=True)
        return

    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    new_soft = limit_bytes if soft in (-1, resource.RLIM_INFINITY) else min(soft, limit_bytes)
    new_hard = hard
    if hard not in (-1, resource.RLIM_INFINITY):
        new_hard = max(new_soft, min(hard, limit_bytes))
    try:
        resource.setrlimit(resource.RLIMIT_AS, (new_soft, new_hard))
        print(f"[runtime] Memory address-space limit: {new_soft / (1024 ** 3):.1f} GiB", flush=True)
    except Exception as exc:
        print(f"[warn] Could not apply memory limit: {exc}", flush=True)
