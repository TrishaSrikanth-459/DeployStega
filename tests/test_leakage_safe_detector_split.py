from __future__ import annotations

import csv
import json
from argparse import Namespace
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


def test_strict_audit_allows_partition_unique_text_label_signal(tmp_path):
    benign, covert = _paired_fixture(tmp_path)
    for path in sorted(covert.glob("*.jsonl")):
        value = json.loads(path.read_text(encoding="utf-8"))
        value["semantic_text"] = f"generated text for {path.stem}"
        path.write_text(json.dumps(value) + "\n", encoding="utf-8")
    entries = evaluation.build_file_entries(
        str(benign),
        str(covert),
        "user_key",
        connect_repositories=True,
    )
    trainval, test = evaluation.split_entries_by_group(entries, 0.25, 42, "train/test")
    fit, validation = evaluation.split_entries_by_group(
        trainval,
        0.34,
        59,
        "fit/validation",
    )

    report = evaluation.audit_split_boundaries(fit, validation, test, enforce=True)

    assert report["status"] == "pass"
    assert report["normalized_text_balance_scope"] == "cross_partition_recurrence_only"


def test_strict_audit_rejects_cross_partition_text_label_imbalance(tmp_path):
    benign, covert = _paired_fixture(tmp_path)
    repeated = json.loads((covert / "trace_002.jsonl").read_text(encoding="utf-8"))
    repeated["semantic_text"] = "message for event-a"
    (covert / "trace_002.jsonl").write_text(
        json.dumps(repeated) + "\n",
        encoding="utf-8",
    )
    entries = evaluation.build_file_entries(
        str(benign),
        str(covert),
        "user_key",
        connect_repositories=True,
    )
    fit = [entry for entry in entries if entry.carrier_id == "trace_000.jsonl"]
    validation = [entry for entry in entries if entry.carrier_id == "trace_002.jsonl"]
    test = [entry for entry in entries if entry.carrier_id == "trace_003.jsonl"]

    with pytest.raises(ValueError, match="normalized_text_label_imbalance"):
        evaluation.audit_split_boundaries(fit, validation, test, enforce=True)


def test_generated_text_recurrence_is_reported_without_becoming_identity_leakage(tmp_path):
    benign, covert = _paired_fixture(tmp_path)
    for name in ("trace_002.jsonl", "trace_003.jsonl"):
        value = json.loads((covert / name).read_text(encoding="utf-8"))
        value["semantic_text"] = "shared generated baseline output"
        (covert / name).write_text(json.dumps(value) + "\n", encoding="utf-8")
    entries = evaluation.build_file_entries(
        str(benign),
        str(covert),
        "user_key",
        connect_repositories=True,
    )
    fit = [entry for entry in entries if entry.carrier_id == "trace_000.jsonl"]
    validation = [entry for entry in entries if entry.carrier_id == "trace_002.jsonl"]
    test = [entry for entry in entries if entry.carrier_id == "trace_003.jsonl"]

    report = evaluation.audit_split_boundaries(
        fit,
        validation,
        test,
        enforce=True,
        recurrent_text_policy="diagnostic",
    )

    assert report["status"] == "pass"
    assert report["normalized_text_label_imbalance_policy"] == "diagnostic"
    assert report["normalized_text_label_imbalance_is_fatal"] is False
    assert report["normalized_text_label_balance"]["validation"]["imbalanced_hashes"] == 1
    assert report["normalized_text_label_balance"]["test"]["imbalanced_hashes"] == 1


def test_engineered_split_preparation_propagates_generated_text_policy(
    tmp_path,
    monkeypatch,
):
    benign, covert = _paired_fixture(tmp_path)

    class ExpectedAuditStop(Exception):
        pass

    def capture_audit(fit, validation, test, *, enforce, recurrent_text_policy):
        assert fit and validation and test
        assert enforce is True
        assert recurrent_text_policy == "diagnostic"
        raise ExpectedAuditStop

    monkeypatch.setattr(evaluation, "audit_split_boundaries", capture_audit)
    args = Namespace(
        benign_dir=str(benign),
        covert_dir=str(covert),
        group_key="user_key",
        strict_split_audit=True,
        recurrent_text_policy="diagnostic",
        test_size=0.25,
        validation_size=0.34,
        seed=42,
    )

    with pytest.raises(ExpectedAuditStop):
        evaluation.prepare_engineered_evaluation_split(args)


def test_engineered_evaluation_reaches_result_serialization(tmp_path):
    benign = tmp_path / "benign"
    covert = tmp_path / "covert"
    benign.mkdir()
    covert.mkdir()
    for index in range(40):
        filename = f"trace_{index:03d}.jsonl"
        for directory in (benign, covert):
            _write_trace(
                directory / filename,
                actor=f"actor-{index}",
                repository=f"repo-{index}",
                source_event=f"event-{index}",
                text=f"message for event {index}",
            )

    output = tmp_path / "output"
    result = evaluation.run_engineered_evaluation(
        Namespace(
            benign_dir=str(benign),
            covert_dir=str(covert),
            group_key="user_key",
            strict_split_audit=True,
            recurrent_text_policy="fatal",
            test_size=0.25,
            validation_size=0.25,
            seed=42,
            max_files_per_class=None,
            manifest_path="",
            features="behavioral",
            preclassifier_normalization="raw",
            semantic_lm_revision="",
            semantic_embedding_revision="",
            semantic_cache_path="",
            no_progress=True,
            workers=1,
            user_key="role",
            classifier="rf",
            target_fpr=0.05,
            epsilon_smoothing=1e-6,
            output_dir=str(output),
            allow_schema_mismatch=False,
        )
    )

    assert result["max_files_per_class"] is None
    assert result["n_fit"] > 0
    assert result["n_validation"] > 0
    assert result["n_test"] > 0
    assert (output / "results.json").is_file()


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


