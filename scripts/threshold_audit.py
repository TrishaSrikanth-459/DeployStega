#!/usr/bin/env python3
"""Audit threshold-sensitive metrics from frozen DeployStega result folders."""

from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path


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


def read_scores(path: Path) -> tuple[list[int], list[float]]:
    labels, scores = [], []
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for row in csv.DictReader(handle):
            labels.append(int(row["label"]))
            scores.append(float(row["score"]))
    return labels, scores


def rates(labels: list[int], scores: list[float], threshold: float) -> dict:
    tp = fp = tn = fn = 0
    for label, score in zip(labels, scores):
        pred = score >= threshold
        if label == 1 and pred:
            tp += 1
        elif label == 1:
            fn += 1
        elif pred:
            fp += 1
        else:
            tn += 1
    total = len(labels)
    return {
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "fpr": fp / (fp + tn) if fp + tn else float("nan"),
        "tpr": tp / (tp + fn) if tp + fn else float("nan"),
        "predicted_positive_rate": (tp + fp) / total if total else float("nan"),
        "single_class_prediction": (tp + fp == 0) or (tn + fn == 0),
    }


def epsilon(tpr: float, fpr: float, smoothing: float = 1e-6) -> float | None:
    if tpr == 0.0 and fpr == 0.0:
        return None
    return math.log((tpr + smoothing) / (fpr + smoothing))


def threshold_grid(labels: list[int], scores: list[float]) -> list[dict]:
    unique = sorted(set(scores), reverse=True)
    if not unique:
        return []
    candidates = [max(unique) + 1e-12] + unique + [min(unique) - 1e-12]
    points = []
    seen = set()
    for th in candidates:
        r = rates(labels, scores, th)
        key = (round(r["fpr"], 12), round(r["tpr"], 12))
        if key in seen:
            continue
        seen.add(key)
        points.append({"threshold": th, **r, "epsilon": epsilon(r["tpr"], r["fpr"])})
    return points


def summarize_dir(result_dir: Path, target_fpr: float) -> dict:
    result = json.loads((result_dir / "results.json").read_text())
    val_labels, val_scores = read_scores(result_dir / "validation_scores.csv")
    test_labels, test_scores = read_scores(result_dir / "test_scores.csv")
    threshold = float(result.get("validation_threshold"))
    val_rates = rates(val_labels, val_scores, threshold)
    test_rates = rates(test_labels, test_scores, threshold)
    grid = threshold_grid(test_labels, test_scores)
    nondeg = [p for p in grid if not p["single_class_prediction"] and p["fpr"] > 0 and p["tpr"] > 0]
    near_target = min(grid, key=lambda p: abs(p["fpr"] - target_fpr)) if grid else None
    best_youden = max(grid, key=lambda p: p["tpr"] - p["fpr"]) if grid else None
    flags = []
    if test_rates["single_class_prediction"]:
        flags.append("operating_point_single_class")
    if test_rates["fpr"] == 0.0 and test_rates["tpr"] == 0.0:
        flags.append("epsilon_zero_is_degenerate_not_indistinguishable")
    if result.get("roc_auc", auc(test_labels, test_scores)) < 0.5:
        flags.append("auc_below_random_check_score_orientation")
    if abs(test_rates["fpr"] - target_fpr) > 0.10:
        flags.append("test_fpr_far_from_target")
    return {
        "name": result_dir.name,
        "features": result.get("features"),
        "classifier": result.get("classifier"),
        "reported_auc": result.get("roc_auc"),
        "recomputed_test_auc": auc(test_labels, test_scores),
        "validation_threshold": threshold,
        "validation_rates_at_threshold": val_rates,
        "test_rates_at_threshold": test_rates,
        "epsilon_at_threshold_or_null": epsilon(test_rates["tpr"], test_rates["fpr"]),
        "num_non_degenerate_test_thresholds": len(nondeg),
        "nearest_test_point_to_target_fpr": near_target,
        "best_youden_test_point": best_youden,
        "flags": flags,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result-root", type=Path, default=Path("experiments/freeze_final_payload_overlay_20260604/nonbert_payload_overlay"))
    parser.add_argument("--extra-result-dir", type=Path, action="append", default=[])
    parser.add_argument("--out", type=Path, default=Path("experiments/local_paper_additions_20260614/threshold_audit.json"))
    parser.add_argument("--target-fpr", type=float, default=0.05)
    args = parser.parse_args()

    result_dirs = [p for p in sorted(args.result_root.iterdir()) if (p / "results.json").exists() and (p / "test_scores.csv").exists()]
    result_dirs.extend(p for p in args.extra_result_dir if (p / "results.json").exists() and (p / "test_scores.csv").exists())
    report = {
        "status": "complete",
        "target_fpr": args.target_fpr,
        "interpretation": "epsilon is set to null when TPR=FPR=0 because that is threshold degeneracy, not indistinguishability",
        "models": [summarize_dir(p, args.target_fpr) for p in result_dirs],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
