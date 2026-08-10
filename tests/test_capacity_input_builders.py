from __future__ import annotations

import json
import hashlib
from pathlib import Path
from types import SimpleNamespace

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
from scripts import collect_gharchive_capacity_corpus as capacity_collector
from scripts.huffman_gpt2_baseline import _huffman_tree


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


def test_huffman_tree_is_deterministic_and_prefix_free():
    _root_one, codes_one = _huffman_tree([0.4, 0.3, 0.2, 0.1])
    _root_two, codes_two = _huffman_tree([0.4, 0.3, 0.2, 0.1])
    assert codes_one == codes_two
    values = list(codes_one.values())
    for left_index, left in enumerate(values):
        for right_index, right in enumerate(values):
            if left_index != right_index:
                assert right[: len(left)] != left


def test_disk_bounded_capacity_collector_removes_staging_database(tmp_path: Path, monkeypatch):
    def event(actor: int, repository: int, event_id: str, created_at: str) -> dict:
        return {
            "id": event_id,
            "type": "PushEvent",
            "public": True,
            "actor": {"id": actor, "login": f"user-{actor}"},
            "repo": {"id": repository, "name": f"org/repo-{repository}"},
            "created_at": created_at,
            "payload": {
                "commits": [
                    {"sha": f"sha-{event_id}", "message": f"unique message {event_id}"}
                ]
            },
        }

    by_date = {
        "2025-01-01": [event(1, 11, "fit-a", "2025-01-01T00:00:00Z"), event(1, 11, "fit-b", "2025-01-01T00:01:00Z")],
        "2025-02-01": [event(2, 22, "dev-a", "2025-02-01T00:00:00Z"), event(2, 22, "dev-b", "2025-02-01T00:01:00Z")],
        "2025-03-01": [event(3, 33, "eval-a", "2025-03-01T00:00:00Z"), event(3, 33, "eval-b", "2025-03-01T00:01:00Z")],
    }

    def fake_iter_hour(date: str, hour: int):
        digest = hashlib.sha256()
        return iter(by_date[date]), {
            "url": f"https://example.invalid/{date}-{hour}.json.gz",
            "etag": None,
            "last_modified": None,
            "content_length": None,
            "_hashing_reader": SimpleNamespace(digest=digest, bytes_read=0),
        }

    monkeypatch.setattr(capacity_collector, "_iter_hour", fake_iter_hour)
    output = tmp_path / "corpus"
    report = capacity_collector.collect(
        windows={
            "codebook_train": ("2025-01-01", [0]),
            "development": ("2025-02-01", [0]),
            "evaluation": ("2025-03-01", [0]),
        },
        output_root=output,
        minimum_events_per_trace=2,
        maximum_events_per_trace=10,
        target_traces_per_window=1,
        minimum_content_slots={"codebook_train": 1, "development": 1, "evaluation": 1},
        required_artifact_class="Commit",
        seed=42,
    )
    assert report["staging_database_persisted"] is False
    assert not (output / ".capacity_staging.sqlite3").exists()
    assert all(
        len(list((output / name).glob("*.jsonl"))) == 1
        for name in ("codebook_train", "development", "evaluation")
    )
