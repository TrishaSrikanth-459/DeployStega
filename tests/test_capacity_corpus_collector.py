from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from scripts import collect_gharchive_capacity_corpus as capacity_collector


def test_disk_bounded_capacity_collector_removes_staging_database(
    tmp_path: Path, monkeypatch
) -> None:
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
                    {
                        "sha": f"sha-{event_id}",
                        "message": f"unique message {event_id}",
                    }
                ]
            },
        }

    by_date = {
        "2025-01-01": [
            event(1, 11, "fit-a", "2025-01-01T00:00:00Z"),
            event(1, 11, "fit-b", "2025-01-01T00:01:00Z"),
        ],
        "2025-02-01": [
            event(2, 22, "dev-a", "2025-02-01T00:00:00Z"),
            event(2, 22, "dev-b", "2025-02-01T00:01:00Z"),
        ],
        "2025-03-01": [
            event(3, 33, "eval-a", "2025-03-01T00:00:00Z"),
            event(3, 33, "eval-b", "2025-03-01T00:01:00Z"),
        ],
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
        minimum_content_slots={
            "codebook_train": 1,
            "development": 1,
            "evaluation": 1,
        },
        required_artifact_class="Commit",
        seed=42,
    )
    assert report["collection_algorithm"] == (
        "disk_bounded_three_pass_sqlite_metadata_selection"
    )
    assert report["staging_database_persisted"] is False
    assert not (output / ".capacity_staging.sqlite3").exists()
    assert all(
        len(list((output / name).glob("*.jsonl"))) == 1
        for name in ("codebook_train", "development", "evaluation")
    )


def test_disk_bounded_collector_can_stop_before_final_acquisition(
    tmp_path: Path, monkeypatch
) -> None:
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
                    {"sha": f"sha-{event_id}", "message": f"unique {event_id}"}
                ]
            },
        }

    by_date = {
        "2025-01-01": [
            event(10, 99, "fit-shared-a", "2025-01-01T00:00:00Z"),
            event(10, 99, "fit-shared-b", "2025-01-01T00:01:00Z"),
            event(1, 11, "fit-a", "2025-01-01T00:00:00Z"),
            event(1, 11, "fit-b", "2025-01-01T00:01:00Z"),
        ],
        "2025-02-01": [
            event(10, 99, "dev-a", "2025-02-01T00:00:00Z"),
            event(10, 99, "dev-b", "2025-02-01T00:01:00Z"),
        ],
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
        },
        output_root=output,
        minimum_events_per_trace=2,
        maximum_events_per_trace=10,
        target_traces_per_window=1,
        minimum_content_slots={"codebook_train": 1, "development": 1},
        required_artifact_class="Commit",
        seed=42,
    )

    assert report["evidence_stage"] == "fit_development_only"
    assert report["final_partition_acquired"] is False
    assert not (output / "evaluation").exists()
    assert report["outcome_blind_text_selection"]["final_partition_acquired"] is False
    assert report["selection"]["exclusion_mode"] == (
        "selected_development_actor_repository_text"
    )
    assert report["selection"]["cross_window_actors"] == 1
    assert report["selection"]["actors_excluded_for_identity_or_repository_overlap"] == 0
    assert report["outcome_blind_text_selection"]["selected_repository_intersection"] == 0
    fit_rows = [
        json.loads(line)
        for line in (output / "codebook_train" / "trace_000000.jsonl")
        .read_text()
        .splitlines()
    ]
    development_rows = [
        json.loads(line)
        for line in (output / "development" / "trace_000000.jsonl")
        .read_text()
        .splitlines()
    ]
    assert {row["repository_id"] for row in fit_rows}.isdisjoint(
        {row["repository_id"] for row in development_rows}
    )
    assert not (output / ".capacity_staging.sqlite3").exists()


def test_fit_development_selection_excludes_selected_development_repositories() -> None:
    candidates = {
        "codebook_train": ["shared-actor", "c-clean"],
        "development": ["shared-actor"],
    }
    texts = {
        "codebook_train": {
            "shared-actor": ["fit shared"],
            "c-clean": ["fit clean"],
        },
        "development": {"shared-actor": ["development clean"]},
    }
    repositories = {
        "codebook_train": {
            "shared-actor": {"shared"},
            "c-clean": {"fit-only"},
        },
        "development": {"shared-actor": {"shared"}},
    }

    selected, report = capacity_collector._select_fit_development_actors(
        candidate_actors=candidates,
        texts=texts,
        repositories=repositories,
        target=1,
        seed=42,
    )

    assert selected == {
        "codebook_train": ["c-clean"],
        "development": ["shared-actor"],
    }
    assert report["selected_repository_intersection"] == 0


def test_outcome_blind_selection_enforces_cross_partition_text_separation() -> None:
    candidates = {
        "codebook_train": ["c1", "c2", "c3", "c4"],
        "development": ["d1", "d2", "d3"],
        "evaluation": ["e1", "e2", "e3"],
    }
    texts = {
        "codebook_train": {
            "c1": ["shared repeated phrase alpha beta"],
            "c2": ["codebook unique phrase two delta"],
            "c3": ["codebook unique phrase three epsilon"],
            "c4": ["codebook unique phrase four zeta"],
        },
        "development": {
            "d1": ["shared repeated phrase alpha beta"],
            "d2": ["development unique phrase two gamma"],
            "d3": ["development unique phrase three theta"],
        },
        "evaluation": {
            "e1": ["shared repeated phrase alpha beta"],
            "e2": ["evaluation unique phrase two lambda"],
            "e3": ["evaluation unique phrase three omega"],
        },
    }
    repositories = {
        window: {actor: {f"repo-{actor}"} for actor in actors}
        for window, actors in candidates.items()
    }
    selected, report = capacity_collector._select_text_disjoint_actors(
        candidate_actors=candidates,
        texts=texts,
        repositories=repositories,
        target=2,
        seed=42,
    )
    selected_again, report_again = capacity_collector._select_text_disjoint_actors(
        candidate_actors=candidates,
        texts=texts,
        repositories=repositories,
        target=2,
        seed=42,
    )
    assert selected_again == selected
    assert report_again == report
    assert all(len(values) == 2 for values in selected.values())
    assert all(value >= 2 for value in report["selected_repositories"].values())

    evaluation_index = capacity_collector._OwnedTextOverlapIndex()
    for actor in selected["evaluation"]:
        evaluation_index.add(actor, texts["evaluation"][actor])
    assert not any(
        evaluation_index.overlaps(text)
        for actor in selected["development"]
        for text in texts["development"][actor]
    )

    later_index = capacity_collector._OwnedTextOverlapIndex()
    for window in ("development", "evaluation"):
        for actor in selected[window]:
            later_index.add(actor, texts[window][actor])
    assert not any(
        later_index.overlaps(text)
        for actor in selected["codebook_train"]
        for text in texts["codebook_train"][actor]
    )
