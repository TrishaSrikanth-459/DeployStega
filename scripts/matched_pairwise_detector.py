#!/usr/bin/env python3
"""Evaluate covert dyads against matched legitimate benign collaborator dyads.

Unlike the legacy linkability diagnostic, labels are covert-vs-benign dyads,
not correct-vs-random receiver pairings. Every covert dyad must be paired with
a legitimate benign dyad from the same repository/time/permission stratum and
within preregistered activity and artifact-popularity tolerances.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import auc as sklearn_auc
from sklearn.metrics import roc_curve
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

try:
    from scripts.equivalence import auc_equivalence_decision
    from scripts.pairwise_coupling_detector import (
        FEATURE_NAMES,
        PairwiseEvaluationError,
        _rates,
        _threshold_at_fpr,
        artifact_key,
        load_event_trace,
        pair_features,
        validate_observation_manifest_v2,
    )
except ImportError:  # pragma: no cover - direct script execution
    from equivalence import auc_equivalence_decision
    from pairwise_coupling_detector import (
        FEATURE_NAMES,
        PairwiseEvaluationError,
        _rates,
        _threshold_at_fpr,
        artifact_key,
        load_event_trace,
        pair_features,
        validate_observation_manifest_v2,
    )


FEATURE_GROUPS = {
    "activity": (
        "sender_events",
        "receiver_events",
        "sender_artifacts",
        "receiver_artifacts",
    ),
    "overlap": (
        "shared_artifacts",
        "artifact_jaccard",
        "sender_shared_fraction",
        "receiver_shared_fraction",
    ),
    "timing": (
        "log_median_abs_lag_seconds",
        "log_median_positive_lag_seconds",
    ),
    "rarity": ("low_traffic_shared_weight",),
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _resolve(base: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (base / path).resolve()


def _load_bound_trace(base: Path, record: Mapping[str, Any]) -> tuple[Path, list[dict[str, Any]]]:
    path = _resolve(base, str(record.get("path") or ""))
    if not path.is_file():
        raise PairwiseEvaluationError(f"dyad trace does not exist: {path}")
    expected = str(record.get("sha256") or "")
    actual = _sha256(path)
    if expected != actual:
        raise PairwiseEvaluationError(f"dyad trace hash mismatch for {path}")
    return path, load_event_trace(path)


def _artifact_df(reference_dir: Path) -> Counter:
    counts: Counter = Counter()
    paths = sorted(reference_dir.glob("*.jsonl"))
    if not paths:
        raise PairwiseEvaluationError("popularity reference directory contains no JSONL traces")
    for path in paths:
        counts.update({artifact_key(event) for event in load_event_trace(path)})
    return counts


def _jsonl_directory_digest(directory: Path) -> str:
    """Bind a JSONL reference corpus to filenames and exact bytes."""
    digest = hashlib.sha256()
    paths = sorted(directory.glob("*.jsonl"))
    if not paths:
        raise PairwiseEvaluationError(f"no JSONL traces found in {directory}")
    for path in paths:
        digest.update(path.name.encode("utf-8"))
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    return digest.hexdigest()


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


def _validate_trace_window(
    events: Sequence[Mapping[str, Any]],
    *,
    start: float,
    end: float,
    match_set_id: str,
    dyad_kind: str,
    role: str,
) -> None:
    timestamps = [float(event["timestamp"]) for event in events]
    if any(timestamp < start or timestamp >= end for timestamp in timestamps):
        raise PairwiseEvaluationError(
            f"match set {match_set_id} {dyad_kind} {role} trace has events "
            "outside the declared common time window"
        )


def _validate_permission_audit(
    path: Path,
    *,
    expected_sha256: str,
    expected_records: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Validate a human-reviewed, byte-bound collaborator-permission ledger.

    The ledger records an auditable assertion; this function cannot independently
    prove that the human review or upstream platform export is truthful.
    """
    if not path.is_file() or _sha256(path) != expected_sha256:
        raise PairwiseEvaluationError("permission audit ledger hash mismatch")
    value = json.loads(path.read_text(encoding="utf-8"))
    if int(value.get("schema_version") or 0) != 1:
        raise PairwiseEvaluationError("permission audit schema_version must be 1")
    if value.get("evidence_type") != "permission_audited_test_owned_collaborator_dyads":
        raise PairwiseEvaluationError("permission audit has the wrong evidence_type")
    authorization = value.get("authorization")
    if not isinstance(authorization, dict):
        raise PairwiseEvaluationError("permission audit authorization must be structured")
    for key in ("owner", "basis", "scope", "approval_reference", "reviewer", "reviewed_at"):
        if not str(authorization.get(key) or "").strip():
            raise PairwiseEvaluationError(f"permission audit authorization is missing {key}")
    if authorization.get("review_status") != "approved":
        raise PairwiseEvaluationError("permission audit review_status must be 'approved'")
    audit = value.get("audit")
    if not isinstance(audit, dict):
        raise PairwiseEvaluationError("permission audit metadata must be structured")
    for key in ("auditor", "audited_at", "method"):
        if not str(audit.get(key) or "").strip():
            raise PairwiseEvaluationError(f"permission audit metadata is missing {key}")
    source_export = audit.get("source_export")
    if not isinstance(source_export, dict):
        raise PairwiseEvaluationError("permission audit source_export must be structured")
    source_path = _resolve(path.parent.resolve(), str(source_export.get("path") or ""))
    source_hash = str(source_export.get("sha256") or "")
    if not source_path.is_file() or _sha256(source_path) != source_hash:
        raise PairwiseEvaluationError("permission audit source export hash mismatch")
    attestation = value.get("attestation")
    required = (
        "test_owned_accounts_and_repositories",
        "legitimate_benign_collaborators",
        "permissions_verified_within_window",
        "repository_membership_verified",
        "no_simulator_outputs",
    )
    if not isinstance(attestation, dict) or any(attestation.get(key) is not True for key in required):
        raise PairwiseEvaluationError(
            "permission audit must attest ownership, legitimate collaboration, "
            "windowed permissions, repository membership, and no simulator outputs"
        )
    raw_records = value.get("records")
    if not isinstance(raw_records, list) or not raw_records:
        raise PairwiseEvaluationError("permission audit records must be non-empty")
    records: dict[str, Mapping[str, Any]] = {}
    for record in raw_records:
        if not isinstance(record, dict):
            raise PairwiseEvaluationError("permission audit record must be structured")
        match_set_id = str(record.get("match_set_id") or "")
        if not match_set_id or match_set_id in records:
            raise PairwiseEvaluationError("permission audit match_set_id must be unique/non-empty")
        records[match_set_id] = record
    if set(records) != set(expected_records):
        raise PairwiseEvaluationError("permission audit match sets do not exactly match the evaluation manifest")
    for match_set_id, expected in expected_records.items():
        if records[match_set_id] != expected:
            raise PairwiseEvaluationError(
                f"permission audit record does not match evaluation match set {match_set_id}"
            )
    return value


