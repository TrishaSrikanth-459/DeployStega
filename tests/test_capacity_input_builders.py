from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from routing.semantic.selection_encoder import (
    PublicSlotContext,
    SelectionCodebook,
    SelectionDecoder,
    SelectionEncoder,
    SelectionSession,
    codebook_manifest_id,
)
from scripts.build_capacity_split import build_capacity_split
from scripts.collect_gharchive_corpus import content_slot_count
from scripts.huffman_gpt2_baseline import (
    _huffman_tree,
    _slot_bit_lengths,
    _stored_huffman_text,
)
from scripts.select_capacity_partition import select_partition


def test_build_capacity_split_cli_imports_from_repository_root():
    project_root = Path(__file__).resolve().parent.parent
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "scripts/build_capacity_split.py", "--help"],
        cwd=project_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--fit-dir" in result.stdout


def _write_trace(path: Path, *, actor: str, repository: str, timestamp: float, texts: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "role": "user",
            "user_key": actor,
            "actor_id": actor,
            "repository_id": repository,
            "epoch": index,
            "artifact_class": "Commit",
            "identifier": [repository, "Commit", f"{actor}-{index}"],
            "url": f"https://github.com/example/{repository}/commit/{index}",
            "timestamp": timestamp + index,
            "action_type": "create",
            "semantic_text": text,
        }
        for index, text in enumerate(texts)
    ]
    path.write_text(
        "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows),
        encoding="utf-8",
    )


def test_content_slot_count_filters_artifact_and_write_action():
    rows = [
        {"artifact_class": "Commit", "action_type": "create", "semantic_text": "one"},
        {"artifact_class": "Issue", "action_type": "comment", "semantic_text": "two"},
        {"artifact_class": "Commit", "action_type": "view", "semantic_text": "three"},
        {"artifact_class": "Commit", "action_type": "edit", "semantic_text": ""},
    ]
    assert content_slot_count(rows) == 2
    assert content_slot_count(rows, artifact_class="Commit") == 1


def test_random_selection_protocol_round_trips():
    codebook = SelectionCodebook.build(
        [f"real fit-only body {index}" for index in range(32)],
        "Commit",
    )
    codebooks = {"Commit": codebook}
    session = SelectionSession(
        channel_id="test",
        message_id="message",
        codebook_id=codebook_manifest_id(codebooks),
        retrieval_mode="random",
        candidate_count=16,
    )
    contexts = [
        PublicSlotContext(
            sequence=index,
            artifact_class="Commit",
            action_type="create",
            artifact_id=f"commit-{index}",
            public_anchor=f"repository commit {index}",
            anchor_source="public_context",
        )
        for index in range(60)
    ]
    key = b"k" * 32
    encoded = SelectionEncoder(codebooks, channel_key=key).encode(
        b"abc",
        contexts=contexts,
        session=session,
    )
    decoded = SelectionDecoder(codebooks, channel_key=key).decode_bytes(
        encoded.bodies(),
        contexts=contexts[: len(encoded.chunks)],
        session=session,
    )
    assert decoded == b"abc"


def test_capacity_split_is_fit_development_only_and_slot_filtered(tmp_path: Path):
    fit = tmp_path / "fit"
    development = tmp_path / "development"
    _write_trace(
        fit / "fit.jsonl",
        actor="fit-actor",
        repository="fit-repo",
        timestamp=100.0,
        texts=["alpha fit phrase", "beta fit phrase", "gamma fit phrase", "delta fit phrase"],
    )
    _write_trace(
        development / "eligible.jsonl",
        actor="dev-actor",
        repository="dev-repo",
        timestamp=200.0,
        texts=["one development phrase", "two development phrase"],
    )
    _write_trace(
        development / "short.jsonl",
        actor="short-actor",
        repository="short-repo",
        timestamp=200.0,
        texts=["only one development phrase"],
    )
    report = build_capacity_split(
        fit_dir=fit,
        development_dir=development,
        output_root=tmp_path / "out",
        artifact_class="Commit",
        minimum_slots=2,
        target_carriers=1,
        minimum_codebook_candidates=2,
        seed=42,
        text_overlap_threshold=0.8,
        text_shingle_size=5,
    )
    assert report["status"] == "valid"
    assert report["final_partition_acquired"] is False
    assert report["selected_carriers"] == 1


