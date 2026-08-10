from __future__ import annotations

import json
from pathlib import Path

from routing.semantic.selection_encoder import (
    PublicSlotContext,
    SelectionSession,
    write_session_manifest,
)
from scripts.build_research_splits import SplitBuildError, build_research_splits
from scripts.build_structural_parity_dataset import build_structural_parity_dataset
from scripts.validate_research_splits import validate_split_root


def _write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def _trace(timestamp: float, actor: str, repository: str, text: str):
    return [
        {
            "role": "sender",
            "user_key": actor,
            "epoch": 0,
            "artifact_class": "PullRequest",
            "identifier": [repository, "project", 1],
            "url": f"https://github.com/{repository}/project/pull/1",
            "timestamp": timestamp,
            "action_type": "edit",
            "semantic_text": text,
        }
    ]


def test_split_builder_creates_time_identity_and_text_disjoint_outputs(tmp_path):
    source = tmp_path / "source"
    _write_jsonl(source / "early.jsonl", _trace(100, "early-user", "early-owner", "early unique codebook text"))
    _write_jsonl(source / "development.jsonl", _trace(200, "dev-user", "dev-owner", "development unique text"))
    _write_jsonl(source / "evaluation.jsonl", _trace(300, "eval-user", "eval-owner", "evaluation unique text"))
    output = tmp_path / "splits"

    build_research_splits(
        input_dir=source,
        output_root=output,
        codebook_end=150,
        development_end=250,
        overwrite=False,
    )
    result = validate_split_root(output)

    assert result["status"] == "valid"
    assert result["codebook_texts"] == 1
    assert result["development_texts"] == 1
    assert result["evaluation_texts"] == 1


def test_split_builder_normalizes_actor_aliases_and_casefolds_text_overlap(tmp_path):
    source = tmp_path / "source"
    early = _trace(100, "Alice", "early-owner", "early text")
    development = _trace(200, "temporary", "dev-owner", "Same Semantic Text")
    development[0].pop("user_key")
    development[0]["login"] = "alice"
    development_case = _trace(210, "dev-case-user", "dev-case-owner", "Same Semantic Text")
    evaluation = _trace(300, "eval-user", "eval-owner", "same semantic text")
    _write_jsonl(source / "early.jsonl", early)
    _write_jsonl(
        source / "early_independent.jsonl",
        _trace(110, "early-independent", "early-independent-owner", "independent early text"),
    )
    _write_jsonl(source / "development.jsonl", development)
    _write_jsonl(source / "development_case.jsonl", development_case)
    _write_jsonl(
        source / "development_independent.jsonl",
        _trace(220, "dev-independent", "dev-independent-owner", "independent dev text"),
    )
    _write_jsonl(source / "evaluation.jsonl", evaluation)

    summary = build_research_splits(
        input_dir=source,
        output_root=tmp_path / "splits",
        codebook_end=150,
        development_end=250,
        overwrite=False,
    )

    assert summary["counts"]["identity_overlap_traces_excluded"] == 2
    assert summary["counts"]["development_text_overlap_traces_excluded"] == 1


def test_split_builder_rejects_an_empty_required_split(tmp_path):
    source = tmp_path / "source"
    _write_jsonl(source / "early.jsonl", _trace(100, "early-user", "early-owner", "early text"))
    _write_jsonl(source / "evaluation.jsonl", _trace(300, "eval-user", "eval-owner", "eval text"))

    try:
        build_research_splits(
            input_dir=source,
            output_root=tmp_path / "splits",
            codebook_end=150,
            development_end=250,
            overwrite=False,
        )
    except SplitBuildError as exc:
        assert "no development traces remain" in str(exc)
    else:
        raise AssertionError("an empty development split must be rejected")


def test_split_builder_rejects_near_duplicate_text_and_accepts_content_writes(tmp_path):
    source = tmp_path / "source"
    early = _trace(
        100,
        "early-user",
        "early-owner",
        "Completely separate codebook wording for early activity",
    )
    early[0]["action_type"] = "comment"
    _write_jsonl(source / "early.jsonl", early)
    _write_jsonl(
        source / "development-near.jsonl",
        _trace(200, "dev-near", "dev-near-owner", "alpha beta gamma delta epsilon zeta changed"),
    )
    _write_jsonl(
        source / "development-clean.jsonl",
        _trace(210, "dev-clean", "dev-clean-owner", "independent development wording"),
    )
    _write_jsonl(
        source / "evaluation.jsonl",
        _trace(300, "eval-user", "eval-owner", "alpha beta gamma delta epsilon zeta original"),
    )

    summary = build_research_splits(
        input_dir=source,
        output_root=tmp_path / "splits",
        codebook_end=150,
        development_end=250,
        overwrite=False,
        text_overlap_threshold=0.5,
        text_shingle_size=3,
        require_explicit_identity=True,
    )

    assert summary["counts"]["development_text_overlap_traces_excluded"] == 1
    pool = _write_read(tmp_path / "splits/codebook_train/codebook_pool.jsonl")
    assert pool[0]["source_action_type"] == "comment"


def test_structural_parity_uses_exact_final_carrier_and_session_slots(tmp_path):
    carriers = tmp_path / "carriers"
    covert = tmp_path / "generated/sender"
    sessions = tmp_path / "generated/receiver_session_manifests"
    carrier_rows = [
        {
            "role": "sender",
            "epoch": 0,
            "artifact_class": "PullRequest",
            "identifier": ["owner", "repo", 1],
            "url": "https://github.com/owner/repo/pull/1",
            "timestamp": 100.0,
            "action_type": "edit",
            "artifact_title": "maintenance update",
            "semantic_text": "original carrier text",
        },
        {
            "role": "sender",
            "epoch": 1,
            "artifact_class": "Repository",
            "identifier": ["owner", "repo"],
            "url": "https://github.com/owner/repo",
            "timestamp": 200.0,
            "action_type": "view",
            "semantic_text": "unchanged repository text",
        },
    ]
    covert_rows = [dict(row) for row in carrier_rows]
    covert_rows[0]["semantic_text"] = "selected codebook text"
    _write_jsonl(carriers / "carrier.jsonl", carrier_rows)
    _write_jsonl(covert / "trace_000000.jsonl", covert_rows)

    context = PublicSlotContext.from_event(carrier_rows[0], sequence=0)
    session = SelectionSession(
        channel_id="test",
        message_id="message",
        codebook_id="codebook-id",
        candidate_count=256,
    )
    write_session_manifest(
        sessions / "trace_000000.session.json",
        session=session,
        contexts=[context],
    )
    summary_path = tmp_path / "generated/generation_summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "protocol_version": 2,
                "traces": [
                    {
                        "trace": "trace_000000.jsonl",
                        "source_template": "carrier.jsonl",
                        "receiver_session_manifest": "trace_000000.session.json",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    benign_out, covert_out, result = build_structural_parity_dataset(
        carriers,
        covert,
        tmp_path / "paired",
        generation_summary_path=summary_path,
        session_manifest_dir=sessions,
    )

    assert result["post_hoc_payload_overlay"] is False
    benign_result = _write_read(benign_out / "trace_000000.jsonl")
    covert_result = _write_read(covert_out / "trace_000000.jsonl")
    assert benign_result[0]["semantic_text"] == "original carrier text"
    assert covert_result[0]["semantic_text"] == "selected codebook text"
    assert benign_result[1] == covert_result[1]


def _write_read(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