def _mean_popularity(sender, receiver, document_frequency: Counter) -> float:
    keys = {artifact_key(event) for event in list(sender) + list(receiver)}
    return sum(document_frequency.get(key, 1) for key in keys) / max(len(keys), 1)


def _ratio(left: float, right: float) -> float:
    return max(left, right) / max(min(left, right), 1.0)


def _load_manifest(
    path: Path,
    *,
    activity_ratio_tolerance: float,
    popularity_ratio_tolerance: float,
) -> tuple[list[dict[str, Any]], dict[str, Any], Counter]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("endpoint") != "covert_vs_legitimate_benign_dyads":
        raise PairwiseEvaluationError("manifest endpoint must be covert_vs_legitimate_benign_dyads")
    match_sets = value.get("match_sets")
    if not isinstance(match_sets, list) or not match_sets:
        raise PairwiseEvaluationError("manifest must contain non-empty match_sets")
    base = path.parent.resolve()
    popularity_dir = _resolve(base, str(value.get("popularity_reference_dir") or ""))
    document_frequency = _artifact_df(popularity_dir)
    evidence_type = str(value.get("evidence_type") or "")
    if evidence_type not in {"simulation", "observed_test_owned"}:
        raise PairwiseEvaluationError("evidence_type must be simulation or observed_test_owned")

    schema_version = int(value.get("schema_version") or 0)
    observed_sender_dir: Path | None = None
    observed_receiver_dir: Path | None = None
    permission_audit_path: Path | None = None
    permission_audit_sha256 = ""
    validated_observation: dict[str, Any] | None = None
    if evidence_type == "simulation":
        if schema_version != 1:
            raise PairwiseEvaluationError("simulation matched dyad manifest schema_version must be 1")
    else:
        if schema_version != 2:
            raise PairwiseEvaluationError("observed matched dyad evidence requires schema_version 2")
        if value.get("popularity_reference_sha256") != _jsonl_directory_digest(popularity_dir):
            raise PairwiseEvaluationError("popularity reference directory hash mismatch")
        observation_manifest = _resolve(base, str(value.get("observation_manifest") or ""))
        observed_sender_dir = _resolve(base, str(value.get("observed_sender_dir") or ""))
        observed_receiver_dir = _resolve(base, str(value.get("observed_receiver_dir") or ""))
        validated_observation = validate_observation_manifest_v2(
            observation_manifest,
            sender_dir=observed_sender_dir,
            receiver_dir=observed_receiver_dir,
        )
        permission_audit = value.get("permission_audit")
        if not isinstance(permission_audit, dict):
            raise PairwiseEvaluationError("observed evidence requires a structured permission_audit binding")
        permission_audit_path = _resolve(base, str(permission_audit.get("path") or ""))
        permission_audit_sha256 = str(permission_audit.get("sha256") or "")

    rows: list[dict[str, Any]] = []
    seen_ids = set()
    expected_audit_records: dict[str, dict[str, Any]] = {}
    repository_groups: dict[str, str] = {}
    identity_groups: dict[str, str] = {}
    for match_set in match_sets:
        match_set_id = str(match_set.get("match_set_id") or "")
        split_group = str(match_set.get("split_group") or "")
        repository_id = str(match_set.get("repository_id") or "")
        permissions = match_set.get("permissions")
        window = match_set.get("window")
        if not match_set_id or match_set_id in seen_ids or not split_group or not repository_id:
            raise PairwiseEvaluationError("match_set_id, split_group, and repository_id must be unique/non-empty")
        seen_ids.add(match_set_id)
        if not isinstance(permissions, dict) or not permissions.get("sender") or not permissions.get("receiver"):
            raise PairwiseEvaluationError(f"match set {match_set_id} lacks matched permissions")
        if not isinstance(window, dict) or float(window.get("start") or 0) >= float(window.get("end") or 0):
            raise PairwiseEvaluationError(f"match set {match_set_id} has an invalid common time window")
        window_start = float(window["start"])
        window_end = float(window["end"])
        previous_group = repository_groups.setdefault(repository_id, split_group)
        if previous_group != split_group:
            raise PairwiseEvaluationError("one repository spans multiple split groups")
        pair_rows = []
        audit_dyads: dict[str, Any] = {}
        for label, key in ((0, "benign"), (1, "covert")):
            dyad = match_set.get(key)
            if not isinstance(dyad, dict):
                raise PairwiseEvaluationError(f"match set {match_set_id} lacks {key} dyad")
            if str(dyad.get("repository_id") or "") != repository_id:
                raise PairwiseEvaluationError(f"match set {match_set_id} repository mismatch")
            if dyad.get("permissions") != permissions:
                raise PairwiseEvaluationError(f"match set {match_set_id} permission mismatch")
            sender_path, sender = _load_bound_trace(base, dyad.get("sender_trace") or {})
            receiver_path, receiver = _load_bound_trace(base, dyad.get("receiver_trace") or {})
            if not sender or not receiver:
                raise PairwiseEvaluationError(f"match set {match_set_id} contains an empty dyad")
            _validate_trace_window(
                sender,
                start=window_start,
                end=window_end,
                match_set_id=match_set_id,
                dyad_kind=key,
                role="sender",
            )
            _validate_trace_window(
                receiver,
                start=window_start,
                end=window_end,
                match_set_id=match_set_id,
                dyad_kind=key,
                role="receiver",
            )
            sender_identity_id = str(dyad.get("sender_identity_id") or "")
            receiver_identity_id = str(dyad.get("receiver_identity_id") or "")
            if evidence_type == "observed_test_owned":
                if not sender_identity_id or not receiver_identity_id or sender_identity_id == receiver_identity_id:
                    raise PairwiseEvaluationError(
                        f"match set {match_set_id} {key} requires distinct, non-empty identity IDs"
                    )
                assert observed_sender_dir is not None and observed_receiver_dir is not None
                if not _is_within(sender_path, observed_sender_dir):
                    raise PairwiseEvaluationError("dyad sender trace is outside the validated observed sender directory")
                if not _is_within(receiver_path, observed_receiver_dir):
                    raise PairwiseEvaluationError("dyad receiver trace is outside the validated observed receiver directory")
                for identity_id in (sender_identity_id, receiver_identity_id):
                    previous_identity_group = identity_groups.setdefault(identity_id, split_group)
                    if previous_identity_group != split_group:
                        raise PairwiseEvaluationError("one observed identity spans multiple split groups")
            audit_dyads[key] = {
                "dyad_id": str(dyad.get("dyad_id") or ""),
                "sender_identity_id": sender_identity_id,
                "receiver_identity_id": receiver_identity_id,
            }
            features = pair_features(sender, receiver, document_frequency)
            pair_rows.append({
                "match_set_id": match_set_id,
                "split_group": split_group,
                "dyad_id": str(dyad.get("dyad_id") or f"{match_set_id}:{key}"),
                "label": label,
                "repository_id": repository_id,
                "sender_trace": str(sender_path),
                "receiver_trace": str(receiver_path),
                "popularity_mean": _mean_popularity(sender, receiver, document_frequency),
                **features,
            })
        benign, covert = pair_rows
        benign_activity = benign["sender_events"] + benign["receiver_events"]
        covert_activity = covert["sender_events"] + covert["receiver_events"]
        activity_ratio = _ratio(benign_activity, covert_activity)
        popularity_ratio = _ratio(benign["popularity_mean"], covert["popularity_mean"])
        if activity_ratio > activity_ratio_tolerance:
            raise PairwiseEvaluationError(
                f"match set {match_set_id} exceeds activity ratio tolerance: {activity_ratio:.3f}"
            )
        if popularity_ratio > popularity_ratio_tolerance:
            raise PairwiseEvaluationError(
                f"match set {match_set_id} exceeds popularity ratio tolerance: {popularity_ratio:.3f}"
            )
        for row in pair_rows:
            row["match_activity_ratio"] = activity_ratio
            row["match_popularity_ratio"] = popularity_ratio
        rows.extend(pair_rows)

        if evidence_type == "observed_test_owned":
            expected_audit_records[match_set_id] = {
                "match_set_id": match_set_id,
                "split_group": split_group,
                "repository_id": repository_id,
                "window": {"start": window_start, "end": window_end},
                "permissions": permissions,
                "benign": audit_dyads["benign"],
                "covert": audit_dyads["covert"],
            }

    evidence = {
        "evidence_type": evidence_type,
        "claim_status": "simulation_sensitivity_only",
        "observed_receiver_telemetry": False,
    }
    if evidence_type == "observed_test_owned":
        assert permission_audit_path is not None and validated_observation is not None
        validated_audit = _validate_permission_audit(
            permission_audit_path,
            expected_sha256=permission_audit_sha256,
            expected_records=expected_audit_records,
        )
        manifest_path = _resolve(base, str(value.get("observation_manifest") or ""))
        evidence = {
            "evidence_type": evidence_type,
            "claim_status": "observed_test_owned_evidence",
            "observed_receiver_telemetry": True,
            "observation_manifest_sha256": _sha256(manifest_path),
            "authorization_review_status": validated_observation["authorization"]["review_status"],
            "permission_audit_sha256": permission_audit_sha256,
            "permission_audit_review_status": validated_audit["authorization"]["review_status"],
        }
    return rows, evidence, document_frequency


