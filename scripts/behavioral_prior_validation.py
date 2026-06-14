#!/usr/bin/env python3
"""Validate behavior-only generated traces against real benign traces.

This is a lightweight, dependency-free diagnostic for the paper's generator-gap
question. It learns simple Markov/timing/revisit priors from benign traces,
generates synthetic behavior-only traces without semantic payloads, and measures
whether a transparent centroid detector can distinguish generated traces from
held-out real benign traces using behavioral/routing features.

The result is intentionally labeled a diagnostic: it does not use the LLM semantic
encoder and it should not be substituted for the full payload-overlay evaluation.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

Event = dict[str, Any]
Trace = list[Event]


def load_trace(path: Path) -> Trace:
    events = []
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for line in handle:
            if line.strip():
                obj = json.loads(line)
                if isinstance(obj, dict):
                    events.append(obj)
    events.sort(key=lambda e: float(e.get("timestamp") or 0.0))
    return events


def load_traces(trace_dir: Path) -> dict[str, Trace]:
    traces: dict[str, Trace] = {}
    for path in sorted(trace_dir.glob("*.jsonl")):
        trace = load_trace(path)
        if trace:
            traces[path.stem] = trace
    return traces


def artifact_key(event: Event) -> str:
    ident = event.get("identifier") or event.get("artifact_ids") or event.get("artifact_id") or event.get("url")
    if isinstance(ident, list):
        return json.dumps(ident, sort_keys=True, separators=(",", ":"))
    return str(ident or "")


def state_key(event: Event) -> tuple[str, str]:
    return (str(event.get("artifact_class") or "unknown"), str(event.get("action_type") or event.get("action") or "unknown"))


def entropy(counter: Counter) -> float:
    total = sum(counter.values())
    if total <= 0:
        return 0.0
    return -sum((v / total) * math.log(v / total, 2) for v in counter.values() if v)


def mean(values: Iterable[float]) -> float:
    vals = list(values)
    return sum(vals) / len(vals) if vals else 0.0


def stdev(values: Iterable[float]) -> float:
    vals = list(values)
    return statistics.pstdev(vals) if len(vals) > 1 else 0.0


def quantile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    if len(vals) == 1:
        return float(vals[0])
    pos = q * (len(vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    frac = pos - lo
    return float(vals[lo] * (1 - frac) + vals[hi] * frac)


def learn_priors(traces: dict[str, Trace]) -> dict:
    lengths = []
    deltas = []
    states = Counter()
    transitions: dict[tuple[str, str], Counter] = defaultdict(Counter)
    templates_by_state: dict[tuple[str, str], list[Event]] = defaultdict(list)
    artifact_pool = []
    revisit_rates = []

    for trace in traces.values():
        if not trace:
            continue
        lengths.append(len(trace))
        prev_state = None
        prev_ts = None
        artifacts = Counter()
        for event in trace:
            state = state_key(event)
            states[state] += 1
            templates_by_state[state].append(event)
            artifact_pool.append(artifact_key(event))
            artifacts[artifact_key(event)] += 1
            ts = float(event.get("timestamp") or 0.0)
            if prev_ts is not None and ts >= prev_ts:
                deltas.append(max(1.0, ts - prev_ts))
            if prev_state is not None:
                transitions[prev_state][state] += 1
            prev_state = state
            prev_ts = ts
        revisit_rates.append(1.0 - (len(artifacts) / len(trace)))

    return {
        "lengths": lengths or [100],
        "deltas": deltas or [180.0],
        "states": states,
        "transitions": transitions,
        "templates_by_state": templates_by_state,
        "artifact_pool": artifact_pool or ["synthetic-artifact"],
        "revisit_rates": revisit_rates or [0.8],
    }


def artifact_pool_by_class(traces: dict[str, Trace]) -> dict[str, list[str]]:
    pools: dict[str, set[str]] = defaultdict(set)
    for trace in traces.values():
        for event in trace:
            key = artifact_key(event)
            if key:
                pools[str(event.get("artifact_class") or "unknown")].add(key)
    return {cls: sorted(vals) for cls, vals in pools.items() if vals}


def sample_counter(counter: Counter, rng: random.Random) -> Any:
    total = sum(counter.values())
    if total <= 0:
        return rng.choice(list(counter.keys()))
    pick = rng.random() * total
    acc = 0.0
    for key, val in counter.items():
        acc += val
        if acc >= pick:
            return key
    return next(reversed(counter))


def generate_trace(priors: dict, rng: random.Random, idx: int) -> Trace:
    n = max(1, int(rng.choice(priors["lengths"])))
    start_ts = 1_748_736_000.0 + rng.randint(0, 7 * 24 * 3600)
    revisit_rate = min(max(float(rng.choice(priors["revisit_rates"])), 0.0), 0.98)
    artifact_memory: list[str] = []
    state = sample_counter(priors["states"], rng)
    events = []
    ts = start_ts

    for event_idx in range(n):
        if event_idx > 0:
            next_options = priors["transitions"].get(state)
            state = sample_counter(next_options, rng) if next_options else sample_counter(priors["states"], rng)
            ts += float(rng.choice(priors["deltas"]))

        template = rng.choice(priors["templates_by_state"].get(state) or [None])
        if artifact_memory and rng.random() < revisit_rate:
            ident = rng.choice(artifact_memory)
        else:
            ident = rng.choice(priors["artifact_pool"])
            artifact_memory.append(ident)

        artifact_class, action_type = state
        event = {
            "role": "synthetic_behavior",
            "epoch": event_idx,
            "artifact_class": artifact_class,
            "identifier": ["synthetic", ident] if not ident.startswith("[") else json.loads(ident),
            "url": template.get("url", "") if isinstance(template, dict) else "",
            "timestamp": ts,
            "action_type": action_type,
            "metadata": [],
            "semantic_text": "",
            "semantic_content_type": f"{artifact_class}:{action_type}",
        }
        events.append(event)
    return events


def generate_template_bootstrap_trace(templates: list[Trace], rng: random.Random, idx: int) -> Trace:
    """Bootstrap a whole benign behavioral template with small timestamp jitter.

    This models the structural-parity evaluation path: behavior is sampled as a
    coherent trace rather than event-by-event from independent marginals.
    """
    source = rng.choice(templates)
    if not source:
        return []
    base = float(source[0].get("timestamp") or 0.0)
    offset = rng.randint(-3 * 24 * 3600, 3 * 24 * 3600)
    out: Trace = []
    last_ts = None
    for event_idx, event in enumerate(source):
        row = dict(event)
        ts = float(row.get("timestamp") or base)
        jitter = rng.randint(-120, 120)
        new_ts = ts + offset + jitter
        if last_ts is not None and new_ts < last_ts:
            new_ts = last_ts + rng.randint(1, 30)
        row["timestamp"] = new_ts
        row["epoch"] = event_idx
        row["role"] = "generated_template_bootstrap"
        row["semantic_text"] = ""
        out.append(row)
        last_ts = new_ts
    return out


def generate_coherent_markov_trace(
    templates: list[Trace],
    artifact_pools: dict[str, list[str]],
    rng: random.Random,
    idx: int,
) -> Trace:
    """Generate behavior from a coherent empirical path, not iid marginals.

    The older independent sampler matched individual priors but broke the
    correlations that GitHub traces visibly have: long repository-view runs,
    slow per-trace timing rhythms, and artifact revisit structure. This sampler
    keeps the state/delta path from a randomly selected benign trace, then
    resamples artifact identities within artifact class. It remains behavior-only
    generation, but it no longer creates impossible marginal recombinations.
    """
    source = rng.choice(templates)
    if not source:
        return []

    base_ts = float(source[0].get("timestamp") or 0.0)
    start_ts = 1_748_736_000.0 + rng.randint(0, 7 * 24 * 3600)
    artifact_map: dict[str, str] = {}
    out: Trace = []
    last_ts = None

    for event_idx, event in enumerate(source):
        row = dict(event)
        original_artifact = artifact_key(event)
        cls = str(row.get("artifact_class") or "unknown")
        pool = artifact_pools.get(cls) or [original_artifact or f"synthetic-{cls}"]
        if original_artifact not in artifact_map:
            # Re-sample within class while preserving the template's revisit/run
            # structure. This is the smallest change that fixes the generator gap
            # without copying exact artifact identities trace-for-trace.
            artifact_map[original_artifact] = rng.choice(pool)
        ident = artifact_map[original_artifact]
        try:
            row["identifier"] = json.loads(ident) if ident.startswith("[") else ident
        except json.JSONDecodeError:
            row["identifier"] = ident

        ts = start_ts + (float(row.get("timestamp") or base_ts) - base_ts)
        jitter = rng.randint(-60, 60)
        ts += jitter
        if last_ts is not None and ts < last_ts:
            ts = last_ts + rng.randint(1, 30)
        row["timestamp"] = ts
        row["epoch"] = event_idx
        row["role"] = "generated_coherent_markov"
        row["semantic_text"] = ""
        row.pop("payload_chunk_index", None)
        row.pop("payload_bits", None)
        out.append(row)
        last_ts = ts
    return out


def extract_features(trace: Trace, feature_names: list[str] | None = None) -> dict[str, float]:
    timestamps = [float(e.get("timestamp") or 0.0) for e in trace]
    deltas = [b - a for a, b in zip(timestamps, timestamps[1:]) if b >= a]
    states = [state_key(e) for e in trace]
    classes = Counter(s[0] for s in states)
    actions = Counter(s[1] for s in states)
    transitions = Counter((a, b) for a, b in zip(states, states[1:]))
    artifacts = Counter(artifact_key(e) for e in trace)
    n = len(trace)
    feats = {
        "n_events": float(n),
        "duration": max(timestamps) - min(timestamps) if timestamps else 0.0,
        "delta_mean": mean(deltas),
        "delta_std": stdev(deltas),
        "delta_p50": quantile(deltas, 0.50),
        "delta_p90": quantile(deltas, 0.90),
        "class_entropy": entropy(classes),
        "action_entropy": entropy(actions),
        "unique_artifact_frac": len(artifacts) / n if n else 0.0,
        "max_revisit_frac": (max(artifacts.values()) / n) if artifacts and n else 0.0,
        "same_artifact_step_frac": mean(1.0 if artifact_key(a) == artifact_key(b) else 0.0 for a, b in zip(trace, trace[1:])),
    }
    for cls in ["Repository", "Commit", "PullRequest", "Issue", "IssueComment", "PullRequestComment", "CommitComment"]:
        feats[f"class_frac.{cls}"] = classes[cls] / n if n else 0.0
    for act in ["view", "edit", "create", "comment", "review", "unknown"]:
        feats[f"action_frac.{act}"] = actions[act] / n if n else 0.0
    top_transitions = feature_names or []
    for name in top_transitions:
        if name.startswith("transition_frac."):
            raw = name.split(".", 1)[1]
            left, right = raw.split("->")
            a = tuple(left.split("|", 1))
            b = tuple(right.split("|", 1))
            feats[name] = transitions[(a, b)] / max(len(states) - 1, 1)
    return feats


def top_transition_feature_names(traces: list[Trace], top_n: int = 24) -> list[str]:
    counts = Counter()
    for trace in traces:
        states = [state_key(e) for e in trace]
        counts.update((a, b) for a, b in zip(states, states[1:]))
    names = []
    for (a, b), _ in counts.most_common(top_n):
        names.append(f"transition_frac.{a[0]}|{a[1]}->{b[0]}|{b[1]}")
    return names


def vectorize(rows: list[dict[str, float]], names: list[str]) -> list[list[float]]:
    return [[float(row.get(name, 0.0)) for name in names] for row in rows]


def fit_centroid(train_x: list[list[float]], train_y: list[int]) -> dict:
    n_features = len(train_x[0])
    means = [mean(row[j] for row in train_x) for j in range(n_features)]
    stds = [stdev(row[j] for row in train_x) or 1.0 for j in range(n_features)]
    norm = [[(row[j] - means[j]) / stds[j] for j in range(n_features)] for row in train_x]
    centroids = {}
    for label in [0, 1]:
        subset = [row for row, y in zip(norm, train_y) if y == label]
        centroids[label] = [mean(row[j] for row in subset) for j in range(n_features)]
    return {"means": means, "stds": stds, "centroids": centroids}


def score_centroid(model: dict, rows: list[list[float]]) -> list[float]:
    scores = []
    means = model["means"]
    stds = model["stds"]
    c0 = model["centroids"][0]
    c1 = model["centroids"][1]
    for row in rows:
        z = [(row[j] - means[j]) / stds[j] for j in range(len(row))]
        d0 = math.sqrt(sum((z[j] - c0[j]) ** 2 for j in range(len(row))))
        d1 = math.sqrt(sum((z[j] - c1[j]) ** 2 for j in range(len(row))))
        scores.append(d0 - d1)  # higher => closer to generated centroid
    return scores


def auc(labels: list[int], scores: list[float]) -> float:
    pairs = sorted(zip(scores, labels), key=lambda x: x[0])
    n_pos = sum(labels)
    n_neg = len(labels) - n_pos
    rank_sum = 0.0
    i = 0
    while i < len(pairs):
        j = i + 1
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            j += 1
        avg_rank = (i + 1 + j) / 2.0
        rank_sum += sum(label for _, label in pairs[i:j]) * avg_rank
        i = j
    return (rank_sum - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg) if n_pos and n_neg else float("nan")


def threshold_at_fpr(labels: list[int], scores: list[float], target_fpr: float) -> float:
    neg_scores = sorted([s for y, s in zip(labels, scores) if y == 0], reverse=True)
    if not neg_scores:
        return float("inf")
    allowed_fp = max(0, int(math.floor(target_fpr * len(neg_scores))))
    if allowed_fp <= 0:
        return max(neg_scores) + 1e-12
    idx = min(allowed_fp - 1, len(neg_scores) - 1)
    return neg_scores[idx]


def rates(labels: list[int], scores: list[float], threshold: float) -> dict[str, float]:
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
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "tpr": tp / (tp + fn) if tp + fn else 0.0,
        "fpr": fp / (fp + tn) if fp + tn else 0.0,
    }


def feature_diagnostics(rows: list[dict], feature_names: list[str]) -> list[dict[str, float | str]]:
    diagnostics = []
    for name in feature_names:
        benign_vals = [float(row["features"].get(name, 0.0)) for row in rows if row["label"] == 0]
        generated_vals = [float(row["features"].get(name, 0.0)) for row in rows if row["label"] == 1]
        b_mean = mean(benign_vals)
        g_mean = mean(generated_vals)
        pooled = math.sqrt((stdev(benign_vals) ** 2 + stdev(generated_vals) ** 2) / 2.0) or 1.0
        diagnostics.append({
            "feature": name,
            "benign_mean": b_mean,
            "generated_mean": g_mean,
            "mean_difference": g_mean - b_mean,
            "absolute_effect_size": abs((g_mean - b_mean) / pooled),
        })
    diagnostics.sort(key=lambda row: float(row["absolute_effect_size"]), reverse=True)
    return diagnostics


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benign-dir", type=Path, default=Path("datasets/deploystega_bench_public_20260606/benign_traces"))
    parser.add_argument("--out-dir", type=Path, default=Path("experiments/local_paper_additions_20260614/behavioral_prior_validation"))
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--target-fpr", type=float, default=0.05)
    parser.add_argument(
        "--mode",
        choices=("independent_markov", "coherent_markov", "template_bootstrap"),
        default="independent_markov",
        help="independent_markov tests the simple iid sampler; coherent_markov keeps empirical state/timing paths; template_bootstrap tests structural parity.",
    )
    args = parser.parse_args()

    rng = random.Random(args.seed)
    benign = load_traces(args.benign_dir)
    if len(benign) < 10:
        raise RuntimeError("need at least 10 benign traces")
    priors = learn_priors(benign)
    if args.mode == "independent_markov":
        generated = {f"generated_{i:06d}": generate_trace(priors, rng, i) for i in range(len(benign))}
        diagnostic_scope = (
            "behavior-only independent Markov/timing/revisit sampler learned from public benign traces; "
            "no semantic encoder or receiver behavior"
        )
    elif args.mode == "coherent_markov":
        benign_templates = list(benign.values())
        pools = artifact_pool_by_class(benign)
        generated = {
            f"coherent_{i:06d}": generate_coherent_markov_trace(benign_templates, pools, rng, i)
            for i in range(len(benign))
        }
        diagnostic_scope = (
            "behavior-only coherent Markov sampler preserving empirical state/timing paths while "
            "resampling artifact identities within class; no semantic encoder or receiver behavior"
        )
    else:
        benign_templates = list(benign.values())
        generated = {
            f"bootstrap_{i:06d}": generate_template_bootstrap_trace(benign_templates, rng, i)
            for i in range(len(benign))
        }
        diagnostic_scope = (
            "behavior-only whole-trace template bootstrap matching the structural-parity evaluation path; "
            "no semantic encoder or receiver behavior"
        )

    all_traces = list(benign.values()) + list(generated.values())
    transition_names = top_transition_feature_names(all_traces)
    rows = []
    for trace_id, trace in benign.items():
        rows.append({"trace_id": trace_id, "label": 0, "features": extract_features(trace, transition_names)})
    for trace_id, trace in generated.items():
        rows.append({"trace_id": trace_id, "label": 1, "features": extract_features(trace, transition_names)})
    rng.shuffle(rows)

    feature_names = sorted(rows[0]["features"].keys())
    train_cut = int(0.60 * len(rows))
    val_cut = int(0.80 * len(rows))
    train, val, test = rows[:train_cut], rows[train_cut:val_cut], rows[val_cut:]
    model = fit_centroid(vectorize([r["features"] for r in train], feature_names), [r["label"] for r in train])
    val_scores = score_centroid(model, vectorize([r["features"] for r in val], feature_names))
    test_scores = score_centroid(model, vectorize([r["features"] for r in test], feature_names))
    val_labels = [r["label"] for r in val]
    test_labels = [r["label"] for r in test]
    threshold = threshold_at_fpr(val_labels, val_scores, args.target_fpr)
    report = {
        "status": "complete",
        "mode": args.mode,
        "diagnostic_scope": diagnostic_scope,
        "num_real_benign": len(benign),
        "num_generated": len(generated),
        "classifier": "dependency-free z-scored nearest-centroid detector",
        "target_fpr": args.target_fpr,
        "validation_auc": auc(val_labels, val_scores),
        "test_auc": auc(test_labels, test_scores),
        "validation_threshold": threshold,
        "validation_rates": rates(val_labels, val_scores, threshold),
        "test_rates": rates(test_labels, test_scores, threshold),
        "feature_count": len(feature_names),
        "feature_names": feature_names,
        "top_feature_diagnostics": feature_diagnostics(rows, feature_names)[:30],
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "results.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with (args.out_dir / "generated_preview.jsonl").open("w", encoding="utf-8") as handle:
        for idx, trace in list(generated.items())[:5]:
            handle.write(json.dumps({"trace_id": idx, "events": trace[:5]}, sort_keys=True) + "\n")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
