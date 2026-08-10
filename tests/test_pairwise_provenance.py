from __future__ import annotations

import json

import pytest

from scripts.pairwise_coupling_detector import (
    PairwiseEvaluationError,
    _directory_digest,
    _validate_observation_manifest,
)


def _write_trace(path, trace_id):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "timestamp": 100.0,
                "artifact_class": "PullRequest",
                "identifier": ["owner", "repo", trace_id],
                "action_type": "view",
            }
        )
        + "\n",
        encoding="utf-8",
    )


def test_observed_manifest_is_bound_to_exact_trace_directories(tmp_path):
    sender_dir = tmp_path / "senders"
    receiver_dir = tmp_path / "receivers"
    _write_trace(sender_dir / "trace_1.jsonl", 1)
    _write_trace(receiver_dir / "trace_1.jsonl", 1)
    manifest_path = tmp_path / "observation_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "evidence_type": "observed_test_owned",
                "test_owned_assertion": True,
                "authorization": {
                    "owner": "test owner",
                    "basis": "controlled research",
                    "scope": "test-owned repositories",
                },
                "collection_protocol": {
                    "collector": "test collector",
                    "version": "1",
                    "collection_window": "2026-01-01/2026-01-02",
                },
                "sender_dir_sha256": _directory_digest(sender_dir),
                "receiver_dir_sha256": _directory_digest(receiver_dir),
            }
        ),
        encoding="utf-8",
    )

    value = _validate_observation_manifest(
        manifest_path,
        sender_dir=sender_dir,
        receiver_dir=receiver_dir,
    )
    assert value["evidence_type"] == "observed_test_owned"

    _write_trace(receiver_dir / "trace_2.jsonl", 2)
    with pytest.raises(PairwiseEvaluationError, match="receiver directory hash"):
        _validate_observation_manifest(
            manifest_path,
            sender_dir=sender_dir,
            receiver_dir=receiver_dir,
        )