def _split_match_sets(rows: Sequence[Mapping[str, Any]], *, seed: int) -> dict[str, list[str]]:
    groups_by_match: dict[str, str] = {}
    for row in rows:
        match_id = str(row["match_set_id"])
        group = str(row["split_group"])
        if match_id in groups_by_match and groups_by_match[match_id] != group:
            raise PairwiseEvaluationError("one match set spans multiple split groups")
        groups_by_match[match_id] = group
    group_to_matches: dict[str, list[str]] = {}
    for match_id, group in groups_by_match.items():
        group_to_matches.setdefault(group, []).append(match_id)
    groups = sorted(group_to_matches)
    if len(groups) < 10:
        raise PairwiseEvaluationError("need at least ten identity/repository-disjoint split groups")
    random.Random(seed).shuffle(groups)
    fit_end = max(2, int(0.60 * len(groups)))
    validation_end = max(fit_end + 2, int(0.80 * len(groups)))
    validation_end = min(validation_end, len(groups) - 2)
    group_partitions = {
        "fit": groups[:fit_end],
        "validation": groups[fit_end:validation_end],
        "test": groups[validation_end:],
    }
    return {
        name: sorted(match_id for group in partition for match_id in group_to_matches[group])
        for name, partition in group_partitions.items()
    }


