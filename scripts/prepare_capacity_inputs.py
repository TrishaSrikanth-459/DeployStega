#!/usr/bin/env python3
"""Materialize, independently decode, and manifest all five matched arms."""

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

from routing.semantic.selection_encoder import FRAME_HEADER_BYTES, FRAME_TAG_BYTES
from routing.trace_permutation import minimum_slots as minimum_permutation_slots
from scripts.huffman_gpt2_baseline import decode as decode_huffman
from scripts.huffman_gpt2_baseline import encode as encode_huffman
from scripts.mec_baseline import decode as decode_mec
from scripts.mec_baseline import encode as encode_mec
from scripts.selection_baseline_arm import decode as decode_selection
from scripts.selection_baseline_arm import encode as encode_selection
from scripts.trace_permutation_arm import decode as decode_permutation
from scripts.trace_permutation_arm import encode as encode_permutation


def _payload(pair_id: str, useful_bits: int, seed: int) -> bytes:
    if useful_bits < 8 or useful_bits % 8:
        raise ValueError("capacity settings must be positive whole bytes")
    return hashlib.shake_256(
        f"deploystega-capacity-payload:{seed}:{useful_bits}:{pair_id}".encode("utf-8")
    ).digest(useful_bits // 8)


def _copy_files(source: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for path in sorted(source.glob("*.jsonl")):
        shutil.copy2(path, target / path.name)


def _slots(useful_bits: int, candidate_count: int) -> int:
    bits_per_selection = int(math.log2(candidate_count))
    if 1 << bits_per_selection != candidate_count:
        raise ValueError("candidate count must be a power of two")
    framed_bits = (FRAME_HEADER_BYTES + FRAME_TAG_BYTES + useful_bits // 8) * 8
    return math.ceil(framed_bits / bits_per_selection)


def prepare(
    *,
    split_root: Path,
    output_root: Path,
    capacities: list[int],
    artifact_class: str,
    candidate_count: int,
    seed: int,
    channel_key: bytes,
    mec_key: bytes,
    gpt2_model: str,
    gpt2_revision: str,
    huffman_bits_per_word: int,
    huffman_minimum_tokens: int,
    device: str,
) -> dict:
    if output_root.exists() and any(output_root.iterdir()):
        raise ValueError(f"output root is not empty: {output_root}")
    validation_path = split_root / "validation_report.json"
    validation = json.loads(validation_path.read_text(encoding="utf-8"))
    if validation.get("status") != "valid" or not isinstance(
        validation.get("final_partition_acquired"), bool
    ):
        raise ValueError("capacity partition validation is missing or malformed")
    final_partition = bool(validation["final_partition_acquired"])
    partition = str(validation.get("partition") or ("evaluation" if final_partition else "development"))
    carrier_dir = split_root / "carriers"
    codebook_dir = split_root / "codebook_train"
    carrier_files = sorted(carrier_dir.glob("*.jsonl"))
    if not carrier_files:
        raise ValueError("capacity split contains no carriers")

    settings = []
    for useful_bits in capacities:
        payload_bytes = useful_bits // 8
        slots = _slots(useful_bits, candidate_count)
        permutation_slots = minimum_permutation_slots(
            payload_bytes,
            tag_bytes=8,
            slack_bits=8,
        )
        if slots < permutation_slots:
            raise ValueError(
                f"candidate_count={candidate_count} gives only {slots} shared slots for "
                f"{useful_bits} useful bits; trace-permutation v3 requires at least "
                f"{permutation_slots}. Use candidate_count=64 for the locked v3 design."
            )
        setting_root = output_root / f"capacity_{useful_bits:06d}_bits"
        benign_dir = setting_root / "benign"
        no_payload_dir = setting_root / "arms" / "no_payload"
        payload_dir = setting_root / "payloads"
        _copy_files(carrier_dir, benign_dir)
        _copy_files(carrier_dir, no_payload_dir)
        payload_dir.mkdir(parents=True, exist_ok=True)
        for carrier_path in carrier_files:
            (payload_dir / f"{carrier_path.stem}.bin").write_bytes(
                _payload(carrier_path.stem, useful_bits, seed)
            )

        arm_paths = {}
        random_root = setting_root / "arms" / "random_selection"
        random_sender = random_root / "sender"
        random_sessions = random_root / "sessions"
        random_expectations = random_root / "sender_private_expectations.json"
        random_manifest = random_root / "payload_manifest.json"
        encode_selection(
            arm="random_selection",
            carrier_dir=carrier_dir,
            codebook_dir=codebook_dir,
            payload_dir=payload_dir,
            output_dir=random_sender,
            session_manifest_dir=random_sessions,
            expectations_path=random_expectations,
            key=channel_key,
            artifact_class=artifact_class,
            slots=slots,
            payload_bytes=payload_bytes,
            candidate_count=candidate_count,
            min_body_chars=1,
            max_body_chars=4000,
        )
        decoded_random = decode_selection(
            covert_dir=random_sender,
            codebook_dir=codebook_dir,
            session_manifest_dir=random_sessions,
            expectations_path=random_expectations,
            output_path=random_manifest,
            key=channel_key,
        )
        if not decoded_random["all_decode_success"]:
            raise ValueError("random_selection independent decoding failed")
        arm_paths["random_selection"] = (random_sender, random_manifest)

        permutation_root = setting_root / "arms" / "deploystega"
        permutation_sender = permutation_root / "sender"
        permutation_sessions = permutation_root / "sessions"
        permutation_expectations = permutation_root / "sender_private_expectations.json"
        permutation_manifest = permutation_root / "payload_manifest.json"
        encode_permutation(
            carrier_dir=carrier_dir,
            payload_dir=payload_dir,
            output_dir=permutation_sender,
            session_manifest_dir=permutation_sessions,
            expectations_path=permutation_expectations,
            key=channel_key,
            artifact_class=artifact_class,
            slots=slots,
            payload_bytes=payload_bytes,
            seed=seed,
        )
        decoded_permutation = decode_permutation(
            covert_dir=permutation_sender,
            session_manifest_dir=permutation_sessions,
            expectations_path=permutation_expectations,
            output_path=permutation_manifest,
            key=channel_key,
        )
        if not decoded_permutation["all_decode_success"]:
            raise ValueError("deploystega independent decoding failed")
        arm_paths["deploystega"] = (permutation_sender, permutation_manifest)

        huffman_root = setting_root / "arms" / "huffman_gpt2"
        huffman_sender = huffman_root / "sender"
        huffman_expectations = huffman_root / "sender_private_expectations.json"
        huffman_manifest = huffman_root / "payload_manifest.json"
        encode_huffman(
            carrier_dir=carrier_dir,
            payload_dir=payload_dir,
            output_dir=huffman_sender,
            expectations_path=huffman_expectations,
            artifact_class=artifact_class,
            slots=slots,
            payload_bytes=payload_bytes,
            model_name=gpt2_model,
            revision=gpt2_revision,
            bits_per_word=huffman_bits_per_word,
            minimum_tokens=huffman_minimum_tokens,
            seed=seed,
            device=device,
        )
        decoded_huffman = decode_huffman(
            covert_dir=huffman_sender,
            expectations_path=huffman_expectations,
            output_path=huffman_manifest,
            device=device,
        )
        if not decoded_huffman["all_decode_success"]:
            raise ValueError("Huffman-GPT-2 independent decoding failed")
        arm_paths["huffman_gpt2"] = (huffman_sender, huffman_manifest)

        mec_root = setting_root / "arms" / "mec"
        mec_sender = mec_root / "sender"
        mec_expectations = mec_root / "sender_private_expectations.json"
        mec_manifest = mec_root / "payload_manifest.json"
        encode_mec(
            carrier_dir=carrier_dir,
            codebook_path=codebook_dir / "codebook_pool.jsonl",
            payload_dir=payload_dir,
            output_dir=mec_sender,
            expectations_path=mec_expectations,
            key=mec_key,
            slots=slots,
            payload_bytes=payload_bytes,
            seed=seed,
            artifact_class=artifact_class,
        )
        decoded_mec = decode_mec(
            covert_dir=mec_sender,
            codebook_path=codebook_dir / "codebook_pool.jsonl",
            expectations_path=mec_expectations,
            output_path=mec_manifest,
            key=mec_key,
            seed=seed,
        )
        if not decoded_mec["all_decode_success"]:
            raise ValueError("MEC independent decoding failed")
        arm_paths["mec"] = (mec_sender, mec_manifest)

        matrix = {
            "schema_version": 1,
            "evidence_label": (
                "corrected_capacity_matched_final_evidence"
                if final_partition
                else "corrected_capacity_matched_development_evidence"
            ),
            "benign_dir": "benign",
            "arms": {
                "no_payload": {
                    "covert_dir": "arms/no_payload",
                    "implementation": "unchanged carrier control",
                    "version": "1",
                },
                **{
                    arm: {
                        "covert_dir": str(sender.relative_to(setting_root)),
                        "payload_manifest": str(manifest.relative_to(setting_root)),
                        "implementation": (
                            "DeployStega trace-permutation protocol v3"
                            if arm == "deploystega"
                            else "DeployStega protocol v2 random-selection control"
                            if arm == "random_selection"
                            else (
                                "canonical Huffman over immutable GPT-2"
                                if arm == "huffman_gpt2"
                                else "FIMEC"
                            )
                        ),
                        "version": (
                            gpt2_revision
                            if arm == "huffman_gpt2"
                            else (
                                "trace-permutation-v3"
                                if arm == "deploystega"
                                else "protocol-v2"
                                if arm == "random_selection"
                                else "e56ad6619498914fe289d91516febb1fa3be050f"
                            )
                        ),
                    }
                    for arm, (sender, manifest) in arm_paths.items()
                },
            },
        }
        matrix_path = setting_root / "matrix.json"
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
        "analysis_type": "prospective_retrained_capacity_sweep",
        "input_stage": partition,
        "final_partition_acquired": final_partition,
        "carrier_files": len(carrier_files),
        "artifact_class": artifact_class,
        "candidate_count": candidate_count,
        "deploystega_protocol": "trace-permutation-v3",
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
    parser.add_argument("--candidate-count", type=int, default=64)
    parser.add_argument("--seed", type=int, default=20260810)
    parser.add_argument("--channel-key-env", default="DEPLOYSTEGA_CHANNEL_KEY")
    parser.add_argument("--mec-key-env", default="DEPLOYSTEGA_MEC_KEY")
    parser.add_argument("--gpt2-model", default="openai-community/gpt2")
    parser.add_argument("--gpt2-revision", required=True)
    parser.add_argument("--huffman-bits-per-word", type=int, default=3)
    parser.add_argument("--huffman-minimum-tokens", type=int, default=8)
    parser.add_argument("--device", default="cuda" if __import__("torch").cuda.is_available() else "cpu")
    args = parser.parse_args()
    channel_key = os.getenv(args.channel_key_env, "").encode("utf-8")
    mec_key = os.getenv(args.mec_key_env, "").encode("utf-8")
    if len(channel_key) < 32 or len(mec_key) < 32:
        parser.error("selection and MEC key environment variables must each contain 32 bytes")
    result = prepare(
        split_root=args.split_root,
        output_root=args.output_root,
        capacities=[int(value) for value in args.capacities.split(",") if value.strip()],
        artifact_class=args.artifact_class,
        candidate_count=args.candidate_count,
        seed=args.seed,
        channel_key=channel_key,
        mec_key=mec_key,
        gpt2_model=args.gpt2_model,
        gpt2_revision=args.gpt2_revision,
        huffman_bits_per_word=args.huffman_bits_per_word,
        huffman_minimum_tokens=args.huffman_minimum_tokens,
        device=args.device,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
