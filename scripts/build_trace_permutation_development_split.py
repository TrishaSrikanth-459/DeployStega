#!/usr/bin/env python3
"""Re-audit an existing development split for every v3 capacity setting."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import shutil
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from routing.semantic.selection_encoder import FRAME_HEADER_BYTES, FRAME_TAG_BYTES  # noqa: E402
from routing.trace_permutation import (  # noqa: E402
    TracePermutationError,
    TracePermutationSession,
    derive_field_partition,
    stratified_capacity_bits,
)


def _load(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line in handle:
            if line.strip():
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError(f"expected objects in {path}")
                rows.append(value)
    return rows


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _slots(useful_bits: int, candidate_count: int) -> int:
    bits_per_selection = int(math.log2(candidate_count))
    if candidate_count < 2 or 1 << bits_per_selection != candidate_count:
        raise ValueError("candidate count must be a power of two")
    framed_bits = (
        FRAME_HEADER_BYTES + FRAME_TAG_BYTES + useful_bits // 8
    ) * 8
    return math.ceil(framed_bits / bits_per_selection)


def _capacity(
    rows: list[dict[str, Any]],
    *,
    artifact_class: str,
    action_type: str,
    slots: int,
    payload_bytes: int,
    tag_bytes: int,
    slack_bits: int,
    name: str,
) -> int:
    schedule_fields, stratum_fields, event_fields = derive_field_partition(rows)
    session = TracePermutationSession.create(
        session_id=f"development-capacity-audit:{name}:{payload_bytes}",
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
    return stratified_capacity_bits(rows, session)


def build(
    *,
    source_root: Path,
    output_root: Path,
    report_path: Path,
    capacities: list[int],
    artifact_class: str,
    action_type: str,
    candidate_count: int,
    target_carriers: int,
    minimum_carriers: int,
    tag_bytes: int,
    slack_bits: int,
    seed: int,
) -> dict[str, Any]:
    validation = json.loads(
        (source_root / "validation_report.json").read_text(encoding="utf-8")
    )
    if validation.get("status") != "valid":
        raise ValueError("source development validation did not pass")
    if validation.get("final_partition_acquired") is not False:
        raise ValueError("v3 development selection refuses a final partition")
    if output_root.exists() and any(output_root.iterdir()):
        raise ValueError(f"output root is not empty: {output_root}")

    settings = [
        {
            "useful_payload_bits": bits,
            "payload_bytes": bits // 8,
            "slots": _slots(bits, candidate_count),
            "required_rank_bits": 8 * (bits // 8 + tag_bytes) + slack_bits,
        }
        for bits in capacities
    ]
    if any(bits <= 0 or bits % 8 for bits in capacities):
        raise ValueError("capacity settings must be positive whole bytes")

    audit_records = []
    joint_eligible = []
    for path in sorted((source_root / "carriers").glob("*.jsonl")):
        rows = _load(path)
        observed = {}
        error = None
        try:
            for setting in settings:
                observed[str(setting["useful_payload_bits"])] = _capacity(
                    rows,
                    artifact_class=artifact_class,
                    action_type=action_type,
                    slots=int(setting["slots"]),
                    payload_bytes=int(setting["payload_bytes"]),
                    tag_bytes=tag_bytes,
                    slack_bits=slack_bits,
                    name=path.name,
                )
        except (TracePermutationError, ValueError) as exc:
            error = str(exc)
        eligible = error is None and all(
            observed[str(setting["useful_payload_bits"])]
            >= int(setting["required_rank_bits"])
            for setting in settings
        )
        record = {
            "source": path.name,
            "sha256": _sha256(path),
            "capacity_bits": observed,
            "eligible_all_settings": eligible,
            "error": error,
        }
        audit_records.append(record)
        if eligible:
            joint_eligible.append(path)

    random.Random(seed).shuffle(joint_eligible)
    selected = joint_eligible[:target_carriers]
    status = "valid" if len(selected) >= minimum_carriers else "insufficient"
    output_root.mkdir(parents=True, exist_ok=True)
    carrier_target = output_root / "carriers"
    carrier_target.mkdir()
    for source in selected:
        shutil.copy2(source, carrier_target / source.name)
    codebook_source = source_root / "codebook_train" / "codebook_pool.jsonl"
    codebook_target = output_root / "codebook_train" / "codebook_pool.jsonl"
    codebook_target.parent.mkdir()
    shutil.copy2(codebook_source, codebook_target)

    report = {
        "schema_version": 1,
        "status": status,
        "evidence_stage": "development_only",
        "final_partition_acquired": False,
        "source_validation_sha256": _sha256(
            source_root / "validation_report.json"
        ),
        "artifact_class": artifact_class,
        "action_type": action_type,
        "candidate_count": candidate_count,
        "tag_bytes": tag_bytes,
        "slack_bits": slack_bits,
        "settings": settings,
        "source_carriers": len(audit_records),
        "joint_eligible_carriers": len(joint_eligible),
        "selected_carriers": len(selected),
        "target_carriers": target_carriers,
        "minimum_carriers": minimum_carriers,
        "selection_seed": seed,
        "records": audit_records,
        "codebook_pool_sha256": _sha256(codebook_target),
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (output_root / "validation_report.json").write_text(
        json.dumps(
            {
                "status": status,
                "partition": "development",
                "final_partition_acquired": False,
                "selected_carriers": len(selected),
                "source_audit_report": str(report_path),
                "source_audit_sha256": _sha256(report_path),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    if status != "valid":
        raise ValueError(
            f"only {len(selected)} v3 carriers qualify; require {minimum_carriers}"
        )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--capacities", default="32,64,128,256")
    parser.add_argument("--artifact-class", default="Commit")
    parser.add_argument("--action-type", default="create")
    parser.add_argument("--candidate-count", type=int, default=64)
    parser.add_argument("--target-carriers", type=int, default=400)
    parser.add_argument("--minimum-carriers", type=int, default=334)
    parser.add_argument("--tag-bytes", type=int, default=8)
    parser.add_argument("--slack-bits", type=int, default=8)
    parser.add_argument("--seed", type=int, default=20260814)
    args = parser.parse_args()
    result = build(
        source_root=args.source_root,
        output_root=args.output_root,
        report_path=args.report,
        capacities=[int(value) for value in args.capacities.split(",") if value.strip()],
        artifact_class=args.artifact_class,
        action_type=args.action_type,
        candidate_count=args.candidate_count,
        target_carriers=args.target_carriers,
        minimum_carriers=args.minimum_carriers,
        tag_bytes=args.tag_bytes,
        slack_bits=args.slack_bits,
        seed=args.seed,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