def _matrix(rows: Sequence[Mapping[str, Any]], names: Sequence[str]) -> tuple[np.ndarray, np.ndarray]:
    return (
        np.asarray([[float(row[name]) for name in names] for row in rows], dtype=float),
        np.asarray([int(row["label"]) for row in rows], dtype=int),
    )


def _auc(labels: np.ndarray, scores: np.ndarray) -> float:
    fpr, tpr, _ = roc_curve(labels, scores)
    return float(sklearn_auc(fpr, tpr))


def _group_bootstrap(
    rows: Sequence[Mapping[str, Any]],
    scores: np.ndarray,
    *,
    seed: int,
    iterations: int,
) -> dict[str, Any]:
    labels = np.asarray([int(row["label"]) for row in rows], dtype=int)
    groups = np.asarray([str(row["match_set_id"]) for row in rows], dtype=object)
    unique = np.unique(groups)
    rng = np.random.default_rng(seed)
    values = []
    for _ in range(iterations):
        sampled = rng.choice(unique, size=len(unique), replace=True)
        indices = np.concatenate([np.flatnonzero(groups == group) for group in sampled])
        if len(np.unique(labels[indices])) == 2:
            values.append(_auc(labels[indices], scores[indices]))
    if not values:
        raise PairwiseEvaluationError("no valid matched-set bootstrap samples")
    return {
        "auc_ci_low": float(np.percentile(values, 2.5)),
        "auc_ci_high": float(np.percentile(values, 97.5)),
        "bootstrap_valid": len(values),
    }


