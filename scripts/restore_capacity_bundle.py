#!/usr/bin/env python3
"""Safely restore and verify an immutable capacity-input archive."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_relative(raw: str) -> Path:
    value = PurePosixPath(raw)
    if value.is_absolute() or not value.parts or ".." in value.parts:
        raise ValueError(f"unsafe archive path: {raw!r}")
    return Path(*value.parts)


def _checksum_ledger(root: Path) -> Path:
    canonical = root / "files.sha256"
    if canonical.is_file():
        return canonical
    versioned = sorted(
        path for path in root.glob("*-files.sha256") if path.is_file()
    )
    if not versioned:
        raise FileNotFoundError(
            f"bundle has no files.sha256 or single *-files.sha256 ledger: {root}"
        )
    if len(versioned) != 1:
        raise ValueError(
            "bundle has ambiguous versioned checksum ledgers: "
            + ", ".join(path.name for path in versioned)
        )
    return versioned[0]


def verify_extracted_tree(root: Path) -> dict[str, Any]:
    root = root.resolve()
    symlinks = [path for path in root.rglob("*") if path.is_symlink()]
    if symlinks:
        raise ValueError(f"verified bundle may not contain symlinks: {symlinks[0]}")
    checksums = _checksum_ledger(root)

    declared: dict[Path, str] = {}
    for line_number, raw_line in enumerate(
        checksums.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not raw_line.strip():
            continue
        try:
            expected, raw_path = raw_line.split(maxsplit=1)
        except ValueError as exc:
            raise ValueError(
                f"malformed {checksums.name} line {line_number}"
            ) from exc
        expected = expected.lower()
        if not SHA256_RE.fullmatch(expected):
            raise ValueError(
                f"invalid SHA-256 on {checksums.name} line {line_number}"
            )
        relative = _safe_relative(raw_path.lstrip("*"))
        if relative in declared:
            raise ValueError(f"duplicate checksum path: {relative}")
        declared[relative] = expected

    if not declared:
        raise ValueError(f"{checksums.name} declares no files")

    actual_files = {
        path.relative_to(root)
        for path in root.rglob("*")
        if path.is_file() and path != checksums
    }
    if actual_files != set(declared):
        missing = sorted(str(path) for path in set(declared) - actual_files)
        extra = sorted(str(path) for path in actual_files - set(declared))
        raise ValueError(f"bundle file-set mismatch; missing={missing[:5]} extra={extra[:5]}")

    for relative, expected in declared.items():
        observed = sha256_file(root / relative)
        if observed != expected:
            raise ValueError(
                f"bundle checksum mismatch for {relative}: expected {expected}, got {observed}"
            )

    manifests = sorted(
        str(path.relative_to(root))
        for path in root.rglob("capacity_manifest.json")
        if path.is_file()
    )
    return {
        "files_manifest": str(checksums),
        "files_manifest_sha256": sha256_file(checksums),
        "verified_files": len(declared),
        "capacity_manifests": manifests,
    }


def restore_archive(
    archive: Path, expected_sha256: str, output_root: Path
) -> dict[str, Any]:
    archive = archive.resolve()
    expected_sha256 = expected_sha256.lower()
    if not SHA256_RE.fullmatch(expected_sha256):
        raise ValueError("--expected-sha256 must be exactly 64 lowercase hex characters")
    observed_sha256 = sha256_file(archive)
    if observed_sha256 != expected_sha256:
        raise ValueError(
            f"archive SHA-256 mismatch: expected {expected_sha256}, got {observed_sha256}"
        )

    output_root = output_root.resolve()
    if output_root.exists() and any(output_root.iterdir()):
        raise ValueError(f"output root must be absent or empty: {output_root}")
    output_root.mkdir(parents=True, exist_ok=True)

    try:
        with tarfile.open(archive, "r:gz") as handle:
            for member in handle.getmembers():
                _safe_relative(member.name)
                if not (member.isdir() or member.isfile()):
                    raise ValueError(
                        f"bundle may contain only regular files and directories: {member.name}"
                    )
            handle.extractall(output_root)
        verification = verify_extracted_tree(output_root)
    except Exception:
        shutil.rmtree(output_root, ignore_errors=True)
        raise

    return {
        "schema_version": 1,
        "status": "pass",
        "archive": str(archive),
        "archive_sha256": observed_sha256,
        "extracted_root": str(output_root),
        **verification,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()

    report = restore_archive(args.archive, args.expected_sha256, args.output_root)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
