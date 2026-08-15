#!/usr/bin/env python3
"""Build a leakage-resistant fit/development split for matched capacity arms.

This builder deliberately does not acquire or inspect a final-evaluation
window.  It prepares only the fit-only text codebook and a development carrier
set used to implement and validate the five-arm experiment before a future
final partition is preregistered and downloaded.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import shutil
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from routing.trace_permutation import (  # noqa: E402
    TracePermutationError,
    TracePermutationSession,
    derive_field_partition,
    stratified_capacity_bits,
)

try:
    from scripts.build_research_splits import (  # noqa: E402
        CONTENT_WRITE_ACTIONS,
        TextOverlapIndex,
        TraceRecord,
        _build_codebook_pool,
        _copy_records,
    )
except ImportError:  # pragma: no cover - direct script execution
    from build_research_splits import (  # noqa: E402
        CONTENT_WRITE_ACTIONS,
        TextOverlapIndex,
        TraceRecord,
        _build_codebook_pool,
        _copy_records,
    )


class CapacitySplitError(ValueError):
    pass


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _normalise_text(value: str) -> str:
    return " ".join(value.replace("\x00", "").split())


def _event_text(row: Mapping[str, Any]) -> str:
    for key in ("semantic_text", "text", "body", "message", "content", "title"):
        value = row.get(key)
        if value is not None and str(value).strip():
            return _normalise_text(str(value))
    return ""


def _slot_count(record: TraceRecord, artifact_class: str) -> int:
    return sum(
        1
        for row in record.rows
        if str(row.get("artifact_class") or row.get("artifactClass") or "")
        == artifact_class
        and str(row.get("action_type") or row.get("action") or "").lower()
        in CONTENT_WRITE_ACTIONS
        and bool(_event_text(row))
    )


def _permutation_capacity_bits(
    record: TraceRecord,
    *,
    artifact_class: str,
    action_type: str,
    slots: int,
    payload_bytes: int,
    tag_bytes: int,
    slack_bits: int,
) -> int:
    schedule_fields, stratum_fields, event_fields = derive_field_partition(record.rows)
    session = TracePermutationSession.create(
        session_id=f"capacity-split-audit:{record.sha256}",
        slot_count=slots,
        payload_bytes=payload_bytes,
        tag_bytes=tag_bytes,
        slack_bits=slack_bits,
        artifact_class=artifact_class,
        action_type=action_type,
        schedule_fields=schedule_fields,
        stratum_fields=stratum_fields,
        event_fields=event_fields,
    )
    return stratified_capacity_bits(record.rows, session)


def _values(records: Iterable[TraceRecord], attribute: str) -> set[str]:
    return {
        value
        for record in records
        for value in getattr(record, attribute)
    }


def _prepare_output(path: Path) -> None:
    if path.exists() and any(path.iterdir()):
        raise CapacitySplitError(f"output root is not empty: {path}")
    path.mkdir(parents=True, exist_ok=True)


def build_capacity_split(
    *,
    fit_dir: Path,
    development_dir: Path,
    output_root: Path,
    artifact_class: str,
    minimum_slots: int,
    target_carriers: int,
    minimum_codebook_candidates: int,
    seed: int,
    text_overlap_threshold: float,
    text_shingle_size: int,
    require_trace_permutation: bool = False,
    permutation_action_type: str = "create",
    permutation_payload_bytes: int = 32,
    permutation_tag_bytes: int = 8,
    permutation_slack_bits: int = 8,
    preflight_report_path: Path | None = None,
) -> dict[str, Any]:
    if minimum_slots < 1 or target_carriers < 1 or minimum_codebook_candidates < 2:
        raise CapacitySplitError("slot, carrier, and codebook minimums must be positive")
    if not 0.0 < text_overlap_threshold <= 1.0:
        raise CapacitySplitError("text overlap threshold must be in (0, 1]")
    _prepare_output(output_root)

    fit_records = [TraceRecord.load(path) for path in sorted(fit_dir.glob("*.jsonl"))]
    development_records = [
        TraceRecord.load(path) for path in sorted(development_dir.glob("*.jsonl"))
    ]
    if not fit_records or not development_records:
        raise CapacitySplitError("fit and development directories must both contain JSONL traces")
    if max(record.maximum_time for record in fit_records) >= min(
        record.minimum_time for record in development_records
    ):
        raise CapacitySplitError("fit records are not strictly earlier than development records")

    overlapping_actors = _values(fit_records, "actor_ids") & _values(
        development_records, "actor_ids"
    )
    overlapping_repositories = _values(fit_records, "repository_ids") & _values(
        development_records, "repository_ids"
    )
    clean_fit = [
        record
        for record in fit_records
        if not record.actor_ids & overlapping_actors
        and not record.repository_ids & overlapping_repositories
    ]
    slot_eligible_development = [
        record
        for record in development_records
        if not record.actor_ids & overlapping_actors
        and not record.repository_ids & overlapping_repositories
        and _slot_count(record, artifact_class) >= minimum_slots
    ]
    required_permutation_bits = (
        8 * (permutation_payload_bytes + permutation_tag_bytes)
        + permutation_slack_bits
    )
    permutation_capacity_by_hash: dict[str, int] = {}
    permutation_rejections = 0
    preflight_records: list[dict[str, Any]] = []
    clean_development = []
    for record in slot_eligible_development:
        observed_bits = None
        error = None
        if require_trace_permutation:
            try:
                observed_bits = _permutation_capacity_bits(
                    record,
                    artifact_class=artifact_class,
                    action_type=permutation_action_type,
                    slots=minimum_slots,
                    payload_bytes=permutation_payload_bytes,
                    tag_bytes=permutation_tag_bytes,
                    slack_bits=permutation_slack_bits,
                )
            except (TracePermutationError, ValueError) as exc:
                permutation_rejections += 1
                error = f"{type(exc).__name__}: {exc}"
            if error is None and observed_bits < required_permutation_bits:
                permutation_rejections += 1
                error = (
                    f"stratified capacity {observed_bits} is below "
                    f"required {required_permutation_bits} bits"
                )
            preflight_records.append(
                {
                    "source": record.path.name,
                    "sha256": record.sha256,
                    "content_slots": _slot_count(record, artifact_class),
                    "trace_permutation_capacity_bits": observed_bits,
                    "eligible": error is None,
                    "error": error,
                }
            )
            if error is not None:
                continue
            permutation_capacity_by_hash[record.sha256] = int(observed_bits)
        clean_development.append(record)
    if preflight_report_path is not None:
        preflight_report_path.parent.mkdir(parents=True, exist_ok=True)
        preflight_report_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "status": (
                        "valid"
                        if len(clean_development) >= target_carriers
                        else "insufficient"
                    ),
                    "evidence_stage": "fit_development_only",
                    "final_partition_acquired": False,
                    "artifact_class": artifact_class,
                    "action_type": permutation_action_type,
                    "minimum_slots": minimum_slots,
                    "required_capacity_bits": required_permutation_bits,
                    "slot_eligible_development_traces": len(
                        slot_eligible_development
                    ),
                    "exactly_eligible_development_traces": len(clean_development),
                    "target_carriers": target_carriers,
                    "records": preflight_records,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    random.Random(seed).shuffle(clean_development)
    selected_development = clean_development[:target_carriers]
    if len(selected_development) < target_carriers:
        raise CapacitySplitError(
            f"only {len(selected_development)} identity-clean development traces contain "
            f"{minimum_slots} {artifact_class} slots; require {target_carriers}"
        )
    if not clean_fit:
        raise CapacitySplitError("no identity-clean fit traces remain")

    development_texts = [
        _event_text(row)
        for record in selected_development
        for row in record.rows
        if _event_text(row)
    ]
    development_text_index = TextOverlapIndex(
        development_texts,
        shingle_size=text_shingle_size,
    )
    carrier_manifest = _copy_records(selected_development, output_root / "carriers")
    if require_trace_permutation:
        for record in carrier_manifest:
            record["trace_permutation_capacity_bits"] = permutation_capacity_by_hash[
                record["sha256"]
            ]
    pool_rows, pool_counts = _build_codebook_pool(
        clean_fit,
        forbidden_text_hashes=set().union(
            *(record.text_hashes for record in selected_development)
        ),
        forbidden_text_index=development_text_index,
        text_overlap_threshold=text_overlap_threshold,
        output_path=output_root / "codebook_train" / "codebook_pool.jsonl",
    )
    artifact_candidates = int(pool_counts.get(artifact_class, 0))
    if artifact_candidates < minimum_codebook_candidates:
        raise CapacitySplitError(
            f"fit-only {artifact_class} codebook has {artifact_candidates} candidates; "
            f"require {minimum_codebook_candidates}"
        )

    pool_path = output_root / "codebook_train" / "codebook_pool.jsonl"
    manifest = {
        "schema_version": 1,
        "purpose": "fit_development_only_capacity_input",
        "final_partition_acquired": False,
        "rules": {
            "chronological_fit_before_development": True,
            "actor_disjoint": True,
            "repository_disjoint": True,
            "near_text_disjoint_codebook_from_carriers": True,
            "text_overlap_jaccard_threshold": text_overlap_threshold,
            "text_shingle_size": text_shingle_size,
            "artifact_class": artifact_class,
            "minimum_slots_per_carrier": minimum_slots,
            "target_carriers": target_carriers,
            "minimum_codebook_candidates": minimum_codebook_candidates,
            "seed": seed,
            "trace_permutation_gate": {
                "required": require_trace_permutation,
                "action_type": permutation_action_type,
                "payload_bytes": permutation_payload_bytes,
                "tag_bytes": permutation_tag_bytes,
                "slack_bits": permutation_slack_bits,
                "required_capacity_bits": required_permutation_bits,
                "preflight_report_sha256": (
                    _file_hash(preflight_report_path)
                    if preflight_report_path is not None
                    else None
                ),
            },
        },
        "source": {
            "fit_dir": str(fit_dir.resolve()),
            "development_dir": str(development_dir.resolve()),
            "fit_traces": len(fit_records),
            "development_traces": len(development_records),
            "overlapping_actors_excluded": len(overlapping_actors),
            "overlapping_repositories_excluded": len(overlapping_repositories),
        },
        "counts": {
            "identity_clean_fit_traces": len(clean_fit),
            "slot_eligible_development_traces": len(slot_eligible_development),
            "trace_permutation_rejections": permutation_rejections,
            "eligible_development_traces": len(clean_development),
            "selected_carriers": len(selected_development),
            "selected_actors": len(_values(selected_development, "actor_ids")),
            "selected_repositories": len(_values(selected_development, "repository_ids")),
            "codebook_rows": len(pool_rows),
            "codebook_counts_by_artifact_class": dict(sorted(pool_counts.items())),
        },
        "codebook_pool": {
            "path": "codebook_train/codebook_pool.jsonl",
            "sha256": _file_hash(pool_path),
            "rows": len(pool_rows),
        },
        "carriers": carrier_manifest,
    }
    manifest_path = output_root / "capacity_split_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    report = {
        "status": "valid",
        "manifest": str(manifest_path.resolve()),
        "manifest_sha256": _file_hash(manifest_path),
        "codebook_pool_sha256": _file_hash(pool_path),
        "selected_carriers": len(selected_development),
        "minimum_slots": min(
            _slot_count(record, artifact_class) for record in selected_development
        ),
        "artifact_class": artifact_class,
        "artifact_candidates": artifact_candidates,
        "trace_permutation_gate_required": require_trace_permutation,
        "minimum_trace_permutation_capacity_bits": (
            min(permutation_capacity_by_hash[record.sha256] for record in selected_development)
            if require_trace_permutation
            else None
        ),
        "final_partition_acquired": False,
    }
    (output_root / "validation_report.json").write_text(
        json.dumps(report, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fit-dir", type=Path, required=True)
    parser.add_argument("--development-dir", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--artifact-class", default="Commit")
    parser.add_argument("--minimum-slots", type=int, default=64)
    parser.add_argument("--target-carriers", type=int, default=400)
    parser.add_argument("--minimum-codebook-candidates", type=int, default=256)
    parser.add_argument("--seed", type=int, default=20260810)
    parser.add_argument("--text-overlap-threshold", type=float, default=0.80)
    parser.add_argument("--text-shingle-size", type=int, default=5)
    parser.add_argument("--require-trace-permutation", action="store_true")
    parser.add_argument("--permutation-action-type", default="create")
    parser.add_argument("--permutation-payload-bytes", type=int, default=32)
    parser.add_argument("--permutation-tag-bytes", type=int, default=8)
    parser.add_argument("--permutation-slack-bits", type=int, default=8)
    parser.add_argument("--preflight-report", type=Path)
    args = parser.parse_args()
    result = build_capacity_split(
        fit_dir=args.fit_dir,
        development_dir=args.development_dir,
        output_root=args.output_root,
        artifact_class=args.artifact_class,
        minimum_slots=args.minimum_slots,
        target_carriers=args.target_carriers,
        minimum_codebook_candidates=args.minimum_codebook_candidates,
        seed=args.seed,
        text_overlap_threshold=args.text_overlap_threshold,
        text_shingle_size=args.text_shingle_size,
        require_trace_permutation=args.require_trace_permutation,
        permutation_action_type=args.permutation_action_type,
        permutation_payload_bytes=args.permutation_payload_bytes,
        permutation_tag_bytes=args.permutation_tag_bytes,
        permutation_slack_bits=args.permutation_slack_bits,
        preflight_report_path=args.preflight_report,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
