from __future__ import annotations

import hashlib
import json
import random

import pytest

from scripts.behavioral_prior_validation import (
    artifact_key,
    generate_hierarchical_trace,
    learn_hierarchical_priors,
)
from scripts.build_matched_dyad_manifest import build_manifest
from scripts.collect_gharchive_corpus import normalize_event
from scripts.equivalence import auc_equivalence_decision
from scripts.mec_baseline import CodebookSequenceMarginal, decode, encode
from scripts.matched_pairwise_detector import (
    _jsonl_directory_digest,
    _load_manifest,
    run_matched_pairwise,
)
from scripts.pairwise_coupling_detector import (
    PairwiseEvaluationError,
    _directory_digest,
    _directory_file_manifest,
    validate_observation_manifest_v2,
)


def _event(timestamp: float, cls: str, action: str, identifier: str) -> dict:
    return {
        "timestamp": timestamp,
        "artifact_class": cls,
        "action_type": action,
        "identifier": identifier,
        "url": f"https://example.invalid/{identifier}",
    }


def test_hierarchical_generator_uses_only_fit_artifacts_and_preserves_sessions():
    fit = {
        "fit-a": [
            _event(100, "Issue", "comment", "issue-a"),
            _event(110, "Issue", "comment", "issue-a"),
            _event(4000, "PullRequest", "review", "pull-a"),
            _event(4010, "PullRequest", "review", "pull-a"),
        ],
        "fit-b": [
            _event(200, "Issue", "comment", "issue-b"),
            _event(220, "Issue", "comment", "issue-b"),
            _event(5000, "PullRequest", "review", "pull-b"),
        ],
    }
    priors = learn_hierarchical_priors(fit, session_gap_seconds=1800)
    generated = generate_hierarchical_trace(priors, random.Random(7), 0)

    assert generated
    assert [row["timestamp"] for row in generated] == sorted(row["timestamp"] for row in generated)
    assert len({row["session_index"] for row in generated}) == 2
    fit_artifacts = {artifact_key(row) for trace in fit.values() for row in trace}
    assert {artifact_key(row) for row in generated} <= fit_artifacts
    assert {row["action_type"] for row in generated} <= {"comment", "review"}
    assert priors["model_type"] == "hierarchical_semi_markov_random_effects_v3"


def test_equivalence_requires_precision_and_full_ci_containment():
    passed = auc_equivalence_decision(
        estimate=0.50,
        ci_low=0.45,
        ci_high=0.55,
        margin=0.05,
        confidence=0.95,
        observed_groups=100,
        minimum_groups=100,
    )
    assert passed["equivalent"] is True

    wide = auc_equivalence_decision(
        estimate=0.51,
        ci_low=0.44,
        ci_high=0.56,
        margin=0.05,
        confidence=0.95,
        observed_groups=100,
        minimum_groups=100,
    )
    assert wide["status"] == "not_demonstrated"

    underpowered = auc_equivalence_decision(
        estimate=0.50,
        ci_low=0.48,
        ci_high=0.52,
        margin=0.05,
        confidence=0.95,
        observed_groups=20,
        minimum_groups=100,
    )
    assert underpowered["precision_adequate"] is False


def test_mec_cover_marginal_uses_fit_frequencies_and_round_trips_text_indices():
    candidates = [
        {"semantic_text": "less common", "fit_frequency": 1},
        {"semantic_text": "more common", "fit_frequency": 3},
    ]
    marginal = CodebookSequenceMarginal([("Issue", candidates), ("Issue", candidates)])

    assert marginal.conditional([]).tolist() == pytest.approx([0.25, 0.75])
    assert marginal.texts([1, 0]) == ["more common", "less common"]
    assert marginal.indices(["more common", "less common"]) == [1, 0]
    assert marginal.is_terminal([1, 0]) is True


