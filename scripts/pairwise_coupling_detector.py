#!/usr/bin/env python3
"""Evaluate a held-out sender/receiver pairwise detector.

Sender identities are split before pair construction.  The detector is fit on
one identity set, its threshold is selected on a disjoint validation set, and
metrics are reported on a disjoint test set with repeated negative pairings and
sender-group bootstrap intervals.

The caller must declare whether receiver logs are observed or simulated.
Observed evidence additionally requires a test-owned authorization/provenance
manifest.  Simulated results are labeled sensitivity analysis in the output.
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import math
import random
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import auc as sklearn_auc
from sklearn.metrics import roc_curve
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler


Event = Dict[str, Any]
FEATURE_NAMES = (
    "sender_events",
    "receiver_events",
    "sender_artifacts",
    "receiver_artifacts",
    "shared_artifacts",
    "artifact_jaccard",
    "sender_shared_fraction",
    "receiver_shared_fraction",
    "log_median_abs_lag_seconds",
    "log_median_positive_lag_seconds",
    "low_traffic_shared_weight",
)


class PairwiseEvaluationError(ValueError):
    pass


def artifact_key(event: Mapping[str, Any]) -> str:
    identifier = event.get("identifier") or event.get("artifact_ids") or event.get("artifact_id")
    if isinstance(identifier, list):
        return json.dumps(identifier, sort_keys=True, separators=(",", ":"))
    if identifier is not None:
        return str(identifier)
    url = event.get("url")
    if url:
        return str(url)
    return f"{event.get('artifact_class', '')}:{event.get('action_type', event.get('action', ''))}"


def event_time(event: Mapping[str, Any]) -> Optional[float]:
    try:
        return float(event.get("timestamp"))
    except (TypeError, ValueError):
        return None


def load_event_trace(path: Path) -> list[Event]:
    events: list[Event] = []
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise PairwiseEvaluationError(f"invalid JSON in {path}:{line_number}: {exc}") from exc
            candidates = value.get("events", []) if isinstance(value, dict) and isinstance(value.get("events"), list) else [value]
            for event in candidates:
                if isinstance(event, dict) and event_time(event) is not None:
                    events.append(event)
    events.sort(key=lambda event: event_time(event) or 0.0)
    return events


def normalized_trace_id(stem: str) -> str:
    return re.sub(r"^(trace|sender|receiver|covert|benign|parity|user)_", "", stem)


def collect_traces(trace_dir: Path) -> Dict[str, list[Event]]:
    traces: Dict[str, list[Event]] = {}
    for path in sorted(trace_dir.glob("*.jsonl")):
        events = load_event_trace(path)
        if events:
            key = normalized_trace_id(path.stem)
            if key in traces:
                raise PairwiseEvaluationError(f"duplicate normalized trace ID {key!r} in {trace_dir}")
            traces[key] = events
    return traces


def _directory_digest(trace_dir: Path) -> str:
    digest = hashlib.sha256()
    paths = sorted(trace_dir.glob("*.jsonl"))
    if not paths:
        raise PairwiseEvaluationError(f"no JSONL traces found in {trace_dir}")
    for path in paths:
        digest.update(path.name.encode("utf-8"))
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    return digest.hexdigest()


def _directory_file_manifest(trace_dir: Path) -> list[Dict[str, Any]]:
    records: list[Dict[str, Any]] = []
    for path in sorted(trace_dir.glob("*.jsonl")):
        events = load_event_trace(path)
        if not events:
            raise PairwiseEvaluationError(f"observed trace is empty: {path}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        timestamps = [event_time(event) for event in events]
        records.append({
            "name": path.name,
            "sha256": digest,
            "events": len(events),
            "minimum_timestamp": min(value for value in timestamps if value is not None),
            "maximum_timestamp": max(value for value in timestamps if value is not None),
        })
    if not records:
        raise PairwiseEvaluationError(f"no JSONL traces found in {trace_dir}")
    return records


def _median(values: Iterable[float], default: float) -> float:
    values = list(values)
    return float(statistics.median(values)) if values else default


def pair_features(
    sender: Sequence[Event],
    receiver: Sequence[Event],
    artifact_df: Counter,
) -> Dict[str, float]:
    sender_by_artifact: Dict[str, list[float]] = defaultdict(list)
    receiver_by_artifact: Dict[str, list[float]] = defaultdict(list)
    for event in sender:
        timestamp = event_time(event)
        if timestamp is not None:
            sender_by_artifact[artifact_key(event)].append(timestamp)
    for event in receiver:
        timestamp = event_time(event)
        if timestamp is not None:
            receiver_by_artifact[artifact_key(event)].append(timestamp)

    sender_keys = set(sender_by_artifact)
    receiver_keys = set(receiver_by_artifact)
    shared = sorted(sender_keys & receiver_keys)
    union = sender_keys | receiver_keys
    absolute_lags: list[float] = []
    positive_lags: list[float] = []
    for key in shared:
        receiver_times = sorted(receiver_by_artifact[key])
        for sender_time in sender_by_artifact[key]:
            position = bisect.bisect_left(receiver_times, sender_time)
            candidates: list[float] = []
            if position < len(receiver_times):
                lag = receiver_times[position] - sender_time
                candidates.append(abs(lag))
                if lag >= 0:
                    positive_lags.append(lag)
            if position > 0:
                candidates.append(abs(receiver_times[position - 1] - sender_time))
            if candidates:
                absolute_lags.append(min(candidates))

    max_lag = 30 * 24 * 3600.0
    median_absolute = min(_median(absolute_lags, max_lag), max_lag)
    median_positive = min(_median(positive_lags, max_lag), max_lag)
    return {
        "sender_events": float(len(sender)),
        "receiver_events": float(len(receiver)),
        "sender_artifacts": float(len(sender_keys)),
        "receiver_artifacts": float(len(receiver_keys)),
        "shared_artifacts": float(len(shared)),
        "artifact_jaccard": len(shared) / len(union) if union else 0.0,
        "sender_shared_fraction": len(shared) / len(sender_keys) if sender_keys else 0.0,
        "receiver_shared_fraction": len(shared) / len(receiver_keys) if receiver_keys else 0.0,
        "log_median_abs_lag_seconds": math.log1p(median_absolute),
        "log_median_positive_lag_seconds": math.log1p(median_positive),
        "low_traffic_shared_weight": sum(
            1.0 / max(artifact_df.get(key, 1), 1) for key in shared
        ),
    }


def _artifact_document_frequency(
    sender_ids: Sequence[str],
    senders: Mapping[str, Sequence[Event]],
    receivers: Mapping[str, Sequence[Event]],
) -> Counter:
    counts: Counter = Counter()
    for trace_id in sender_ids:
        counts.update({artifact_key(event) for event in senders[trace_id]})
        counts.update({artifact_key(event) for event in receivers[trace_id]})
    return counts


def _build_partition_rows(
    ids: Sequence[str],
    *,
    senders: Mapping[str, Sequence[Event]],
    receivers: Mapping[str, Sequence[Event]],
    artifact_df: Counter,
    negative_pairings: int,
    rng: random.Random,
) -> list[Dict[str, Any]]:
    if len(ids) < 2:
        raise PairwiseEvaluationError("each partition needs at least two sender/receiver identities")
    rows: list[Dict[str, Any]] = []
    for sender_id in ids:
        positive = pair_features(senders[sender_id], receivers[sender_id], artifact_df)
        rows.append(
            {
                "sender_id": sender_id,
                "receiver_id": sender_id,
                "label": 1,
                **positive,
            }
        )
        alternatives = [receiver_id for receiver_id in ids if receiver_id != sender_id]
        rng.shuffle(alternatives)
        for receiver_id in alternatives[: min(negative_pairings, len(alternatives))]:
            negative = pair_features(senders[sender_id], receivers[receiver_id], artifact_df)
            rows.append(
                {
                    "sender_id": sender_id,
                    "receiver_id": receiver_id,
                    "label": 0,
                    **negative,
                }
            )
    return rows


def _matrix(rows: Sequence[Mapping[str, Any]]) -> Tuple[np.ndarray, np.ndarray]:
    features = np.asarray(
        [[float(row[name]) for name in FEATURE_NAMES] for row in rows],
        dtype=float,
    )
    labels = np.asarray([int(row["label"]) for row in rows], dtype=int)
    return features, labels


def _auc(labels: np.ndarray, scores: np.ndarray) -> float:
    fpr, tpr, _ = roc_curve(labels, scores)
    return float(sklearn_auc(fpr, tpr))


def _threshold_at_fpr(labels: np.ndarray, scores: np.ndarray, target_fpr: float) -> float:
    fpr, tpr, thresholds = roc_curve(labels, scores)
    valid = np.flatnonzero(fpr <= target_fpr)
    if not len(valid):
        return float(thresholds[int(np.argmin(np.abs(fpr - target_fpr)))])
    index = int(valid[np.argmax(tpr[valid])])
    threshold = float(thresholds[index])
    if not np.isfinite(threshold):
        threshold = float(np.max(scores) + 1e-9)
    return threshold


def _rates(labels: np.ndarray, scores: np.ndarray, threshold: float) -> Dict[str, float]:
    predictions = scores >= threshold
    positive = labels == 1
    negative = labels == 0
    tp = int(np.sum(predictions & positive))
    fp = int(np.sum(predictions & negative))
    tn = int(np.sum(~predictions & negative))
    fn = int(np.sum(~predictions & positive))
    return {
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "tpr": tp / (tp + fn) if tp + fn else 0.0,
        "fpr": fp / (fp + tn) if fp + tn else 0.0,
    }


def _group_bootstrap_auc(
    rows: Sequence[Mapping[str, Any]],
    scores: np.ndarray,
    *,
    seed: int,
    n_boot: int = 2000,
) -> Dict[str, Any]:
    groups = np.asarray([str(row["sender_id"]) for row in rows], dtype=object)
    labels = np.asarray([int(row["label"]) for row in rows], dtype=int)
    unique_groups = np.unique(groups)
    rng = np.random.default_rng(seed)
    values: list[float] = []
    for _ in range(n_boot):
        sampled = rng.choice(unique_groups, size=len(unique_groups), replace=True)
        indices = np.concatenate([np.flatnonzero(groups == group) for group in sampled])
        if len(np.unique(labels[indices])) < 2:
            continue
        values.append(_auc(labels[indices], scores[indices]))
    if not values:
        raise PairwiseEvaluationError("no valid group bootstrap samples")
    return {
        "auc_ci_low": float(np.percentile(values, 2.5)),
        "auc_ci_high": float(np.percentile(values, 97.5)),
        "n_boot_valid": len(values),
    }


def _validate_observation_manifest(
    path: Path,
    *,
    sender_dir: Path,
    receiver_dir: Path,
) -> Dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if int(value.get("schema_version") or 0) != 1:
        raise PairwiseEvaluationError("observation manifest schema_version must be 1")
    if value.get("evidence_type") != "observed_test_owned":
        raise PairwiseEvaluationError("observed manifest evidence_type must be 'observed_test_owned'")
    if value.get("test_owned_assertion") is not True:
        raise PairwiseEvaluationError("observed manifest must assert test_owned_assertion=true")
    authorization = value.get("authorization")
    if not isinstance(authorization, dict):
        raise PairwiseEvaluationError("authorization must be a structured object")
    missing_authorization = [
        key for key in ("owner", "basis", "scope")
        if not str(authorization.get(key) or "").strip()
    ]
    if missing_authorization:
        raise PairwiseEvaluationError(
            f"authorization is missing fields: {missing_authorization}"
        )
    collection = value.get("collection_protocol")
    if not isinstance(collection, dict):
        raise PairwiseEvaluationError("collection_protocol must be a structured object")
    missing_collection = [
        key for key in ("collector", "version", "collection_window")
        if not str(collection.get(key) or "").strip()
    ]
    if missing_collection:
        raise PairwiseEvaluationError(
            f"collection_protocol is missing fields: {missing_collection}"
        )
    expected_sender = _directory_digest(sender_dir)
    expected_receiver = _directory_digest(receiver_dir)
    if value.get("sender_dir_sha256") != expected_sender:
        raise PairwiseEvaluationError("observed sender directory hash does not match manifest")
    if value.get("receiver_dir_sha256") != expected_receiver:
        raise PairwiseEvaluationError("observed receiver directory hash does not match manifest")
    return value


def validate_observation_manifest_v2(
    path: Path,
    *,
    sender_dir: Path,
    receiver_dir: Path,
) -> Dict[str, Any]:
    """Validate the stronger primary-evidence telemetry contract.

    This verifies provenance completeness and byte binding. It cannot prove the
    truth of an authorization attestation; that remains a human audit item.
    """

    value = json.loads(path.read_text(encoding="utf-8"))
    if int(value.get("schema_version") or 0) != 2:
        raise PairwiseEvaluationError("primary observed evidence requires manifest schema_version 2")
    if value.get("evidence_type") != "observed_test_owned":
        raise PairwiseEvaluationError("observed manifest evidence_type must be 'observed_test_owned'")
    authorization = value.get("authorization")
    if not isinstance(authorization, dict):
        raise PairwiseEvaluationError("authorization must be a structured object")
    for key in ("owner", "basis", "scope", "approval_reference"):
        if not str(authorization.get(key) or "").strip():
            raise PairwiseEvaluationError(f"authorization is missing {key}")
    if authorization.get("review_status") != "approved":
        raise PairwiseEvaluationError("authorization review_status must be 'approved'")
    collection = value.get("collection_protocol")
    if not isinstance(collection, dict):
        raise PairwiseEvaluationError("collection_protocol must be a structured object")
    for key in (
        "collector",
        "version",
        "collector_sha256",
        "collection_window",
        "clock_source",
        "export_method",
    ):
        if not str(collection.get(key) or "").strip():
            raise PairwiseEvaluationError(f"collection_protocol is missing {key}")
    if not re.fullmatch(r"[0-9a-f]{64}", str(collection["collector_sha256"])):
        raise PairwiseEvaluationError("collector_sha256 must be a lowercase SHA-256 digest")
    attestation = value.get("attestation")
    required_attestations = (
        "test_owned_accounts_and_repositories",
        "no_copied_sender_events",
        "no_simulator_outputs",
    )
    if not isinstance(attestation, dict) or any(attestation.get(key) is not True for key in required_attestations):
        raise PairwiseEvaluationError(
            "observed manifest must attest test ownership, no copied sender events, and no simulator outputs"
        )
    expected_sender = _directory_digest(sender_dir)
    expected_receiver = _directory_digest(receiver_dir)
    if value.get("sender_dir_sha256") != expected_sender:
        raise PairwiseEvaluationError("observed sender directory hash does not match manifest")
    if value.get("receiver_dir_sha256") != expected_receiver:
        raise PairwiseEvaluationError("observed receiver directory hash does not match manifest")
    if value.get("sender_files") != _directory_file_manifest(sender_dir):
        raise PairwiseEvaluationError("observed sender file manifest does not match bytes on disk")
    if value.get("receiver_files") != _directory_file_manifest(receiver_dir):
        raise PairwiseEvaluationError("observed receiver file manifest does not match bytes on disk")
    return value


def run_pairwise(
    sender_dir: Path,
    receiver_dir: Path,
    *,
    seed: int,
    target_fpr: float,
    negative_pairings: int,
    evidence_type: str,
    observation_manifest: Optional[Path],
) -> Dict[str, Any]:
    if evidence_type == "observed":
        if observation_manifest is None:
            raise PairwiseEvaluationError("observed evidence requires --observation-manifest")
        provenance = _validate_observation_manifest(
            observation_manifest,
            sender_dir=sender_dir,
            receiver_dir=receiver_dir,
        )
        claim_status = "observed_test_owned_evidence"
    elif evidence_type == "simulation":
        provenance = {
            "evidence_type": "synthetic_receiver_policy",
            "source": "scripts/materialize_receiver_event_logs.py or equivalent simulator",
        }
        claim_status = "simulation_sensitivity_only"
    else:
        raise PairwiseEvaluationError("evidence_type must be 'observed' or 'simulation'")

    senders = collect_traces(sender_dir)
    receivers = collect_traces(receiver_dir)
    common = sorted(set(senders) & set(receivers))
    if len(common) < 10:
        raise PairwiseEvaluationError(
            "need at least ten matched pairs for non-empty fit/validation/test identity splits"
        )
    rng = random.Random(seed)
    rng.shuffle(common)
    fit_end = max(2, int(0.60 * len(common)))
    validation_end = max(fit_end + 2, int(0.80 * len(common)))
    validation_end = min(validation_end, len(common) - 2)
    partitions = {
        "fit": common[:fit_end],
        "validation": common[fit_end:validation_end],
        "test": common[validation_end:],
    }
    if any(len(ids) < 2 for ids in partitions.values()):
        raise PairwiseEvaluationError("each identity partition must contain at least two pairs")

    artifact_df = _artifact_document_frequency(partitions["fit"], senders, receivers)
    rows = {
        name: _build_partition_rows(
            ids,
            senders=senders,
            receivers=receivers,
            artifact_df=artifact_df,
            negative_pairings=negative_pairings,
            rng=random.Random(seed + offset),
        )
        for offset, (name, ids) in enumerate(partitions.items())
    }
    fit_x, fit_y = _matrix(rows["fit"])
    validation_x, validation_y = _matrix(rows["validation"])
    test_x, test_y = _matrix(rows["test"])
    classifier = make_pipeline(
        StandardScaler(),
        LogisticRegression(max_iter=5000, class_weight="balanced", random_state=seed),
    )
    classifier.fit(fit_x, fit_y)
    validation_scores = classifier.predict_proba(validation_x)[:, 1]
    threshold = _threshold_at_fpr(validation_y, validation_scores, target_fpr)
    test_scores = classifier.predict_proba(test_x)[:, 1]
    test_auc = _auc(test_y, test_scores)
    confidence = _group_bootstrap_auc(rows["test"], test_scores, seed=seed)

    scored_rows = []
    for row, score in zip(rows["test"], test_scores):
        scored_rows.append({**row, "score": float(score)})
    return {
        "status": "complete",
        "evidence_type": evidence_type,
        "claim_status": claim_status,
        "provenance": provenance,
        "classifier": "standardized logistic regression",
        "feature_names": list(FEATURE_NAMES),
        "target_fpr": target_fpr,
        "validation_threshold": threshold,
        "validation_rates": _rates(validation_y, validation_scores, threshold),
        "test_rates": _rates(test_y, test_scores, threshold),
        "test_auc": test_auc,
        **confidence,
        "negative_pairings_per_sender": negative_pairings,
        "identity_splits": {name: sorted(ids) for name, ids in partitions.items()},
        "identity_overlap_across_splits": False,
        "fit_rows": len(rows["fit"]),
        "validation_rows": len(rows["validation"]),
        "test_rows": len(rows["test"]),
        "test_rows_scored": scored_rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sender-dir", type=Path, required=True)
    parser.add_argument("--receiver-dir", type=Path, required=True)
    parser.add_argument("--evidence-type", choices=("observed", "simulation"), required=True)
    parser.add_argument("--observation-manifest", type=Path)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--target-fpr", type=float, default=0.05)
    parser.add_argument("--negative-pairings", type=int, default=5)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    report = run_pairwise(
        args.sender_dir,
        args.receiver_dir,
        seed=args.seed,
        target_fpr=args.target_fpr,
        negative_pairings=args.negative_pairings,
        evidence_type=args.evidence_type,
        observation_manifest=args.observation_manifest,
    )
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
