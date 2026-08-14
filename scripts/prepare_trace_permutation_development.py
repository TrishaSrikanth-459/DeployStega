#!/usr/bin/env python3
"""Materialize independently decodable v3 development-only capacity inputs."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from routing.semantic.selection_encoder import FRAME_HEADER_BYTES, FRAME_TAG_BYTES  # noqa: E402
from scripts.trace_permutation_arm import decode, encode  # noqa: E402


def _slots(useful_bits: int, candidate_count: int) -> int:
    bits_per_selection = int(math.log2(candidate_count))
    if candidate_count < 2 or 1 << bits_per_selection != candidate_count:
        raise ValueError("candidate count must be a power of two")
    framed_bits = (
        FRAME_HEADER_BYTES + FRAME_TAG_BYTES + useful_bits // 8
    ) * 8
    return math.ceil(framed_bits / bits_per_selection)


def _copy_jsonl(source: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for path in sorted(source.glob("*.jsonl")):
        shutil.copy2(path, target / path.name)


def _payload(pair_id: str, useful_bits: int, seed: int) -> bytes:
    return hashlib.shake_256(
        f"trace-permutation-v3-development:{seed}:{useful_bits}:{pair_id}".encode()
    ).digest(useful_bits // 8)


def prepare(
    *,
    split_root: Path,
    output_root: Path,
    capacities: list[int],
    artifact_class: str,
    action_type: str,
    candidate_count: int,
    seed: int,
    key: bytes,
    tag_bytes: int,
    slack_bits: int,
) -> dict:
    validation = json.loads(
        (split_root / "validation_report.json").read_text(encoding="utf-8")
    )
    if validation.get("status") != "valid":
        raise ValueError("v3 development split validation did not pass")
    if validation.get("final_partition_acquired") is not False:
        raise ValueError("development materializer refuses a final partition")
    if output_root.exists() and any(output_root.iterdir()):
        raise ValueError(f"output root is not empty: {output_root}")
    carrier_dir = split_root / "carriers"
    carriers = sorted(carrier_dir.glob("*.jsonl"))
    if not carriers:
        raise ValueError("development split contains no carriers")

    settings = []
    for useful_bits in capacities:
        if useful_bits <= 0 or useful_bits % 8:
            raise ValueError("capacity settings must be positive whole bytes")
        payload_bytes = useful_bits // 8
        slots = _slots(useful_bits, candidate_count)
        root = output_root / f"capacity_{useful_bits:06d}_bits"
        benign = root / "benign"
        no_payload = root / "arms" / "no_payload"
        sender = root / "arms" / "deploystega" / "sender"
        sessions = root / "arms" / "deploystega" / "sessions"
        payloads = root / "payloads"
        expectations = (
            root
            / "arms"
            / "deploystega"
            / "sender_private_expectations.json"
        )
        payload_manifest = root / "arms" / "deploystega" / "payload_manifest.json"
        _copy_jsonl(carrier_dir, benign)
        _copy_jsonl(carrier_dir, no_payload)
        payloads.mkdir(parents=True)
        for carrier in carriers:
            (payloads / f"{carrier.stem}.bin").write_bytes(
                _payload(carrier.stem, useful_bits, seed)
            )
        encode(
            carrier_dir=carrier_dir,
            payload_dir=payloads,
            output_dir=sender,
            session_manifest_dir=sessions,
            expectations_path=expectations,
            key=key,
            artifact_class=artifact_class,
            action_type=action_type,
            slots=slots,
            payload_bytes=payload_bytes,
            seed=seed,
            tag_bytes=tag_bytes,
            slack_bits=slack_bits,
        )
        decoded = decode(
            covert_dir=sender,
            session_manifest_dir=sessions,
            expectations_path=expectations,
            output_path=payload_manifest,
            key=key,
        )
        if not decoded["all_decode_success"]:
            raise ValueError("v3 independent decoding failed")
        matrix = {
            "schema_version": 1,
            "evidence_label": "trace_permutation_v3_development_tuning_only",
            "paper_claim_eligible": False,
            "benign_dir": "benign",
            "arms": {
                "no_payload": {
                    "covert_dir": "arms/no_payload",
                    "implementation": "unchanged carrier control",
                    "version": "1",
                },
                "deploystega": {
                    "covert_dir": "arms/deploystega/sender",
                    "payload_manifest": "arms/deploystega/payload_manifest.json",
                    "implementation": "DeployStega stratified trace-permutation protocol v3",
                    "version": "trace-permutation-v3",
                },
            },
        }
        matrix_path = root / "matrix.json"
        matrix_path.write_text(json.dumps(matrix, indent=2) + "\n", encoding="utf-8")
        settings.append(
            {
                "useful_payload_bits": useful_bits,
                "payload_slots": slots,
                "matrix": str(matrix_path.relative_to(output_root)),
            }
        )

    manifest = {
        "schema_version": 1,
        "analysis_type": "trace_permutation_v3_development_capacity_sweep",
        "evidence_stage": "development_only",
        "paper_claim_eligible": False,
        "final_partition_acquired": False,
        "carrier_files": len(carriers),
        "artifact_class": artifact_class,
        "action_type": action_type,
        "candidate_count": candidate_count,
        "tag_bytes": tag_bytes,
        "slack_bits": slack_bits,
        "seed": seed,
        "channel_key_sha256": hashlib.sha256(key).hexdigest(),
        "settings": settings,
    }
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "capacity_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--capacities", default="32,64,128,256")
    parser.add_argument("--artifact-class", default="Commit")
    parser.add_argument("--action-type", default="create")
    parser.add_argument("--candidate-count", type=int, default=64)
    parser.add_argument("--seed", type=int, default=20260814)
    parser.add_argument("--tag-bytes", type=int, default=8)
    parser.add_argument("--slack-bits", type=int, default=8)
    parser.add_argument("--channel-key-env", default="DEPLOYSTEGA_CHANNEL_KEY")
    args = parser.parse_args()
    key = os.getenv(args.channel_key_env, "").encode()
    if len(key) < 32:
        parser.error(f"{args.channel_key_env} must contain at least 32 bytes")
    result = prepare(
        split_root=args.split_root,
        output_root=args.output_root,
        capacities=[int(value) for value in args.capacities.split(",") if value.strip()],
        artifact_class=args.artifact_class,
        action_type=args.action_type,
        candidate_count=args.candidate_count,
        seed=args.seed,
        key=key,
        tag_bytes=args.tag_bytes,
        slack_bits=args.slack_bits,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