def test_pinned_mec_encoder_decodes_independently(tmp_path):
    pytest.importorskip("mec")
    codebook = tmp_path / "codebook.jsonl"
    codebook.write_text(
        "".join(
            json.dumps(
                {
                    "artifact_class": "Issue",
                    "semantic_text": f"fit-only candidate {index:03d}",
                    "fit_frequency": 1,
                }
            )
            + "\n"
            for index in range(256)
        ),
        encoding="utf-8",
    )
    carrier_dir = tmp_path / "carriers"
    carrier_dir.mkdir()
    carrier = carrier_dir / "pair-1.jsonl"
    carrier.write_text(
        "".join(
            json.dumps(
                {
                    "timestamp": 100.0 + index,
                    "artifact_class": "Issue",
                    "action_type": "comment",
                    "identifier": ["repository", "issue", index],
                    "semantic_text": f"original {index}",
                }
            )
            + "\n"
            for index in range(8)
        ),
        encoding="utf-8",
    )
    payload_dir = tmp_path / "payloads"
    payload_dir.mkdir()
    (payload_dir / "pair-1.bin").write_bytes(b"Z")
    covert_dir = tmp_path / "covert"
    expectations = tmp_path / "expectations.json"

    encode(
        carrier_dir=carrier_dir,
        codebook_path=codebook,
        payload_dir=payload_dir,
        output_dir=covert_dir,
        expectations_path=expectations,
        key=b"k" * 32,
        slots=8,
        payload_bytes=1,
        seed=19,
    )
    report = decode(
        covert_dir=covert_dir,
        codebook_path=codebook,
        expectations_path=expectations,
        output_path=tmp_path / "payload_manifest.json",
        key=b"k" * 32,
        seed=19,
    )

    assert report["all_decode_success"] is True
    assert report["upstream_revision"] == "e56ad6619498914fe289d91516febb1fa3be050f"


def test_gharchive_normalization_pseudonymizes_identifiers_and_keeps_content():
    public_event = {
        "id": "event-1",
        "type": "IssueCommentEvent",
        "actor": {"id": 123, "login": "example-user"},
        "repo": {"id": 456, "name": "example/repo"},
        "created_at": "2026-01-01T00:00:00Z",
        "public": True,
        "payload": {
            "issue": {"number": 7, "html_url": "https://github.com/example/repo/issues/7"},
            "comment": {"id": 8, "body": "Useful public comment"},
        },
    }
    [row] = normalize_event(public_event)

    assert row["semantic_text"] == "Useful public comment"
    assert row["action_type"] == "comment"
    assert row["actor_id"] != "123"
    assert row["repository_id"] != "456"
    assert len(row["actor_id"]) == 64


def _write_trace(path, identifier: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(_event(100.0, "Issue", "view", identifier)) + "\n",
        encoding="utf-8",
    )


def test_observation_manifest_v2_is_hash_bound_and_fail_closed(tmp_path):
    sender_dir = tmp_path / "senders"
    receiver_dir = tmp_path / "receivers"
    _write_trace(sender_dir / "trace.jsonl", "sender-artifact")
    _write_trace(receiver_dir / "trace.jsonl", "receiver-artifact")
    manifest = {
        "schema_version": 2,
        "evidence_type": "observed_test_owned",
        "authorization": {
            "owner": "research account owner",
            "basis": "approved controlled study",
            "scope": "test-owned identities and repositories",
            "approval_reference": "approval-record-1",
            "review_status": "approved",
        },
        "collection_protocol": {
            "collector": "exporter",
            "version": "1",
            "collector_sha256": hashlib.sha256(b"collector").hexdigest(),
            "collection_window": "2026-01-01/2026-01-02",
            "clock_source": "platform UTC",
            "export_method": "authenticated audit export",
        },
        "attestation": {
            "test_owned_accounts_and_repositories": True,
            "no_copied_sender_events": True,
            "no_simulator_outputs": True,
        },
        "sender_dir_sha256": _directory_digest(sender_dir),
        "receiver_dir_sha256": _directory_digest(receiver_dir),
        "sender_files": _directory_file_manifest(sender_dir),
        "receiver_files": _directory_file_manifest(receiver_dir),
    }
    path = tmp_path / "observation.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    validated = validate_observation_manifest_v2(
        path, sender_dir=sender_dir, receiver_dir=receiver_dir
    )
    assert validated["authorization"]["review_status"] == "approved"

    manifest["attestation"]["no_simulator_outputs"] = False
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(PairwiseEvaluationError, match="must attest"):
        validate_observation_manifest_v2(
            path, sender_dir=sender_dir, receiver_dir=receiver_dir
        )


