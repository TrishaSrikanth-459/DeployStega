#!/usr/bin/env python3
"""Bind an audited observed-dyad plan to exact trace and provenance bytes.

This tool does not infer permissions, collaboration, ownership, or authorization.
Those facts must already be present in a separately reviewed permission ledger
and schema-v2 observation manifest. The builder fails closed when either record
does not exactly match the proposed evaluation dyads.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

try:
    from scripts.matched_pairwise_detector import (
        PairwiseEvaluationError,
        _is_within,
        _jsonl_directory_digest,
        _load_manifest,
        _sha256,
        _validate_permission_audit,
    )
    from scripts.pairwise_coupling_detector import validate_observation_manifest_v2
except ImportError:  # pragma: no cover - direct script execution
    from matched_pairwise_detector import (
        PairwiseEvaluationError,
        _is_within,
        _jsonl_directory_digest,
        _load_manifest,
        _sha256,
        _validate_permission_audit,
    )
    from pairwise_coupling_detector import validate_observation_manifest_v2


def _resolve(base: Path, value: str) -> Path:
    path = Path(value)
    return path.resolve() if path.is_absolute() else (base / path).resolve()


def _relative_to_output(path: Path, output: Path) -> str:
    return os.path.relpath(path.resolve(), output.parent.resolve())


def _audit_record(match_set: dict[str, Any]) -> dict[str, Any]:
    dyads: dict[str, Any] = {}
    for key in ("benign", "covert"):
        dyad = match_set.get(key)
        if not isinstance(dyad, dict):
            raise PairwiseEvaluationError(f"matched-dyad plan lacks {key} dyad")
        dyads[key] = {
            "dyad_id": str(dyad.get("dyad_id") or ""),
            "sender_identity_id": str(dyad.get("sender_identity_id") or ""),
            "receiver_identity_id": str(dyad.get("receiver_identity_id") or ""),
        }
    window = match_set.get("window")
    if not isinstance(window, dict):
        raise PairwiseEvaluationError("matched-dyad plan lacks a common time window")
    return {
        "match_set_id": str(match_set.get("match_set_id") or ""),
        "split_group": str(match_set.get("split_group") or ""),
        "repository_id": str(match_set.get("repository_id") or ""),
        "window": {"start": float(window.get("start")), "end": float(window.get("end"))},
        "permissions": match_set.get("permissions"),
        **dyads,
    }


def build_manifest(
    *,
    plan_path: Path,
    permission_audit_path: Path,
    observation_manifest_path: Path,
    sender_dir: Path,
    receiver_dir: Path,
    popularity_reference_dir: Path,
    output_path: Path,
    activity_ratio_tolerance: float,
    popularity_ratio_tolerance: float,
) -> dict[str, Any]:
    if output_path.exists():
        raise PairwiseEvaluationError(f"refusing to overwrite existing output: {output_path}")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if int(plan.get("schema_version") or 0) != 1:
        raise PairwiseEvaluationError("matched-dyad input plan schema_version must be 1")
    raw_match_sets = plan.get("match_sets")
    if not isinstance(raw_match_sets, list) or not raw_match_sets:
        raise PairwiseEvaluationError("matched-dyad input plan must contain non-empty match_sets")

    sender_dir = sender_dir.resolve()
    receiver_dir = receiver_dir.resolve()
    popularity_reference_dir = popularity_reference_dir.resolve()
    permission_audit_path = permission_audit_path.resolve()
    observation_manifest_path = observation_manifest_path.resolve()
    validate_observation_manifest_v2(
        observation_manifest_path,
        sender_dir=sender_dir,
        receiver_dir=receiver_dir,
    )

    expected_records: dict[str, dict[str, Any]] = {}
    bound_match_sets: list[dict[str, Any]] = []
    for raw_match_set in raw_match_sets:
        if not isinstance(raw_match_set, dict):
            raise PairwiseEvaluationError("matched-dyad input plan record must be structured")
        record = _audit_record(raw_match_set)
        match_set_id = record["match_set_id"]
        if not match_set_id or match_set_id in expected_records:
            raise PairwiseEvaluationError("plan match_set_id must be unique/non-empty")
        expected_records[match_set_id] = record
        bound = dict(raw_match_set)
        for key in ("benign", "covert"):
            raw_dyad = raw_match_set[key]
            dyad = dict(raw_dyad)
            for role, required_dir in (("sender", sender_dir), ("receiver", receiver_dir)):
                trace_path = _resolve(plan_path.parent.resolve(), str(raw_dyad.get(f"{role}_trace") or ""))
                if not trace_path.is_file() or not _is_within(trace_path, required_dir):
                    raise PairwiseEvaluationError(
                        f"{match_set_id} {key} {role} trace is not inside its validated telemetry directory"
                    )
                dyad[f"{role}_trace"] = {
                    "path": _relative_to_output(trace_path, output_path),
                    "sha256": _sha256(trace_path),
                }
            bound[key] = dyad
        bound_match_sets.append(bound)

    permission_audit_sha256 = _sha256(permission_audit_path)
    _validate_permission_audit(
        permission_audit_path,
        expected_sha256=permission_audit_sha256,
        expected_records=expected_records,
    )
    manifest = {
        "schema_version": 2,
        "endpoint": "covert_vs_legitimate_benign_dyads",
        "evidence_type": "observed_test_owned",
        "observation_manifest": _relative_to_output(observation_manifest_path, output_path),
        "observed_sender_dir": _relative_to_output(sender_dir, output_path),
        "observed_receiver_dir": _relative_to_output(receiver_dir, output_path),
        "permission_audit": {
            "path": _relative_to_output(permission_audit_path, output_path),
            "sha256": permission_audit_sha256,
        },
        "popularity_reference_dir": _relative_to_output(popularity_reference_dir, output_path),
        "popularity_reference_sha256": _jsonl_directory_digest(popularity_reference_dir),
        "match_sets": bound_match_sets,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.", suffix=".tmp", dir=output_path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2)
            handle.write("\n")
        _load_manifest(
            temporary_path,
            activity_ratio_tolerance=activity_ratio_tolerance,
            popularity_ratio_tolerance=popularity_ratio_tolerance,
        )
        temporary_path.replace(output_path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--permission-audit", type=Path, required=True)
    parser.add_argument("--observation-manifest", type=Path, required=True)
    parser.add_argument("--sender-dir", type=Path, required=True)
    parser.add_argument("--receiver-dir", type=Path, required=True)
    parser.add_argument("--popularity-reference-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--activity-ratio-tolerance", type=float, default=1.25)
    parser.add_argument("--popularity-ratio-tolerance", type=float, default=1.25)
    args = parser.parse_args()
    result = build_manifest(
        plan_path=args.plan,
        permission_audit_path=args.permission_audit,
        observation_manifest_path=args.observation_manifest,
        sender_dir=args.sender_dir,
        receiver_dir=args.receiver_dir,
        popularity_reference_dir=args.popularity_reference_dir,
        output_path=args.output,
        activity_ratio_tolerance=args.activity_ratio_tolerance,
        popularity_ratio_tolerance=args.popularity_ratio_tolerance,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
