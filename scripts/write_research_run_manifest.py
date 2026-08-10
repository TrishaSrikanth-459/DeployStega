#!/usr/bin/env python3
"""Write an immutable provenance manifest for completed research artifacts."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _files(path: Path) -> Iterable[Path]:
    if path.is_file():
        yield path
    elif path.is_dir():
        yield from sorted(item for item in path.rglob("*") if item.is_file())
    else:
        raise ValueError(f"artifact does not exist: {path}")


def _artifact_record(path: Path) -> dict[str, Any]:
    resolved = path.resolve()
    files = list(_files(resolved))
    if not files:
        raise ValueError(f"artifact directory contains no files: {resolved}")
    entries = []
    aggregate = hashlib.sha256()
    for file_path in files:
        relative = file_path.name if resolved.is_file() else file_path.relative_to(resolved).as_posix()
        file_digest = _sha256(file_path)
        aggregate.update(relative.encode("utf-8"))
        aggregate.update(bytes.fromhex(file_digest))
        entries.append(
            {
                "path": relative,
                "sha256": file_digest,
                "bytes": file_path.stat().st_size,
            }
        )
    return {
        "path": str(resolved),
        "kind": "file" if resolved.is_file() else "directory",
        "tree_sha256": aggregate.hexdigest(),
        "files": entries,
    }


def _git(args: list[str]) -> str:
    return subprocess.check_output(
        ["git", "-C", str(PROJECT_ROOT), *args],
        text=True,
    ).strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", type=Path, action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="diagnostics only; primary paper runs must use a clean commit",
    )
    args = parser.parse_args()

    if args.output.exists():
        parser.error(f"refusing to overwrite existing manifest: {args.output}")
    commit = _git(["rev-parse", "HEAD"])
    status = _git(["status", "--porcelain"])
    dirty = bool(status)
    if dirty and not args.allow_dirty:
        parser.error("repository is dirty; commit the exact research state first")

    packages = {
        distribution.metadata["Name"]: distribution.version
        for distribution in importlib.metadata.distributions()
        if distribution.metadata.get("Name")
    }
    manifest = {
        "schema_version": 1,
        "git": {
            "commit": commit,
            "dirty": dirty,
            "status": status.splitlines() if dirty else [],
        },
        "runtime": {
            "python": sys.version,
            "platform": platform.platform(),
            "packages": dict(sorted(packages.items(), key=lambda item: item[0].casefold())),
        },
        "artifacts": [_artifact_record(path) for path in args.artifact],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
