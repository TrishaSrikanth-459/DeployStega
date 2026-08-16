from __future__ import annotations

import hashlib
import json
from pathlib import Path

from scripts.merge_five_arm_capacity_additions import merge


CAPACITIES = (32, 64, 128, 256)


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def _write_trace(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "actor_id": "actor-one",
                "repository_id": "repository-one",
                "timestamp": 1,
                "epoch": 1,
                "artifact_class": "Commit",
                "action_type": "create",
                "semantic_text": "authentic text",
            }
        )
        + "\n",
        encoding="utf-8",
    )


def _payload_manifest(capacity: int, slots: int) -> dict:
    digest = hashlib.sha256(bytes(capacity // 8)).hexdigest()
    return {
        "all_decode_success": True,
        "records": [
            {
                "pair_id": "trace_000000",
                "payload_sha256": digest,
                "decoded_payload_sha256": digest,
                "useful_payload_bits": capacity,
                "payload_slots": slots,
                "decode_success": True,
            }
        ],
    }


def _matrix() -> dict:
    return {
        "schema_version": 1,
        "paper_claim_eligible": False,
        "benign_dir": "benign",
        "arms": {
            "no_payload": {"covert_dir": "arms/no_payload", "version": "1"},
            "random_selection": {
                "covert_dir": "arms/random_selection/sender",
                "payload_manifest": "arms/random_selection/payload_manifest.json",
                "version": "protocol-v2",
            },
            "deploystega": {
                "covert_dir": "arms/deploystega/sender",
                "payload_manifest": "arms/deploystega/payload_manifest.json",
                "version": "trace-permutation-v3",
            },
            "huffman_gpt2": {
                "covert_dir": "arms/huffman_gpt2/sender",
                "payload_manifest": "arms/huffman_gpt2/payload_manifest.json",
                "version": "a" * 40,
            },
            "mec": {
                "covert_dir": "arms/mec/sender",
                "payload_manifest": "arms/mec/payload_manifest.json",
                "version": "b" * 40,
            },
        },
    }


def test_merge_preserves_frozen_tree_and_validates_all_five_arms(tmp_path: Path):
    frozen = tmp_path / "frozen"
    additions = tmp_path / "additions"
    settings = []
    for capacity in CAPACITIES:
        slots = capacity // 8 + 3
        name = f"capacity_{capacity:06d}_bits"
        source_setting = frozen / name
        _write_trace(source_setting / "benign" / "trace_000000.jsonl")
        _write_trace(source_setting / "arms" / "no_payload" / "trace_000000.jsonl")
        _write_trace(
            source_setting / "arms" / "deploystega" / "sender" / "trace_000000.jsonl"
        )
        _write_json(
            source_setting / "arms" / "deploystega" / "payload_manifest.json",
            _payload_manifest(capacity, slots),
        )
        _write_json(source_setting / "matrix.json", {"schema_version": 1})
        settings.append(
            {
                "useful_payload_bits": capacity,
                "payload_slots": slots,
                "matrix": f"{name}/matrix.json",
            }
        )

        addition = additions / name
        for arm in ("random_selection", "huffman_gpt2", "mec"):
            _write_trace(addition / "arms" / arm / "sender" / "trace_000000.jsonl")
            _write_json(
                addition / "arms" / arm / "payload_manifest.json",
                _payload_manifest(capacity, slots),
            )
        _write_json(addition / "matrix_five_arm.json", _matrix())
        _write_json(addition / "source_deploystega_redecode.json", _payload_manifest(capacity, slots))
        _write_json(
            addition / "completion_report.json",
            {
                "status": "pass",
                "capacity_bits": capacity,
                "source_archive_sha256": "c" * 64,
                "paper_claim_eligible": False,
            },
        )

    _write_json(
        frozen / "capacity_manifest.json",
        {
            "schema_version": 1,
            "carrier_files": 1,
            "artifact_class": "Commit",
            "candidate_count": 64,
            "seed": 20260815,
            "settings": settings,
        },
    )
    source_manifest_bytes = (frozen / "capacity_manifest.json").read_bytes()
    output = tmp_path / "merged"
    report = merge(
        frozen_root=frozen,
        additions_root=additions,
        output_root=output,
        source_archive_sha256="c" * 64,
    )
    assert report["status"] == "pass"
    assert report["all_contracts_passed"] is True
    assert report["capacities"] == list(CAPACITIES)
    assert (output / "capacity_manifest.json").read_bytes() == source_manifest_bytes
    completed = json.loads(
        (output / "capacity_manifest_five_arm.json").read_text(encoding="utf-8")
    )
    assert completed["paper_claim_eligible"] is False
    assert completed["required_arms"] == [
        "deploystega",
        "huffman_gpt2",
        "mec",
        "no_payload",
        "random_selection",
    ]
