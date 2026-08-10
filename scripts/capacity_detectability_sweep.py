#!/usr/bin/env python3
"""Post-hoc diagnostic relating payload size to frozen adversary scores.

This dependency-free analysis uses already-frozen classifier score files and the
public receiver metadata. It does not retrain adversaries. For each classifier,
it bins covert test examples by decoded payload size and computes AUC against the
same benign test scores within each bin. This is not a prospective capacity
experiment and must not be used for a capacity or safety claim.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
from pathlib import Path
from typing import Iterable


def auc(labels: list[int], scores: list[float]) -> float:
    pairs = sorted(zip(scores, labels), key=lambda x: x[0])
    n_pos = sum(labels)
    n_neg = len(labels) - n_pos
    if not n_pos or not n_neg:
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


def percentile(sorted_values: list[float], q: float) -> float:
    if not sorted_values:
        return float("nan")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = q * (len(sorted_values) - 1)
    low = int(pos)
    high = min(low + 1, len(sorted_values) - 1)
    frac = pos - low
    return float(sorted_values[low] * (1 - frac) + sorted_values[high] * frac)


def mean(values: Iterable[float]) -> float:
    vals = list(values)
    return sum(vals) / len(vals) if vals else float("nan")


def pearson(xs: list[float], ys: list[float]) -> float:
    if len(xs) < 2 or len(xs) != len(ys):
        return float("nan")
    mx, my = mean(xs), mean(ys)
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 0 or vy <= 0:
        return float("nan")
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(vx * vy)


def load_capacity_map(receiver_dir: Path) -> dict[str, dict]:
    out = {}
    for path in sorted(receiver_dir.glob("*.jsonl")):
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            first = next((line for line in handle if line.strip()), None)
        if not first:
            continue
        obj = json.loads(first)
        source = str(obj.get("paired_covert_source_file") or "")
        match = re.match(r"(.+)\.jsonl$", source)
        if not match:
            continue
        bits = int(obj.get("decoded_secret_length") or 0) * 8
        out[match.group(1)] = {
            "payload_bits": bits,
            "payload_chunks": int(obj.get("payload_chunks") or 0),
            "verification_passed": bool(obj.get("verification_passed")),
        }
    return out


def load_scores(path: Path) -> list[dict]:
    rows = []
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for row in csv.DictReader(handle):
            rows.append({
                "source_file": row.get("source_file", ""),
                "group": row.get("group", ""),
                "label": int(row.get("label", 0)),
                "score": float(row.get("score", 0.0)),
            })
    return rows


def compute_rates(labels: list[int], scores: list[float], threshold: float) -> dict:
    tp = fp = tn = fn = 0
    for y, s in zip(labels, scores):
        pred = s >= threshold
        if y == 1 and pred:
            tp += 1
        elif y == 1:
            fn += 1
        elif pred:
            fp += 1
        else:
            tn += 1
    return {
        "fpr": fp / (fp + tn) if fp + tn else float("nan"),
        "tpr": tp / (tp + fn) if tp + fn else float("nan"),
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
    }


def analyze_score_dir(score_dir: Path, capacity: dict[str, dict], bins: int) -> dict:
    rows = load_scores(score_dir / "test_scores.csv")
    results_path = score_dir / "results.json"
    threshold = None
    if results_path.exists():
        threshold = json.loads(results_path.read_text()).get("validation_threshold")
    negatives = [r for r in rows if r["label"] == 0]
    positives = [r for r in rows if r["label"] == 1 and r["group"] in capacity and capacity[r["group"]].get("verification_passed")]
    bits = sorted(capacity[r["group"]]["payload_bits"] for r in positives)
    if not positives:
        return {"status": "insufficient_overlap", "model": score_dir.name}

    edges = [percentile(bits, i / bins) for i in range(bins + 1)]
    bin_reports = []
    for i in range(bins):
        lo, hi = edges[i], edges[i + 1]
        if i == bins - 1:
            pos_bin = [r for r in positives if lo <= capacity[r["group"]]["payload_bits"] <= hi]
        else:
            pos_bin = [r for r in positives if lo <= capacity[r["group"]]["payload_bits"] < hi]
        labels = [0] * len(negatives) + [1] * len(pos_bin)
        scores = [r["score"] for r in negatives] + [r["score"] for r in pos_bin]
        report = {
            "analysis_type": "post_hoc_frozen_score_diagnostic",
            "claim_status": "must_not_be_used_for_capacity_or_safety_claims",
            "detectors_retrained_per_capacity": False,
            "bin_index": i,
            "bits_min": lo,
            "bits_max": hi,
            "n_covert": len(pos_bin),
            "n_benign": len(negatives),
            "auc_vs_all_benign": auc(labels, scores) if pos_bin else float("nan"),
            "mean_covert_score": mean(r["score"] for r in pos_bin),
            "mean_benign_score": mean(r["score"] for r in negatives),
        }
        if threshold is not None and pos_bin:
            report["operating_point"] = compute_rates(labels, scores, float(threshold))
        bin_reports.append(report)

    pos_bits = [capacity[r["group"]]["payload_bits"] for r in positives]
    pos_scores = [r["score"] for r in positives]
    labels_all = [r["label"] for r in rows]
    scores_all = [r["score"] for r in rows]
    return {
        "status": "complete",
        "model": score_dir.name,
        "n_test_rows": len(rows),
        "n_benign": len(negatives),
        "n_covert_with_capacity_overlap": len(positives),
        "capacity_overlap_fraction_of_positive_test": len(positives) / max(sum(1 for r in rows if r["label"] == 1), 1),
        "overall_test_auc_from_scores": auc(labels_all, scores_all),
        "covert_score_payload_bits_pearson": pearson(pos_bits, pos_scores),
        "bins": bin_reports,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receiver-dir", type=Path, default=Path("datasets/deploystega_bench_public_20260606/receiver_traces"))
    parser.add_argument("--score-root", type=Path, default=Path("experiments/freeze_final_payload_overlay_20260604/nonbert_payload_overlay"))
    parser.add_argument("--out", type=Path, default=Path("experiments/local_paper_additions_20260614/capacity_detectability_sweep.json"))
    parser.add_argument("--bins", type=int, default=4)
    args = parser.parse_args()

    capacity = load_capacity_map(args.receiver_dir)
    reports = [analyze_score_dir(path, capacity, args.bins) for path in sorted(args.score_root.iterdir()) if (path / "test_scores.csv").exists()]
    out = {
        "status": "complete",
        "scope": "post-hoc capacity sweep using frozen test scores and public receiver metadata overlap; no adversary retraining",
        "receiver_capacity_records": len(capacity),
        "score_root": str(args.score_root),
        "models": reports,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
