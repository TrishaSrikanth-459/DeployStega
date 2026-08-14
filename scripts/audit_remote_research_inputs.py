#!/usr/bin/env python3
"""Fail-closed input audit for the zero-cost remote research workflow."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

from restore_capacity_bundle import sha256_file as bundle_sha256_file
from restore_capacity_bundle import verify_extracted_tree


PROJECT_ROOT = Path(__file__).resolve().parent.parent
REQUIRED_ARMS = {"no_payload", "random_selection", "deploystega", "huffman_gpt2", "mec"}
HISTORICAL_ROOT = PROJECT_ROOT / "datasets" / "deploystega_bench_public_20260606"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def git(*args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=PROJECT_ROOT, text=True
    ).strip()


def _resolve(base: Path, raw: str) -> Path:
    path = Path(raw)
    return path.resolve() if path.is_absolute() else (base / path).resolve()


def _inside_project(path: Path) -> bool:
    try:
        path.resolve().relative_to(PROJECT_ROOT.resolve())
        return True
    except ValueError:
        return False


def audit_matrix(path: Path, *, development_v3: bool = False) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"matrix does not exist: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if int(value.get("schema_version") or 0) != 1:
        raise ValueError(f"matrix schema_version must be 1: {path}")
    arms = value.get("arms")
    if not isinstance(arms, dict):
        raise ValueError(f"matrix arms must be an object: {path}")
    required = {"no_payload", "deploystega"} if development_v3 else REQUIRED_ARMS
    missing = sorted(required - set(arms))
    if missing:
        raise ValueError(f"matrix is missing primary arms {missing}: {path}")
    if development_v3:
        if set(arms) != required:
            raise ValueError("v3 development matrix must contain exactly two arms")
        if (
            value.get("evidence_label")
            != "trace_permutation_v3_development_tuning_only"
            or value.get("paper_claim_eligible") is not False
        ):
            raise ValueError("v3 development matrix evidence label is invalid")
    benign_dir = _resolve(path.parent, str(value["benign_dir"]))
    if not benign_dir.is_dir():
        raise FileNotFoundError(f"benign directory does not exist: {benign_dir}")
    benign_files = sorted(benign_dir.glob("*.jsonl"))
    if not benign_files:
        raise ValueError(f"benign directory contains no JSONL files: {benign_dir}")
    arm_report: dict[str, Any] = {}
    for name, arm in sorted(arms.items()):
        covert_dir = _resolve(path.parent, str(arm["covert_dir"]))
        covert_files = sorted(covert_dir.glob("*.jsonl")) if covert_dir.is_dir() else []
        if [item.name for item in covert_files] != [item.name for item in benign_files]:
            raise ValueError(f"arm {name!r} does not have the common carrier filenames")
        payload = arm.get("payload_manifest")
        payload_path = _resolve(path.parent, str(payload)) if payload else None
        if name != "no_payload" and (payload_path is None or not payload_path.is_file()):
            raise FileNotFoundError(f"arm {name!r} has no payload manifest")
        arm_report[name] = {
            "covert_dir": str(covert_dir),
            "jsonl_files": len(covert_files),
            "payload_manifest": str(payload_path) if payload_path else None,
            "payload_manifest_sha256": sha256_file(payload_path) if payload_path else None,
        }
    return {
        "matrix": str(path),
        "matrix_sha256": sha256_file(path),
        "benign_dir": str(benign_dir),
        "carrier_files": len(benign_files),
        "arms": arm_report,
    }


def audit_capacity(path: Path, *, development_v3: bool = False) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"capacity manifest does not exist: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if int(value.get("schema_version") or 0) != 1:
        raise ValueError("capacity manifest schema_version must be 1")
    settings = value.get("settings")
    if not isinstance(settings, list) or not settings:
        raise ValueError("capacity manifest settings must be a non-empty list")
    if development_v3 and (
        value.get("analysis_type")
        != "trace_permutation_v3_development_capacity_sweep"
        or value.get("evidence_stage") != "development_only"
        or value.get("paper_claim_eligible") is not False
        or value.get("final_partition_acquired") is not False
    ):
        raise ValueError("v3 development capacity manifest claim gates are invalid")
    return {
        "capacity_manifest": str(path),
        "capacity_manifest_sha256": sha256_file(path),
        "settings": [
            {
                "useful_payload_bits": int(setting["useful_payload_bits"]),
                **audit_matrix(
                    _resolve(path.parent, str(setting["matrix"])),
                    development_v3=development_v3,
                ),
            }
            for setting in settings
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=(
            "audit",
            "historical_smoke",
            "historical_full",
            "matched",
            "capacity",
            "permutation_development",
        ),
        required=True,
    )
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--bundle-report", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    head = git("rev-parse", "HEAD")
    status = git("status", "--porcelain")
    if status:
        raise ValueError("remote evaluation requires a clean checkout")
    report: dict[str, Any] = {
        "schema_version": 1,
        "mode": args.mode,
        "source_commit": head,
        "clean_checkout": True,
        "cost_guard": {
            "runner": "GitHub-hosted standard ubuntu-latest",
            "paid_services_required": False,
            "external_model_api_required": False,
            "account_budget_enforcement": "external account-level $0 Actions budget",
        },
        "claim_gates": {
            "observed_receiver_telemetry_available": False,
            "permission_matched_legitimate_dyads_available": False,
            "spent_august_2025_final_reuse_allowed": False,
        },
    }
    if args.mode.startswith("historical") or args.mode == "audit":
        benign = HISTORICAL_ROOT / "benign_traces"
        covert = HISTORICAL_ROOT / "covert_traces"
        index = HISTORICAL_ROOT / "dataset_index.json"
        report["historical_public_benchmark"] = {
            "benign_files": len(list(benign.glob("*.jsonl"))),
            "covert_files": len(list(covert.glob("*.jsonl"))),
            "dataset_index_sha256": sha256_file(index),
            "evidence_label": "historical_reanalysis_not_corrected_matched_evidence",
        }
        if report["historical_public_benchmark"]["benign_files"] != 500:
            raise ValueError("historical benchmark must contain exactly 500 benign traces")
        if report["historical_public_benchmark"]["covert_files"] != 500:
            raise ValueError("historical benchmark must contain exactly 500 covert traces")
    if args.mode in {"matched", "capacity", "permutation_development"}:
        if args.manifest is None:
            parser.error("--manifest is required for matched/capacity mode")
        manifest = args.manifest.resolve()
        if _inside_project(manifest):
            relative = manifest.relative_to(PROJECT_ROOT.resolve())
            git("ls-files", "--error-unmatch", str(relative))
        else:
            if args.bundle_report is None or not args.bundle_report.is_file():
                raise ValueError(
                    "external matched/capacity manifests require --bundle-report"
                )
            bundle_report = json.loads(args.bundle_report.read_text(encoding="utf-8"))
            if bundle_report.get("status") != "pass":
                raise ValueError("bundle restoration report did not pass")
            bundle_root = Path(str(bundle_report["extracted_root"])).resolve()
            try:
                manifest.relative_to(bundle_root)
            except ValueError as exc:
                raise ValueError("external manifest is outside the verified bundle") from exc
            verification = verify_extracted_tree(bundle_root)
            if verification["files_manifest_sha256"] != bundle_report.get(
                "files_manifest_sha256"
            ):
                raise ValueError("bundle report does not match the extracted checksum manifest")
            if bundle_sha256_file(Path(str(bundle_report["archive"]))) != bundle_report.get(
                "archive_sha256"
            ):
                raise ValueError("bundle report does not match the downloaded archive")
            report["verified_external_bundle"] = {
                "archive_sha256": bundle_report["archive_sha256"],
                **verification,
            }
        report["corrected_inputs"] = (
            audit_matrix(manifest)
            if args.mode == "matched"
            else audit_capacity(
                manifest,
                development_v3=args.mode == "permutation_development",
            )
        )
    elif args.manifest is not None or args.bundle_report is not None:
        raise ValueError("--manifest is only valid for matched/capacity mode")

    report["status"] = "pass"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
