#!/usr/bin/env python3
"""Merge four audited five-arm additions without altering frozen v5 files."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.run_matched_baselines import REQUIRED_PRIMARY_ARMS, _validate_matrix  # noqa: E402

EXPECTED_CAPACITIES = (32, 64, 128, 256)
ALLOWED_ADDITION_TOP_LEVEL = {
    "arms",
    "completion_report.json",
    "matrix_five_arm.json",
    "source_deploystega_redecode.json",
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_digest(root: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    files = sorted(path for path in root.rglob("*") if path.is_file())
    for path in files:
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8") + b"\0")
        digest.update(_sha256_file(path).encode("ascii") + b"\n")
    return digest.hexdigest(), len(files)


def _copy_additions(source: Path, target: Path) -> int:
    if any(path.is_symlink() for path in source.rglob("*")):
        raise ValueError(f"addition may not contain symlinks: {source}")
    unexpected = {path.name for path in source.iterdir()} - ALLOWED_ADDITION_TOP_LEVEL
    if unexpected:
        raise ValueError(f"unexpected top-level addition paths: {sorted(unexpected)}")
    copied = 0
    for path in sorted(item for item in source.rglob("*") if item.is_file()):
        relative = path.relative_to(source)
        destination = target / relative
        if destination.exists():
            raise ValueError(f"addition would overwrite frozen file: {relative}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)
        copied += 1
    return copied


def merge(
    *,
    frozen_root: Path,
    additions_root: Path,
    output_root: Path,
    source_archive_sha256: str,
) -> dict[str, Any]:
    if output_root.exists() and any(output_root.iterdir()):
        raise ValueError(f"output root is not empty: {output_root}")
    frozen_manifest = json.loads(
        (frozen_root / "capacity_manifest.json").read_text(encoding="utf-8")
    )
    frozen_settings = {
        int(row["useful_payload_bits"]): row
        for row in frozen_manifest.get("settings") or []
    }
    if set(frozen_settings) != set(EXPECTED_CAPACITIES):
        raise ValueError("frozen root does not contain the four locked capacities")
    addition_directories = {
        int(path.name.removeprefix("capacity_").removesuffix("_bits")): path
        for path in additions_root.glob("capacity_*_bits")
        if path.is_dir()
    }
    if set(addition_directories) != set(EXPECTED_CAPACITIES):
        raise ValueError("additions must contain exactly one directory per locked capacity")

    frozen_digest, frozen_files = _tree_digest(frozen_root)
    shutil.copytree(frozen_root, output_root, dirs_exist_ok=False)
    reports = []
    settings = []
    copied_files = 0
    for capacity in EXPECTED_CAPACITIES:
        setting_root = output_root / f"capacity_{capacity:06d}_bits"
        addition = addition_directories[capacity]
        report = json.loads(
            (addition / "completion_report.json").read_text(encoding="utf-8")
        )
        if (
            report.get("status") != "pass"
            or int(report.get("capacity_bits") or 0) != capacity
            or report.get("source_archive_sha256") != source_archive_sha256
            or report.get("paper_claim_eligible") is not False
        ):
            raise ValueError(f"invalid completion report for capacity {capacity}")
        copied_files += _copy_additions(addition, setting_root)
        matrix_path = setting_root / "matrix_five_arm.json"
        matrix = json.loads(matrix_path.read_text(encoding="utf-8"))
        if set(matrix.get("arms") or {}) != REQUIRED_PRIMARY_ARMS:
            raise ValueError(f"capacity {capacity} does not contain exactly five arms")
        _benign, _arms, validation = _validate_matrix(
            matrix, manifest_dir=setting_root, allow_incomplete=False
        )
        expected_slots = int(frozen_settings[capacity]["payload_slots"])
        if (
            validation["common_carrier_files"] != int(frozen_manifest["carrier_files"])
            or validation["useful_payload_bit_values"] != [capacity]
            or validation["payload_slot_values"] != [expected_slots]
            or validation["capacity_matched"] is not True
            or validation["structure_matched"] is not True
        ):
            raise ValueError(f"capacity {capacity} fails the complete matched contract")
        reports.append(report)
        settings.append(
            {
                "useful_payload_bits": capacity,
                "payload_slots": expected_slots,
                "matrix": f"capacity_{capacity:06d}_bits/matrix_five_arm.json",
            }
        )

    # Every source file must remain byte-identical after additions are merged.
    for path in (item for item in frozen_root.rglob("*") if item.is_file()):
        relative = path.relative_to(frozen_root)
        if _sha256_file(path) != _sha256_file(output_root / relative):
            raise ValueError(f"frozen source file changed during merge: {relative}")

    manifest = {
        "schema_version": 1,
        "analysis_type": "five_arm_capacity_matched_development_sweep",
        "input_stage": "development",
        "evidence_stage": "development_only",
        "paper_claim_eligible": False,
        "final_partition_acquired": False,
        "source_archive_sha256": source_archive_sha256,
        "source_capacity_manifest_sha256": _sha256_file(
            frozen_root / "capacity_manifest.json"
        ),
        "frozen_source_tree_sha256": frozen_digest,
        "frozen_source_files": frozen_files,
        "carrier_files": int(frozen_manifest["carrier_files"]),
        "artifact_class": str(frozen_manifest["artifact_class"]),
        "candidate_count": int(frozen_manifest["candidate_count"]),
        "seed": int(frozen_manifest["seed"]),
        "deploystega_protocol": "trace-permutation-v3",
        "required_arms": sorted(REQUIRED_PRIMARY_ARMS),
        "settings": settings,
    }
    manifest_path = output_root / "capacity_manifest_five_arm.json"
    if manifest_path.exists():
        raise ValueError("frozen root unexpectedly contains the five-arm manifest")
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    result = {
        "schema_version": 1,
        "status": "pass",
        "evidence_stage": "development_only",
        "paper_claim_eligible": False,
        "source_archive_sha256": source_archive_sha256,
        "frozen_source_tree_sha256": frozen_digest,
        "frozen_source_files_verified": frozen_files,
        "addition_files_copied": copied_files,
        "capacities": list(EXPECTED_CAPACITIES),
        "required_arms": sorted(REQUIRED_PRIMARY_ARMS),
        "all_contracts_passed": True,
        "completion_reports": reports,
        "capacity_manifest": str(manifest_path),
    }
    (output_root / "five_arm_merge_report.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8"
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frozen-root", type=Path, required=True)
    parser.add_argument("--additions-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--source-archive-sha256", required=True)
    args = parser.parse_args()
    result = merge(
        frozen_root=args.frozen_root.resolve(),
        additions_root=args.additions_root.resolve(),
        output_root=args.output_root.resolve(),
        source_archive_sha256=args.source_archive_sha256,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