def _feature_configurations() -> dict[str, tuple[str, ...]]:
    result = {"all": tuple(FEATURE_NAMES)}
    for group, names in FEATURE_GROUPS.items():
        result[f"only_{group}"] = tuple(names)
        result[f"without_{group}"] = tuple(name for name in FEATURE_NAMES if name not in names)
    return result


def run_matched_pairwise(
    *,
    manifest_path: Path,
    seed: int,
    target_fpr: float,
    activity_ratio_tolerance: float,
    popularity_ratio_tolerance: float,
    equivalence_margin: float,
    equivalence_confidence: float,
    minimum_test_match_sets: int,
    bootstrap_iterations: int = 2000,
) -> dict[str, Any]:
    rows, evidence, _document_frequency = _load_manifest(
        manifest_path,
        activity_ratio_tolerance=activity_ratio_tolerance,
        popularity_ratio_tolerance=popularity_ratio_tolerance,
    )
    partitions = _split_match_sets(rows, seed=seed)
    rows_by_partition = {
        name: [row for row in rows if row["match_set_id"] in set(match_ids)]
        for name, match_ids in partitions.items()
    }
    configurations = _feature_configurations()
    results = []
    for config_index, (config_name, feature_names) in enumerate(configurations.items()):
        fit_x, fit_y = _matrix(rows_by_partition["fit"], feature_names)
        validation_x, validation_y = _matrix(rows_by_partition["validation"], feature_names)
        test_x, test_y = _matrix(rows_by_partition["test"], feature_names)
        model = make_pipeline(
            StandardScaler(),
            LogisticRegression(max_iter=5000, class_weight="balanced", random_state=seed),
        )
        model.fit(fit_x, fit_y)
        validation_scores = model.predict_proba(validation_x)[:, 1]
        threshold = _threshold_at_fpr(validation_y, validation_scores, target_fpr)
        test_scores = model.predict_proba(test_x)[:, 1]
        estimate = _auc(test_y, test_scores)
        confidence = _group_bootstrap(
            rows_by_partition["test"],
            test_scores,
            seed=seed + config_index,
            iterations=bootstrap_iterations,
        )
        result = {
            "configuration": config_name,
            "feature_groups": sorted(
                group for group, names in FEATURE_GROUPS.items() if set(names) <= set(feature_names)
            ),
            "feature_names": list(feature_names),
            "test_auc": estimate,
            **confidence,
            "validation_threshold": threshold,
            "validation_rates": _rates(validation_y, validation_scores, threshold),
            "test_rates": _rates(test_y, test_scores, threshold),
        }
        if config_name == "all":
            result["preregistered_equivalence"] = auc_equivalence_decision(
                estimate=estimate,
                ci_low=confidence["auc_ci_low"],
                ci_high=confidence["auc_ci_high"],
                margin=equivalence_margin,
                confidence=equivalence_confidence,
                observed_groups=len(partitions["test"]),
                minimum_groups=minimum_test_match_sets,
            )
        results.append(result)
    return {
        "schema_version": 1,
        "status": "complete",
        "endpoint": "covert_vs_legitimate_benign_dyads",
        "legacy_correct_vs_random_pairing_used": False,
        **evidence,
        "matching_policy": {
            "same_repository": True,
            "same_time_window": True,
            "same_permissions": True,
            "maximum_activity_ratio": activity_ratio_tolerance,
            "maximum_artifact_popularity_ratio": popularity_ratio_tolerance,
        },
        "seed": seed,
        "target_fpr": target_fpr,
        "identity_splits": partitions,
        "split_group_overlap": False,
        "match_sets": len({row["match_set_id"] for row in rows}),
        "feature_group_definitions": {key: list(value) for key, value in FEATURE_GROUPS.items()},
        "ablations": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--target-fpr", type=float, default=0.05)
    parser.add_argument("--activity-ratio-tolerance", type=float, default=1.25)
    parser.add_argument("--popularity-ratio-tolerance", type=float, default=1.25)
    parser.add_argument("--equivalence-margin", type=float, default=0.05)
    parser.add_argument("--equivalence-confidence", type=float, default=0.95)
    parser.add_argument("--minimum-test-match-sets", type=int, default=30)
    parser.add_argument("--bootstrap-iterations", type=int, default=2000)
    args = parser.parse_args()
    result = run_matched_pairwise(
        manifest_path=args.manifest,
        seed=args.seed,
        target_fpr=args.target_fpr,
        activity_ratio_tolerance=args.activity_ratio_tolerance,
        popularity_ratio_tolerance=args.popularity_ratio_tolerance,
        equivalence_margin=args.equivalence_margin,
        equivalence_confidence=args.equivalence_confidence,
        minimum_test_match_sets=args.minimum_test_match_sets,
        bootstrap_iterations=args.bootstrap_iterations,
    )
    if args.out.exists():
        raise PairwiseEvaluationError(f"refusing to overwrite existing output: {args.out}")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