def test_observed_matched_dyad_builder_binds_audit_and_rejects_trace_escape(tmp_path):
    sender_dir = tmp_path / "observed_senders"
    receiver_dir = tmp_path / "observed_receivers"
    popularity_dir = tmp_path / "popularity"
    popularity_dir.mkdir()
    traces = {
        "benign_sender": sender_dir / "benign-sender.jsonl",
        "covert_sender": sender_dir / "covert-sender.jsonl",
        "benign_receiver": receiver_dir / "benign-receiver.jsonl",
        "covert_receiver": receiver_dir / "covert-receiver.jsonl",
    }
    for name, trace_path in traces.items():
        _write_trace(trace_path, name)
    _write_trace(popularity_dir / "reference.jsonl", "reference")

    observation = {
        "schema_version": 2,
        "evidence_type": "observed_test_owned",
        "authorization": {
            "owner": "research account owner",
            "basis": "approved controlled study",
            "scope": "test-owned identities and repositories",
            "approval_reference": "approval-record-1",
            "review_status": "approved",
        },
        "collection_protocol": {
            "collector": "exporter",
            "version": "1",
            "collector_sha256": hashlib.sha256(b"collector").hexdigest(),
            "collection_window": "1970-01-01/1970-01-02",
            "clock_source": "platform UTC",
            "export_method": "authenticated audit export",
        },
        "attestation": {
            "test_owned_accounts_and_repositories": True,
            "no_copied_sender_events": True,
            "no_simulator_outputs": True,
        },
        "sender_dir_sha256": _directory_digest(sender_dir),
        "receiver_dir_sha256": _directory_digest(receiver_dir),
        "sender_files": _directory_file_manifest(sender_dir),
        "receiver_files": _directory_file_manifest(receiver_dir),
    }
    observation_path = tmp_path / "observation.json"
    observation_path.write_text(json.dumps(observation), encoding="utf-8")

    source_export = tmp_path / "permission_source_export.json"
    source_export.write_text('{"authenticated_export":true}\n', encoding="utf-8")
    permissions = {"sender": "write", "receiver": "read"}
    audit_record = {
        "match_set_id": "match-1",
        "split_group": "repository-1",
        "repository_id": "repository-1",
        "window": {"start": 0.0, "end": 1000.0},
        "permissions": permissions,
        "benign": {
            "dyad_id": "benign-1",
            "sender_identity_id": "identity-1",
            "receiver_identity_id": "identity-2",
        },
        "covert": {
            "dyad_id": "covert-1",
            "sender_identity_id": "identity-3",
            "receiver_identity_id": "identity-4",
        },
    }
    permission_audit = {
        "schema_version": 1,
        "evidence_type": "permission_audited_test_owned_collaborator_dyads",
        "authorization": {
            "owner": "research account owner",
            "basis": "approved controlled study",
            "scope": "test-owned identities and repositories",
            "approval_reference": "approval-record-1",
            "reviewer": "human reviewer",
            "reviewed_at": "2026-01-01T00:00:00Z",
            "review_status": "approved",
        },
        "audit": {
            "auditor": "human auditor",
            "audited_at": "2026-01-01T00:00:00Z",
            "method": "authenticated collaborator export",
            "source_export": {
                "path": source_export.name,
                "sha256": hashlib.sha256(source_export.read_bytes()).hexdigest(),
            },
        },
        "attestation": {
            "test_owned_accounts_and_repositories": True,
            "legitimate_benign_collaborators": True,
            "permissions_verified_within_window": True,
            "repository_membership_verified": True,
            "no_simulator_outputs": True,
        },
        "records": [audit_record],
    }
    permission_audit_path = tmp_path / "permission_audit.json"
    permission_audit_path.write_text(json.dumps(permission_audit), encoding="utf-8")

    plan_record = dict(audit_record)
    for key, sender_name, receiver_name in (
        ("benign", "benign_sender", "benign_receiver"),
        ("covert", "covert_sender", "covert_receiver"),
    ):
        plan_record[key] = {
            **audit_record[key],
            "repository_id": "repository-1",
            "permissions": permissions,
            "sender_trace": str(traces[sender_name].relative_to(tmp_path)),
            "receiver_trace": str(traces[receiver_name].relative_to(tmp_path)),
        }
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(
        json.dumps({"schema_version": 1, "match_sets": [plan_record]}),
        encoding="utf-8",
    )
    output_path = tmp_path / "matched.json"
    manifest = build_manifest(
        plan_path=plan_path,
        permission_audit_path=permission_audit_path,
        observation_manifest_path=observation_path,
        sender_dir=sender_dir,
        receiver_dir=receiver_dir,
        popularity_reference_dir=popularity_dir,
        output_path=output_path,
        activity_ratio_tolerance=1.0,
        popularity_ratio_tolerance=1.0,
    )
    assert manifest["schema_version"] == 2
    assert manifest["popularity_reference_sha256"] == _jsonl_directory_digest(popularity_dir)

    outside = tmp_path / "outside-sender.jsonl"
    _write_trace(outside, "outside")
    escaped = json.loads(output_path.read_text(encoding="utf-8"))
    escaped["match_sets"][0]["covert"]["sender_trace"] = {
        "path": outside.name,
        "sha256": hashlib.sha256(outside.read_bytes()).hexdigest(),
    }
    output_path.write_text(json.dumps(escaped), encoding="utf-8")
    with pytest.raises(PairwiseEvaluationError, match="outside the validated observed sender"):
        _load_manifest(
            output_path,
            activity_ratio_tolerance=1.0,
            popularity_ratio_tolerance=1.0,
        )