def test_capacity_split_preflights_exact_stratified_permutation_domain(
    tmp_path: Path,
):
    fit = tmp_path / "fit"
    development = tmp_path / "development"
    _write_trace(
        fit / "fit.jsonl",
        actor="fit-actor",
        repository="fit-repo",
        timestamp=100.0,
        texts=[f"fit-only authentic phrase {index}" for index in range(16)],
    )
    messages = [f"development authentic event {index}" for index in range(40)]
    _write_trace(
        development / "eligible.jsonl",
        actor="eligible-actor",
        repository="one-repository",
        timestamp=200.0,
        texts=messages,
    )
    fragmented = development / "fragmented.jsonl"
    _write_trace(
        fragmented,
        actor="fragmented-actor",
        repository="temporary-repository",
        timestamp=200.0,
        texts=[f"fragmented authentic event {index}" for index in range(40)],
    )
    rows = [json.loads(line) for line in fragmented.read_text(encoding="utf-8").splitlines()]
    for index, row in enumerate(rows):
        repository = f"fragmented-repository-{index}"
        row["repository_id"] = repository
        row["identifier"][0] = repository
    fragmented.write_text(
        "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows),
        encoding="utf-8",
    )

    report = build_capacity_split(
        fit_dir=fit,
        development_dir=development,
        output_root=tmp_path / "out",
        artifact_class="Commit",
        minimum_slots=30,
        target_carriers=1,
        minimum_codebook_candidates=16,
        seed=42,
        text_overlap_threshold=0.8,
        text_shingle_size=5,
        require_trace_permutation=True,
        permutation_action_type="create",
        permutation_payload_bytes=1,
        permutation_tag_bytes=8,
        permutation_slack_bits=8,
        preflight_report_path=tmp_path / "preflight-valid.json",
    )

    manifest = json.loads(
        (tmp_path / "out" / "capacity_split_manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert report["trace_permutation_gate_required"] is True
    assert report["minimum_trace_permutation_capacity_bits"] >= 80
    assert manifest["counts"]["slot_eligible_development_traces"] == 2
    assert manifest["counts"]["trace_permutation_rejections"] == 1
    assert manifest["carriers"][0]["trace_permutation_capacity_bits"] >= 80
    assert json.loads(
        (tmp_path / "preflight-valid.json").read_text(encoding="utf-8")
    )["status"] == "valid"

    failed_preflight = tmp_path / "preflight-insufficient.json"
    with pytest.raises(ValueError, match="only 1 identity-clean development traces"):
        build_capacity_split(
            fit_dir=fit,
            development_dir=development,
            output_root=tmp_path / "insufficient",
            artifact_class="Commit",
            minimum_slots=30,
            target_carriers=2,
            minimum_codebook_candidates=16,
            seed=42,
            text_overlap_threshold=0.8,
            text_shingle_size=5,
            require_trace_permutation=True,
            permutation_action_type="create",
            permutation_payload_bytes=1,
            permutation_tag_bytes=8,
            permutation_slack_bits=8,
            preflight_report_path=failed_preflight,
        )
    failed = json.loads(failed_preflight.read_text(encoding="utf-8"))
    assert failed["status"] == "insufficient"
    assert failed["exactly_eligible_development_traces"] == 1


def test_capacity_partition_can_require_stratified_permutation_domain(tmp_path: Path):
    split_root = tmp_path / "split"
    carrier = split_root / "development" / "carriers" / "eligible.jsonl"
    _write_trace(
        carrier,
        actor="development-actor",
        repository="development-repository",
        timestamp=200.0,
        texts=[f"authentic development event {index}" for index in range(40)],
    )
    codebook = split_root / "codebook_train" / "codebook_pool.jsonl"
    _write_trace(
        codebook,
        actor="fit-actor",
        repository="fit-repository",
        timestamp=100.0,
        texts=[f"authentic fit event {index}" for index in range(16)],
    )
    (split_root / "validation_report.json").write_text(
        json.dumps(
            {
                "status": "valid",
                "split_manifest_sha256": "0" * 64,
            }
        ),
        encoding="utf-8",
    )

    report = select_partition(
        split_root=split_root,
        partition="development",
        output_root=tmp_path / "selected",
        artifact_class="Commit",
        minimum_slots=30,
        target_carriers=1,
        minimum_codebook_candidates=16,
        seed=42,
        require_trace_permutation=True,
        permutation_payload_bytes=1,
    )

    assert report["selected_carriers"] == 1
    manifest = json.loads(
        (tmp_path / "selected" / "capacity_split_manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["trace_permutation_gate"]["required"] is True
    assert manifest["carriers"][0]["trace_permutation_capacity_bits"] >= 80


def test_huffman_tree_is_deterministic_and_prefix_free():
    _root_one, codes_one = _huffman_tree([0.4, 0.3, 0.2, 0.1])
    _root_two, codes_two = _huffman_tree([0.4, 0.3, 0.2, 0.1])
    assert codes_one == codes_two
    values = list(codes_one.values())
    for left_index, left in enumerate(values):
        for right_index, right in enumerate(values):
            if left_index != right_index:
                assert right[: len(left)] != left


def test_huffman_decoder_preserves_gpt2_whitespace_tokens():
    text = " leading and trailing whitespace \n"
    assert _stored_huffman_text({"semantic_text": text}) == text


def test_huffman_capacity_matching_allows_cover_only_slots():
    lengths = _slot_bit_lengths(32, 39)
    assert len(lengths) == 39
    assert sum(lengths) == 32
    assert lengths.count(0) == 7
    assert set(lengths) == {0, 1}