def test_incomplete_checkpoint_does_not_disclose_metrics(tmp_path):
    matched._write_live_checkpoint(
        output_root=tmp_path,
        runs=[
            {
                "observer_view": "raw",
                "seed": 42,
                "arm": "deploystega",
                "roc_auc": 0.99,
                "auc_ci_low": 0.98,
                "auc_ci_high": 1.0,
            }
        ],
        expected_run_count=50,
        status="in_progress",
    )

    checkpoint = json.loads(
        (tmp_path / "preliminary_results.json").read_text(encoding="utf-8")
    )
    assert checkpoint["completed_run_count"] == 1
    assert checkpoint["runs"] == [
        {
            "observer_view": "raw",
            "seed": 42,
            "arm": "deploystega",
            "status": "completed",
        }
    ]


def test_all_arm_preflight_accepts_generated_partition_unique_text(tmp_path):
    benign, covert = _paired_fixture(tmp_path)
    for path in sorted(covert.glob("*.jsonl")):
        value = json.loads(path.read_text(encoding="utf-8"))
        value["semantic_text"] = f"generated baseline text for {path.stem}"
        path.write_text(json.dumps(value) + "\n", encoding="utf-8")

    reports = matched._preflight_split_audits(
        benign_dir=benign,
        arms={"huffman_gpt2": {"covert_dir": covert}},
        seeds=[42],
        test_size=0.25,
        validation_size=0.34,
        minimum_test_groups=1,
    )

    assert [(item["arm"], item["seed"], item["status"]) for item in reports] == [
        ("huffman_gpt2", 42, "pass")
    ]
    assert reports[0]["text_behavior"] == "text_generating"
    assert reports[0]["recurrent_text_policy"] == "diagnostic"


def test_all_arm_preflight_reports_recurrent_generated_text(tmp_path):
    benign, covert = _paired_fixture(tmp_path)
    for path in sorted(covert.glob("*.jsonl")):
        value = json.loads(path.read_text(encoding="utf-8"))
        value["semantic_text"] = "shared generated baseline output"
        path.write_text(json.dumps(value) + "\n", encoding="utf-8")

    reports = matched._preflight_split_audits(
        benign_dir=benign,
        arms={"mec": {"covert_dir": covert}},
        seeds=[42],
        test_size=0.25,
        validation_size=0.34,
        minimum_test_groups=1,
    )

    audit = reports[0]["split_leakage_audit"]
    assert reports[0]["status"] == "pass"
    assert reports[0]["recurrent_text_policy"] == "diagnostic"
    assert any(
        value["imbalanced_hashes"] > 0
        for value in audit["normalized_text_label_balance"].values()
    )


def test_all_arm_preflight_keeps_recurrent_text_fatal_for_preserving_arm(tmp_path):
    benign, covert = _paired_fixture(tmp_path)
    for path in sorted(covert.glob("*.jsonl")):
        value = json.loads(path.read_text(encoding="utf-8"))
        value["semantic_text"] = "shared generated baseline output"
        path.write_text(json.dumps(value) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="normalized_text_label_imbalance"):
        matched._preflight_split_audits(
            benign_dir=benign,
            arms={"deploystega": {"covert_dir": covert}},
            seeds=[42],
            test_size=0.25,
            validation_size=0.34,
            minimum_test_groups=1,
        )


@pytest.mark.parametrize(
    ("arm_name", "expected_policy"),
    [
        ("no_payload", "fatal"),
        ("deploystega", "fatal"),
        ("random_selection", "diagnostic"),
        ("huffman_gpt2", "diagnostic"),
        ("mec", "diagnostic"),
    ],
)
def test_matrix_runner_propagates_frozen_arm_text_policy(
    tmp_path,
    monkeypatch,
    arm_name,
    expected_policy,
):
    benign, covert = _paired_fixture(tmp_path)
    matrix_path = tmp_path / f"matrix-{arm_name}.json"
    matrix_path.write_text("{}\n", encoding="utf-8")

    monkeypatch.setattr(
        matched,
        "_validate_matrix",
        lambda *args, **kwargs: (
            benign,
            {arm_name: {"covert_dir": covert}},
            {},
        ),
    )
    monkeypatch.setattr(matched, "_preflight_split_audits", lambda **kwargs: [])

    class ExpectedRunStop(Exception):
        pass

    def capture_run(args):
        assert args.strict_split_audit is True
        assert args.recurrent_text_policy == expected_policy
        raise ExpectedRunStop

    monkeypatch.setattr(matched, "run_engineered_evaluation", capture_run)

    with pytest.raises(ExpectedRunStop):
        matched.run_matrix(
            matrix_path=matrix_path,
            output_root=tmp_path / f"output-{arm_name}",
            observer_views=["drop_lm_length"],
            seeds=[42],
            features="behavioral",
            classifier="rf",
            target_fpr=0.05,
            test_size=0.25,
            validation_size=0.34,
            workers=1,
            manifest_path="",
            allow_incomplete=False,
            semantic_lm_revision="",
            semantic_embedding_revision="",
            semantic_cache_path="",
            equivalence_margin=0.05,
            minimum_test_groups=1,
        )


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
