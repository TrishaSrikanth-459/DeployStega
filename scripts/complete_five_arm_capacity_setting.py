#!/usr/bin/env python3
"""Complete one frozen v5 development capacity with three missing baselines.

The source no-payload and DeployStega arms, carrier files, payload bytes, and
slot budget are read-only.  This program re-decodes the frozen DeployStega arm,
then creates random-selection, Huffman-GPT-2, and pinned FIMEC additions from
the exact same payload files and fit-only codebook.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.huffman_gpt2_baseline import decode as decode_huffman  # noqa: E402
from scripts.huffman_gpt2_baseline import encode as encode_huffman  # noqa: E402
from scripts.mec_baseline import MEC_UPSTREAM_REVISION  # noqa: E402
from scripts.mec_baseline import decode as decode_mec  # noqa: E402
from scripts.mec_baseline import encode as encode_mec  # noqa: E402
from scripts.run_matched_baselines import _validate_matrix  # noqa: E402
from scripts.selection_baseline_arm import decode as decode_selection  # noqa: E402
from scripts.selection_baseline_arm import encode as encode_selection  # noqa: E402
from scripts.trace_permutation_arm import decode as decode_permutation  # noqa: E402

EXPECTED_SOURCE_ANALYSIS = "trace_permutation_v3_development_capacity_sweep"
EXPECTED_SOURCE_SEED = 20260815
EXPECTED_CANDIDATE_COUNT = 64
EXPECTED_CAPACITIES = (32, 64, 128, 256)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _records(path: Path) -> dict[str, tuple[str, int, int]]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("all_decode_success") is not True:
        raise ValueError(f"payload manifest is not an all-success decode: {path}")
    records: dict[str, tuple[str, int, int]] = {}
    for row in value.get("records") or []:
        if row.get("decode_success") is not True:
            raise ValueError(f"payload decode failed for {row.get('pair_id')!r}: {path}")
        pair_id = str(row["pair_id"])
        if pair_id in records:
            raise ValueError(f"duplicate payload pair {pair_id!r}: {path}")
        records[pair_id] = (
            str(row["payload_sha256"]),
            int(row["useful_payload_bits"]),
            int(row["payload_slots"]),
        )
    if not records:
        raise ValueError(f"payload manifest contains no records: {path}")
    return records


def _load_frozen_setting(
    frozen_root: Path,
    capacity_bits: int,
    channel_key: bytes,
) -> tuple[Path, Path, Path, dict[str, tuple[str, int, int]], int]:
    manifest_path = frozen_root / "capacity_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    required = {
        "analysis_type": EXPECTED_SOURCE_ANALYSIS,
        "evidence_stage": "development_only",
        "paper_claim_eligible": False,
        "final_partition_acquired": False,
        "candidate_count": EXPECTED_CANDIDATE_COUNT,
        "seed": EXPECTED_SOURCE_SEED,
    }
    for key, expected in required.items():
        if manifest.get(key) != expected:
            raise ValueError(
                f"frozen capacity manifest {key!r} must be {expected!r}, "
                f"got {manifest.get(key)!r}"
            )
    if hashlib.sha256(channel_key).hexdigest() != manifest.get("channel_key_sha256"):
        raise ValueError("channel key does not match the frozen v5 manifest")
    if capacity_bits not in EXPECTED_CAPACITIES:
        raise ValueError(f"capacity must be one of {EXPECTED_CAPACITIES}")
    settings = {
        int(row["useful_payload_bits"]): row for row in manifest.get("settings") or []
    }
    if set(settings) != set(EXPECTED_CAPACITIES):
        raise ValueError("frozen source does not contain the four locked capacities")
    setting = settings[capacity_bits]
    setting_root = (frozen_root / str(setting["matrix"])).resolve().parent
    matrix_path = setting_root / "matrix.json"
    matrix = json.loads(matrix_path.read_text(encoding="utf-8"))
    if set(matrix.get("arms") or {}) != {"no_payload", "deploystega"}:
        raise ValueError("frozen source matrix must contain exactly its original two arms")
    if (
        matrix.get("evidence_label") != "trace_permutation_v3_development_tuning_only"
        or matrix.get("paper_claim_eligible") is not False
    ):
        raise ValueError("frozen source matrix claim gates are invalid")
    benign_dir, _arms, validation = _validate_matrix(
        matrix, manifest_dir=setting_root, allow_incomplete=True
    )
    if validation["common_carrier_files"] != int(manifest["carrier_files"]):
        raise ValueError("frozen carrier count differs from its manifest")
    slots = int(setting["payload_slots"])
    payload_manifest = setting_root / "arms" / "deploystega" / "payload_manifest.json"
    reference = _records(payload_manifest)
    expected_tuple_values = {(capacity_bits, slots)}
    observed_tuple_values = {(bits, used_slots) for _digest, bits, used_slots in reference.values()}
    if observed_tuple_values != expected_tuple_values:
        raise ValueError("frozen payload manifest does not match its capacity and slot budget")
    payload_dir = setting_root / "payloads"
    payload_files = {path.stem: path for path in payload_dir.glob("*.bin")}
    if set(payload_files) != set(reference):
        raise ValueError("frozen payload file set differs from the decoded manifest")
    for pair_id, path in payload_files.items():
        digest, bits, _used_slots = reference[pair_id]
        if path.stat().st_size * 8 != bits or _sha256_file(path) != digest:
            raise ValueError(f"frozen payload bytes do not match manifest for {pair_id}")
    return setting_root, benign_dir, payload_dir, reference, slots


def _assert_same_payload(
    reference: Mapping[str, tuple[str, int, int]],
    path: Path,
    arm: str,
) -> None:
    observed = _records(path)
    if observed != dict(reference):
        raise ValueError(
            f"{arm} does not use the frozen decoded payload hashes, useful bits, "
            "and slot budget"
        )


def complete_setting(
    *,
    frozen_root: Path,
    codebook_dir: Path,
    output_root: Path,
    capacity_bits: int,
    channel_key: bytes,
    mec_key: bytes,
    source_archive_sha256: str,
    gpt2_model: str,
    gpt2_revision: str,
    huffman_bits_per_word: int,
    huffman_minimum_tokens: int,
    device: str,
) -> dict[str, Any]:
    if output_root.exists() and any(output_root.iterdir()):
        raise ValueError(f"output root is not empty: {output_root}")
    if len(channel_key) < 32 or len(mec_key) < 32:
        raise ValueError("channel and MEC keys must each contain at least 32 bytes")
    source_setting, benign_dir, payload_dir, reference, slots = _load_frozen_setting(
        frozen_root.resolve(), capacity_bits, channel_key
    )
    output_root.mkdir(parents=True, exist_ok=True)
    payload_bytes = capacity_bits // 8

    redecoded_path = output_root / "source_deploystega_redecode.json"
    redecoded = decode_permutation(
        covert_dir=source_setting / "arms" / "deploystega" / "sender",
        session_manifest_dir=source_setting / "arms" / "deploystega" / "sessions",
        expectations_path=(
            source_setting / "arms" / "deploystega" / "sender_private_expectations.json"
        ),
        output_path=redecoded_path,
        key=channel_key,
    )
    if not redecoded["all_decode_success"]:
        raise ValueError("frozen DeployStega independent re-decode failed")
    _assert_same_payload(reference, redecoded_path, "frozen DeployStega re-decode")

    random_root = output_root / "arms" / "random_selection"
    encode_selection(
        arm="random_selection",
        carrier_dir=benign_dir,
        codebook_dir=codebook_dir,
        payload_dir=payload_dir,
        output_dir=random_root / "sender",
        session_manifest_dir=random_root / "sessions",
        expectations_path=random_root / "sender_private_expectations.json",
        key=channel_key,
        artifact_class="Commit",
        slots=slots,
        payload_bytes=payload_bytes,
        candidate_count=EXPECTED_CANDIDATE_COUNT,
        min_body_chars=1,
        max_body_chars=4000,
    )
    random_manifest = random_root / "payload_manifest.json"
    decode_selection(
        covert_dir=random_root / "sender",
        codebook_dir=codebook_dir,
        session_manifest_dir=random_root / "sessions",
        expectations_path=random_root / "sender_private_expectations.json",
        output_path=random_manifest,
        key=channel_key,
    )
    _assert_same_payload(reference, random_manifest, "random_selection")

    huffman_root = output_root / "arms" / "huffman_gpt2"
    encode_huffman(
        carrier_dir=benign_dir,
        payload_dir=payload_dir,
        output_dir=huffman_root / "sender",
        expectations_path=huffman_root / "sender_private_expectations.json",
        artifact_class="Commit",
        slots=slots,
        payload_bytes=payload_bytes,
        model_name=gpt2_model,
        revision=gpt2_revision,
        bits_per_word=huffman_bits_per_word,
        minimum_tokens=huffman_minimum_tokens,
        seed=EXPECTED_SOURCE_SEED,
        device=device,
    )
    huffman_manifest = huffman_root / "payload_manifest.json"
    decode_huffman(
        covert_dir=huffman_root / "sender",
        expectations_path=huffman_root / "sender_private_expectations.json",
        output_path=huffman_manifest,
        device=device,
    )
    _assert_same_payload(reference, huffman_manifest, "huffman_gpt2")

    mec_root = output_root / "arms" / "mec"
    encode_mec(
        carrier_dir=benign_dir,
        codebook_path=codebook_dir / "codebook_pool.jsonl",
        payload_dir=payload_dir,
        output_dir=mec_root / "sender",
        expectations_path=mec_root / "sender_private_expectations.json",
        key=mec_key,
        slots=slots,
        payload_bytes=payload_bytes,
        seed=EXPECTED_SOURCE_SEED,
        artifact_class="Commit",
    )
    mec_manifest = mec_root / "payload_manifest.json"
    decode_mec(
        covert_dir=mec_root / "sender",
        codebook_path=codebook_dir / "codebook_pool.jsonl",
        expectations_path=mec_root / "sender_private_expectations.json",
        output_path=mec_manifest,
        key=mec_key,
        seed=EXPECTED_SOURCE_SEED,
    )
    _assert_same_payload(reference, mec_manifest, "mec")

    matrix = {
        "schema_version": 1,
        "evidence_label": "corrected_five_arm_capacity_matched_development_only",
        "paper_claim_eligible": False,
        "benign_dir": "benign",
        "arms": {
            "no_payload": {
                "covert_dir": "arms/no_payload",
                "implementation": "unchanged carrier control",
                "version": "1",
            },
            "random_selection": {
                "covert_dir": "arms/random_selection/sender",
                "payload_manifest": "arms/random_selection/payload_manifest.json",
                "implementation": "DeployStega protocol v2 random-selection control",
                "version": "protocol-v2",
            },
            "deploystega": {
                "covert_dir": "arms/deploystega/sender",
                "payload_manifest": "arms/deploystega/payload_manifest.json",
                "implementation": "DeployStega stratified trace-permutation protocol v3",
                "version": "trace-permutation-v3",
            },
            "huffman_gpt2": {
                "covert_dir": "arms/huffman_gpt2/sender",
                "payload_manifest": "arms/huffman_gpt2/payload_manifest.json",
                "implementation": "canonical Huffman over immutable GPT-2",
                "version": gpt2_revision,
            },
            "mec": {
                "covert_dir": "arms/mec/sender",
                "payload_manifest": "arms/mec/payload_manifest.json",
                "implementation": "FIMEC",
                "version": MEC_UPSTREAM_REVISION,
            },
        },
    }
    matrix_path = output_root / "matrix_five_arm.json"
    matrix_path.write_text(json.dumps(matrix, indent=2) + "\n", encoding="utf-8")
    report = {
        "schema_version": 1,
        "status": "pass",
        "evidence_stage": "development_only",
        "paper_claim_eligible": False,
        "source_archive_sha256": source_archive_sha256,
        "source_capacity_manifest_sha256": _sha256_file(
            frozen_root / "capacity_manifest.json"
        ),
        "source_matrix_sha256": _sha256_file(source_setting / "matrix.json"),
        "capacity_bits": capacity_bits,
        "payload_slots": slots,
        "carrier_files": len(reference),
        "payload_records": len(reference),
        "all_five_arms_use_identical_payload_hashes_bits_and_slots": True,
        "frozen_deploystega_redecoded": True,
        "gpt2_revision": gpt2_revision,
        "mec_revision": MEC_UPSTREAM_REVISION,
    }
    (output_root / "completion_report.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frozen-root", type=Path, required=True)
    parser.add_argument("--codebook-dir", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--capacity-bits", type=int, required=True)
    parser.add_argument("--source-archive-sha256", required=True)
    parser.add_argument("--gpt2-model", default="openai-community/gpt2")
    parser.add_argument("--gpt2-revision", required=True)
    parser.add_argument("--huffman-bits-per-word", type=int, default=3)
    parser.add_argument("--huffman-minimum-tokens", type=int, default=8)
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--channel-key-env", default="DEPLOYSTEGA_CHANNEL_KEY")
    parser.add_argument("--mec-key-env", default="DEPLOYSTEGA_MEC_KEY")
    args = parser.parse_args()
    result = complete_setting(
        frozen_root=args.frozen_root,
        codebook_dir=args.codebook_dir,
        output_root=args.output_root,
        capacity_bits=args.capacity_bits,
        channel_key=os.getenv(args.channel_key_env, "").encode("utf-8"),
        mec_key=os.getenv(args.mec_key_env, "").encode("utf-8"),
        source_archive_sha256=args.source_archive_sha256,
        gpt2_model=args.gpt2_model,
        gpt2_revision=args.gpt2_revision,
        huffman_bits_per_word=args.huffman_bits_per_word,
        huffman_minimum_tokens=args.huffman_minimum_tokens,
        device=args.device,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
