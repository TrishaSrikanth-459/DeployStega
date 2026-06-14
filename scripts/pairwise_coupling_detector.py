#!/usr/bin/env python3
"""Pairwise sender/receiver coupling detector for dead-drop traces.

This script evaluates the adversary suggested by the paper review: instead of
classifying one user trace at a time, classify sender/receiver pairs by looking
for repeated co-access to the same artifacts and tight sender-to-receiver timing
lags.  It intentionally uses only JSONL event logs; metadata-only receiver files
are reported as insufficient rather than silently treated as evidence.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import re
import bisect
from collections import Counter, defaultdict
from pathlib import Path
from typing import Iterable, Optional


Event = dict


def artifact_key(event: Event) -> str:
    ident = event.get("identifier") or event.get("artifact_ids") or event.get("artifact_id")
    if isinstance(ident, list):
        return json.dumps(ident, sort_keys=True, separators=(",", ":"))
    if ident is not None:
        return str(ident)
    url = event.get("url")
    if url:
        return str(url)
    return f"{event.get('artifact_class', '')}:{event.get('action_type', event.get('action', ''))}"


def event_time(event: Event) -> Optional[float]:
    value = event.get("timestamp")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def load_event_trace(path: Path) -> list[Event]:
    events: list[Event] = []
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for line in handle:
            if not line.strip():
                continue
            obj = json.loads(line)
            if isinstance(obj, dict):
                if "events" in obj and isinstance(obj["events"], list):
                    for ev in obj["events"]:
                        if isinstance(ev, dict) and event_time(ev) is not None:
                            events.append(ev)
                elif event_time(obj) is not None:
                    events.append(obj)
    events.sort(key=lambda e: event_time(e) or 0.0)
    return events


def normalized_trace_id(stem: str) -> str:
    """Match common sender/receiver filename conventions for the same pair."""
    stem = re.sub(r"^(trace|sender|receiver|covert|benign|parity|user)_", "", stem)
    return stem


def collect_traces(trace_dir: Path) -> dict[str, list[Event]]:
    traces = {}
    for path in sorted(trace_dir.glob("*.jsonl")):
        events = load_event_trace(path)
        if events:
            key = normalized_trace_id(path.stem)
            traces[key] = events
    return traces


def auc(labels: list[int], scores: list[float]) -> float:
    pairs = sorted(zip(scores, labels), key=lambda x: x[0])
    n_pos = sum(labels)
    n_neg = len(labels) - n_pos
    if n_pos == 0 or n_neg == 0:
        return float("nan")
    rank_sum = 0.0
    i = 0
    while i < len(pairs):
        j = i + 1
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            j += 1
        avg_rank = (i + 1 + j) / 2.0
        rank_sum += sum(label for _, label in pairs[i:j]) * avg_rank
        i = j
    return (rank_sum - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def median(values: Iterable[float], default: float = 0.0) -> float:
    vals = list(values)
    return float(statistics.median(vals)) if vals else default


def pair_features(sender: list[Event], receiver: list[Event], artifact_df: Counter) -> dict:
    s_by_art: dict[str, list[float]] = defaultdict(list)
    r_by_art: dict[str, list[float]] = defaultdict(list)
    for event in sender:
        ts = event_time(event)
        if ts is not None:
            s_by_art[artifact_key(event)].append(ts)
    for event in receiver:
        ts = event_time(event)
        if ts is not None:
            r_by_art[artifact_key(event)].append(ts)

    s_keys = set(s_by_art)
    r_keys = set(r_by_art)
    shared = sorted(s_keys & r_keys)
    union = s_keys | r_keys
    lags = []
    positive_lags = []
    for key in shared:
        receiver_times = sorted(r_by_art[key])
        for st in s_by_art[key]:
            pos = bisect.bisect_left(receiver_times, st)
            candidates = []
            if pos < len(receiver_times):
                candidates.append(abs(receiver_times[pos] - st))
                positive_lags.append(receiver_times[pos] - st)
            if pos > 0:
                candidates.append(abs(receiver_times[pos - 1] - st))
            nearest = min(candidates) if candidates else 1e12
            lags.append(nearest)

    low_traffic_weight = sum(1.0 / max(artifact_df.get(key, 1), 1) for key in shared)
    return {
        "sender_events": len(sender),
        "receiver_events": len(receiver),
        "sender_artifacts": len(s_keys),
        "receiver_artifacts": len(r_keys),
        "shared_artifacts": len(shared),
        "artifact_jaccard": len(shared) / len(union) if union else 0.0,
        "sender_shared_fraction": len(shared) / len(s_keys) if s_keys else 0.0,
        "receiver_shared_fraction": len(shared) / len(r_keys) if r_keys else 0.0,
        "median_abs_lag_seconds": median(lags, default=1e12),
        "median_positive_lag_seconds": median(positive_lags, default=1e12),
        "low_traffic_shared_weight": low_traffic_weight,
    }


def risk_score(features: dict) -> float:
    # Higher risk for more shared low-traffic artifacts and tighter timing.
    lag = min(features["median_abs_lag_seconds"], 30 * 24 * 3600)
    lag_component = 1.0 / (1.0 + math.log1p(max(lag, 0.0)))
    return (
        2.0 * features["artifact_jaccard"]
        + 1.5 * features["sender_shared_fraction"]
        + 1.5 * features["receiver_shared_fraction"]
        + 0.2 * features["shared_artifacts"]
        + 2.0 * lag_component
        + features["low_traffic_shared_weight"]
    )


def run_pairwise(sender_dir: Path, receiver_dir: Path, *, seed: int) -> dict:
    senders = collect_traces(sender_dir)
    receivers = collect_traces(receiver_dir)
    if not senders:
        raise RuntimeError(f"no sender event traces found in {sender_dir}")
    if not receivers:
        raise RuntimeError(
            f"no receiver event traces found in {receiver_dir}; metadata-only receiver "
            "records are insufficient for pairwise co-access/timing detection"
        )

    common = sorted(set(senders) & set(receivers))
    if len(common) < 2:
        raise RuntimeError("need at least two matched sender/receiver event pairs")

    artifact_df = Counter()
    for trace in list(senders.values()) + list(receivers.values()):
        artifact_df.update(set(artifact_key(event) for event in trace))

    rng = random.Random(seed)
    shuffled = common[:]
    while True:
        rng.shuffle(shuffled)
        if all(a != b for a, b in zip(common, shuffled)):
            break

    rows = []
    labels = []
    scores = []
    for sid, rid, label in [(x, x, 1) for x in common] + [(x, y, 0) for x, y in zip(common, shuffled)]:
        feats = pair_features(senders[sid], receivers[rid], artifact_df)
        score = risk_score(feats)
        rows.append({"sender_id": sid, "receiver_id": rid, "label": label, "score": score, **feats})
        labels.append(label)
        scores.append(score)

    feature_summary = {}
    feature_names = [k for k in rows[0] if k not in {"sender_id", "receiver_id", "label", "score"}]
    for name in feature_names:
        pos = [float(row[name]) for row in rows if row["label"] == 1]
        neg = [float(row[name]) for row in rows if row["label"] == 0]
        feature_summary[name] = {
            "positive_mean": sum(pos) / len(pos) if pos else 0.0,
            "negative_mean": sum(neg) / len(neg) if neg else 0.0,
        }

    return {
        "status": "complete",
        "num_positive_pairs": len(common),
        "num_negative_pairs": len(common),
        "auc": auc(labels, scores),
        "score_description": "handcrafted co-access/timing risk score; higher means more pair-coupled",
        "feature_summary": feature_summary,
        "rows": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sender-dir", type=Path, required=True)
    parser.add_argument("--receiver-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument(
        "--metadata-only-ok",
        action="store_true",
        help="Write an insufficient-data report instead of exiting non-zero.",
    )
    args = parser.parse_args()

    try:
        report = run_pairwise(args.sender_dir, args.receiver_dir, seed=args.seed)
    except Exception as exc:
        if not args.metadata_only_ok:
            raise
        report = {
            "status": "insufficient_data",
            "reason": str(exc),
            "required_input": "receiver JSONL event logs with timestamps and artifact identifiers",
        }

    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report.get("status") != "insufficient_data" or args.metadata_only_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
