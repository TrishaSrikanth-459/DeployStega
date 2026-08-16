from __future__ import annotations

import csv
import json
from pathlib import Path

import numpy as np
import pytest

from features.feature_set import FeatureSet
from scripts import adversarial_evaluation as evaluation
from scripts import run_matched_baselines as matched


def _write_trace(
    path: Path,
    *,
    actor: str,
    repository: str,
    source_event: str,
    text: str,
) -> None:
    value = {
        "role": "user",
        "user_key": actor,
        "actor_id": actor,
        "repository_id": repository,
        "epoch": 0,
        "artifact_class": "Commit",
        "identifier": [repository, "Commit", source_event],
        "url": f"https://github.com/example/{repository}/commit/{source_event}",
        "timestamp": 1.0,
        "action_type": "create",
        "semantic_text": text,
        "source_event_id_sha256": source_event,
    }
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def _paired_fixture(tmp_path: Path) -> tuple[Path, Path]:
    benign = tmp_path / "benign"
    covert = tmp_path / "covert"
    benign.mkdir()
    covert.mkdir()
    rows = [
        ("trace_000.jsonl", "actor-a", "shared-repo", "event-a"),
        ("trace_001.jsonl", "actor-b", "shared-repo", "event-b"),
        ("trace_002.jsonl", "actor-c", "repo-c", "event-c"),
        ("trace_003.jsonl", "actor-d", "repo-d", "event-d"),
        ("trace_004.jsonl", "actor-e", "repo-e", "event-e"),
    ]
    for filename, actor, repository, source_event in rows:
        for directory in (benign, covert):
            _write_trace(
                directory / filename,
                actor=actor,
                repository=repository,
                source_event=source_event,
                text=f"message for {source_event}",
            )
    return benign, covert


def test_connected_components_keep_shared_repositories_and_pairs_together(tmp_path):
    benign, covert = _paired_fixture(tmp_path)
    entries = evaluation.build_file_entries(
        str(benign),
        str(covert),
        "user_key",
        connect_repositories=True,
    )

    by_carrier = {}
    for entry in entries:
        by_carrier.setdefault(entry.carrier_id, set()).add(entry.group)
    assert all(len(groups) == 1 for groups in by_carrier.values())
    assert by_carrier["trace_000.jsonl"] == by_carrier["trace_001.jsonl"]

    trainval, test = evaluation.split_entries_by_group(entries, 0.25, 42, "train/test")
    fit, validation = evaluation.split_entries_by_group(
        trainval,
        0.34,
        59,
        "fit/validation",
    )
    report = evaluation.audit_split_boundaries(fit, validation, test, enforce=True)

    assert report["status"] == "pass"
    for entity in ("actor", "repository", "source_event", "carrier"):
        assert set(report["cross_partition_intersections"][entity].values()) == {0}
    assert all(
        value["imbalanced_hashes"] == 0
        for value in report["normalized_text_label_balance"].values()
    )


def test_strict_audit_rejects_repository_crossing(tmp_path):
    benign, covert = _paired_fixture(tmp_path)
    entries = evaluation.build_file_entries(
        str(benign),
        str(covert),
        "user_key",
        connect_repositories=False,
    )
    fit = [entry for entry in entries if entry.carrier_id == "trace_000.jsonl"]
    test = [entry for entry in entries if entry.carrier_id == "trace_001.jsonl"]
    validation = [entry for entry in entries if entry.carrier_id == "trace_002.jsonl"]

    with pytest.raises(ValueError, match="repository"):
        evaluation.audit_split_boundaries(fit, validation, test, enforce=True)


def test_strict_audit_rejects_normalized_text_label_imbalance(tmp_path):
    benign, covert = _paired_fixture(tmp_path)
    entries = evaluation.build_file_entries(
        str(benign),
        str(covert),
        "user_key",
        connect_repositories=True,
    )
    fit = [
        entry
        for entry in entries
        if entry.carrier_id == "trace_000.jsonl" and entry.label == 0
    ]

    with pytest.raises(ValueError, match="normalized_text_label_imbalance"):
        evaluation.audit_split_boundaries(fit, [], [], enforce=True)


def test_fit_only_schema_excludes_validation_only_coordinates():
    fit_sets = [
        FeatureSet({"shared": [1.0]}),
        FeatureSet({"shared": [2.0]}),
    ]
    labels = np.array([0, 1], dtype=int)
    validation_only = FeatureSet({"shared": [3.0], "validation_only": [{"x": 1.0}]})

    schema, parity = evaluation.build_fit_only_schema(fit_sets, labels)

    assert parity["matched"] is True
    assert "shared" in schema
    assert "validation_only" not in schema
    assert evaluation.vectorize_feature_sets([validation_only], schema).shape[1] == 12


def test_score_map_uses_carrier_identity_when_component_contains_multiple_traces(tmp_path):
    path = tmp_path / "scores.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["source_file", "group", "label", "score"],
        )
        writer.writeheader()
        for carrier, group, label, score in [
            ("trace_000.jsonl", "component-a", 0, 0.1),
            ("trace_000.jsonl", "component-a", 1, 0.6),
            ("trace_001.jsonl", "component-a", 0, 0.2),
            ("trace_001.jsonl", "component-a", 1, 0.7),
            ("trace_002.jsonl", "component-b", 0, 0.3),
            ("trace_002.jsonl", "component-b", 1, 0.8),
        ]:
            writer.writerow(
                {
                    "source_file": f"/tmp/arm/{carrier}",
                    "group": group,
                    "label": label,
                    "score": score,
                }
            )

    scores = matched._score_map(path)
    assert len(scores) == 6
    assert scores[("trace_000.jsonl", 0)][0] == "component-a"
    delta = matched._paired_auc_delta(scores, scores, seed=42, n_boot=50)
    assert delta["reference_minus_comparison_auc"] == 0.0