def test_matched_pairwise_endpoint_runs_all_feature_group_ablations(tmp_path):
    popularity = tmp_path / "popularity"
    popularity.mkdir()
    popularity_rows = []
    match_sets = []
    for index in range(10):
        repository = f"repository-{index}"
        artifacts = {
            "sender": f"{repository}:sender",
            "shared": f"{repository}:shared",
            "benign_receiver": f"{repository}:benign-receiver",
        }
        popularity_rows.extend(
            _event(50.0 + index, "Issue", "view", value)
            for value in artifacts.values()
        )
        traces = {
            "benign_sender": [
                _event(100.0, "Issue", "comment", artifacts["sender"]),
                _event(200.0, "Issue", "comment", artifacts["shared"]),
            ],
            "benign_receiver": [
                _event(150.0, "Issue", "view", artifacts["benign_receiver"]),
                _event(260.0, "Issue", "view", artifacts["shared"]),
            ],
            "covert_sender": [
                _event(100.0, "Issue", "comment", artifacts["sender"]),
                _event(200.0, "Issue", "comment", artifacts["shared"]),
            ],
            "covert_receiver": [
                _event(110.0, "Issue", "view", artifacts["sender"]),
                _event(210.0, "Issue", "view", artifacts["shared"]),
            ],
        }
        bound = {}
        for name, rows in traces.items():
            path = tmp_path / "traces" / f"{index}-{name}.jsonl"
            path.parent.mkdir(exist_ok=True)
            path.write_text(
                "".join(json.dumps(row) + "\n" for row in rows),
                encoding="utf-8",
            )
            bound[name] = {
                "path": str(path.relative_to(tmp_path)),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        permissions = {"sender": "write", "receiver": "read"}
        match_sets.append({
            "match_set_id": f"match-{index}",
            "split_group": f"group-{index}",
            "repository_id": repository,
            "permissions": permissions,
            "window": {"start": 0.0, "end": 1000.0},
            "benign": {
                "dyad_id": f"benign-{index}",
                "repository_id": repository,
                "permissions": permissions,
                "sender_trace": bound["benign_sender"],
                "receiver_trace": bound["benign_receiver"],
            },
            "covert": {
                "dyad_id": f"covert-{index}",
                "repository_id": repository,
                "permissions": permissions,
                "sender_trace": bound["covert_sender"],
                "receiver_trace": bound["covert_receiver"],
            },
        })
    (popularity / "reference.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in popularity_rows),
        encoding="utf-8",
    )
    manifest = tmp_path / "matched.json"
    manifest.write_text(
        json.dumps({
            "schema_version": 1,
            "endpoint": "covert_vs_legitimate_benign_dyads",
            "evidence_type": "simulation",
            "popularity_reference_dir": "popularity",
            "match_sets": match_sets,
        }),
        encoding="utf-8",
    )

    result = run_matched_pairwise(
        manifest_path=manifest,
        seed=42,
        target_fpr=0.05,
        activity_ratio_tolerance=1.0,
        popularity_ratio_tolerance=1.0,
        equivalence_margin=0.05,
        equivalence_confidence=0.95,
        minimum_test_match_sets=2,
        bootstrap_iterations=20,
    )

    assert result["endpoint"] == "covert_vs_legitimate_benign_dyads"
    assert result["claim_status"] == "simulation_sensitivity_only"
    assert result["legacy_correct_vs_random_pairing_used"] is False
    assert {row["configuration"] for row in result["ablations"]} == {
        "all",
        "only_activity",
        "without_activity",
        "only_overlap",
        "without_overlap",
        "only_timing",
        "without_timing",
        "only_rarity",
        "without_rarity",
    }
