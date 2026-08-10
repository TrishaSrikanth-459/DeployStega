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
from pathlib import Path
from typing import Any, Iterable, Mapping

try:
    from scripts.build_research_splits import (
        CONTENT_WRITE_ACTIONS,
        TextOverlapIndex,
        TraceRecord,
        _build_codebook_pool,
        _copy_records,
    )
except ImportError:  # pragma: no cover - direct script execution
    from build_research_splits import (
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
    clean_development = [
        record
        for record in development_records
        if not record.actor_ids & overlapping_actors
        and not record.repository_ids & overlapping_repositories
        and _slot_count(record, artifact_class) >= minimum_slots
    ]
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
        "minimum_slots": minimum(
            _slot_count(record, artifact_class) for record in selected_development
        ),
        "artifact_class": artifact_class,
        "artifact_candidates": artifact_candidates,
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
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
