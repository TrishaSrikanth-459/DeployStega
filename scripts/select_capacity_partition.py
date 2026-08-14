#!/usr/bin/env python3
"""Select high-capacity carriers from one validated research partition."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import shutil
from pathlib import Path

try:
    from scripts.build_research_splits import CONTENT_WRITE_ACTIONS
except ImportError:  # pragma: no cover
    from build_research_splits import CONTENT_WRITE_ACTIONS

from routing.trace_permutation import (
    TracePermutationSession,
    derive_field_partition,
    stratified_capacity_bits,
)


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load(path: Path) -> list[dict]:
    rows = []
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line in handle:
            if line.strip():
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError(f"expected objects in {path}")
                rows.append(value)
    return rows


def _slots(path: Path, artifact_class: str) -> int:
    return sum(
        1
        for row in _load(path)
        if str(row.get("artifact_class") or row.get("artifactClass") or "")
        == artifact_class
        and str(row.get("action_type") or row.get("action") or "").lower()
        in CONTENT_WRITE_ACTIONS
        and bool(str(row.get("semantic_text") or "").strip())
    )


def _permutation_bits(
    path: Path,
    *,
    artifact_class: str,
    slots: int,
    payload_bytes: int,
    tag_bytes: int,
    slack_bits: int,
) -> int:
    rows = _load(path)
    schedule_fields, stratum_fields, event_fields = derive_field_partition(rows)
    session = TracePermutationSession.create(
        session_id=f"capacity-audit:{path.name}",
        slot_count=slots,
        payload_bytes=payload_bytes,
        tag_bytes=tag_bytes,
        slack_bits=slack_bits,
        artifact_class=artifact_class,
        schedule_fields=schedule_fields,
        stratum_fields=stratum_fields,
        event_fields=event_fields,
    )
    return stratified_capacity_bits(rows, session)


def select_partition(
    *,
    split_root: Path,
    partition: str,
    output_root: Path,
    artifact_class: str,
    minimum_slots: int,
    target_carriers: int,
    minimum_codebook_candidates: int,
    seed: int,
    require_trace_permutation: bool = False,
    permutation_payload_bytes: int = 32,
    permutation_tag_bytes: int = 8,
    permutation_slack_bits: int = 8,
) -> dict:
    if partition not in {"development", "evaluation"}:
        raise ValueError("partition must be development or evaluation")
    if output_root.exists() and any(output_root.iterdir()):
        raise ValueError(f"output root is not empty: {output_root}")
    validation = json.loads((split_root / "validation_report.json").read_text(encoding="utf-8"))
    if validation.get("status") != "valid":
        raise ValueError("research split validation report is not valid")
    source_carriers = split_root / partition / "carriers"
    candidates = []
    required_permutation_bits = (
        8 * (permutation_payload_bytes + permutation_tag_bytes)
        + permutation_slack_bits
    )
    for path in sorted(source_carriers.glob("*.jsonl")):
        slot_count = _slots(path, artifact_class)
        if slot_count < minimum_slots:
            continue
        permutation_bits = None
        if require_trace_permutation:
            permutation_bits = _permutation_bits(
                path,
                artifact_class=artifact_class,
                slots=minimum_slots,
                payload_bytes=permutation_payload_bytes,
                tag_bytes=permutation_tag_bytes,
                slack_bits=permutation_slack_bits,
            )
            if permutation_bits < required_permutation_bits:
                continue
        candidates.append((path, slot_count, permutation_bits))
    random.Random(seed).shuffle(candidates)
    selected = candidates[:target_carriers]
    if len(selected) < target_carriers:
        raise ValueError(
            f"{partition} contains only {len(selected)} carriers with {minimum_slots} "
            f"{artifact_class} slots; require {target_carriers}"
        )

    codebook_source = split_root / "codebook_train" / "codebook_pool.jsonl"
    codebook_rows = _load(codebook_source)
    artifact_candidates = sum(
        str(row.get("artifact_class") or "") == artifact_class for row in codebook_rows
    )
    if artifact_candidates < minimum_codebook_candidates:
        raise ValueError(
            f"fit-only {artifact_class} codebook has {artifact_candidates} candidates; "
            f"require {minimum_codebook_candidates}"
        )

    carrier_target = output_root / "carriers"
    codebook_target = output_root / "codebook_train" / "codebook_pool.jsonl"
    carrier_target.mkdir(parents=True, exist_ok=True)
    codebook_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(codebook_source, codebook_target)
    records = []
    for index, (source, slot_count, permutation_bits) in enumerate(selected):
        name = f"trace_{index:06d}.jsonl"
        target = carrier_target / name
        shutil.copy2(source, target)
        records.append(
            {
                "output": name,
                "source": source.name,
                "sha256": _file_hash(target),
                "eligible_slots": slot_count,
                "trace_permutation_capacity_bits": permutation_bits,
            }
        )
    manifest = {
        "schema_version": 1,
        "purpose": "capacity_partition_selection",
        "source_split_manifest_sha256": validation["split_manifest_sha256"],
        "partition": partition,
        "final_partition_acquired": partition == "evaluation",
        "artifact_class": artifact_class,
        "minimum_slots": minimum_slots,
        "target_carriers": target_carriers,
        "minimum_codebook_candidates": minimum_codebook_candidates,
        "trace_permutation_gate": {
            "required": require_trace_permutation,
            "payload_bytes": permutation_payload_bytes,
            "tag_bytes": permutation_tag_bytes,
            "slack_bits": permutation_slack_bits,
            "required_capacity_bits": required_permutation_bits,
        },
        "seed": seed,
        "codebook_pool": {
            "sha256": _file_hash(codebook_target),
            "rows": len(codebook_rows),
            "artifact_candidates": artifact_candidates,
        },
        "carriers": records,
    }
    manifest_path = output_root / "capacity_split_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    report = {
        "status": "valid",
        "partition": partition,
        "manifest": str(manifest_path.resolve()),
        "manifest_sha256": _file_hash(manifest_path),
        "codebook_pool_sha256": _file_hash(codebook_target),
        "selected_carriers": len(records),
        "minimum_slots": min(record["eligible_slots"] for record in records),
        "artifact_class": artifact_class,
        "artifact_candidates": artifact_candidates,
        "final_partition_acquired": partition == "evaluation",
    }
    (output_root / "validation_report.json").write_text(
        json.dumps(report, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split-root", type=Path, required=True)
    parser.add_argument("--partition", choices=("development", "evaluation"), required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--artifact-class", default="Commit")
    parser.add_argument("--minimum-slots", type=int, default=57)
    parser.add_argument("--target-carriers", type=int, default=400)
    parser.add_argument("--minimum-codebook-candidates", type=int, default=256)
    parser.add_argument("--seed", type=int, default=20260810)
    parser.add_argument("--require-trace-permutation", action="store_true")
    parser.add_argument("--permutation-payload-bytes", type=int, default=32)
    parser.add_argument("--permutation-tag-bytes", type=int, default=8)
    parser.add_argument("--permutation-slack-bits", type=int, default=8)
    args = parser.parse_args()
    result = select_partition(
        split_root=args.split_root,
        partition=args.partition,
        output_root=args.output_root,
        artifact_class=args.artifact_class,
        minimum_slots=args.minimum_slots,
        target_carriers=args.target_carriers,
        minimum_codebook_candidates=args.minimum_codebook_candidates,
        seed=args.seed,
        require_trace_permutation=args.require_trace_permutation,
        permutation_payload_bytes=args.permutation_payload_bytes,
        permutation_tag_bytes=args.permutation_tag_bytes,
        permutation_slack_bits=args.permutation_slack_bits,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
