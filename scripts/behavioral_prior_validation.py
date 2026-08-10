#!/usr/bin/env python3
"""Diagnose behavior-only models against held-out real benign traces.

This is a lightweight, dependency-free diagnostic for the paper's generator-gap
question. It learns simple Markov/timing/revisit priors from benign traces,
generates synthetic behavior-only traces without semantic payloads, and measures
whether a transparent centroid detector can distinguish generated traces from
held-out real benign traces using behavioral/routing features.

Empirical-path replay and template bootstrap are controls, not independent
generators. Their outputs stay grouped with the source trace so a source path
cannot appear across training and test. Only the independent Markov mode tests
an independently sampled generator, and it learns priors from the fit
partition only.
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

try:
    from scripts.equivalence import auc_equivalence_decision
    from scripts.build_research_splits import TextOverlapIndex, _actor_ids, _repository_id, _text
except ImportError:  # pragma: no cover - direct script execution
    from equivalence import auc_equivalence_decision
    from build_research_splits import TextOverlapIndex, _actor_ids, _repository_id, _text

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


def load_explicit_partitions(
    directories: dict[str, Path],
    *,
    text_overlap_threshold: float = 0.80,
    text_shingle_size: int = 5,
) -> tuple[dict[str, Trace], dict[str, list[str]], dict[str, Any]]:
    """Load and fail-closed validate the three preregistered partitions."""

    benign: dict[str, Trace] = {}
    partition_ids: dict[str, list[str]] = {}
    actors: dict[str, set[str]] = {}
    repositories: dict[str, set[str]] = {}
    texts: dict[str, list[str]] = {}
    time_ranges: dict[str, tuple[float, float]] = {}
    for partition in ("fit", "validation", "test"):
        raw = load_traces(directories[partition])
        if len(raw) < 2:
            raise RuntimeError(f"explicit {partition} partition needs at least two traces")
        partition_ids[partition] = []
        actors[partition] = set()
        repositories[partition] = set()
        texts[partition] = []
        timestamps: list[float] = []
        for trace_id, trace in raw.items():
            qualified = f"{partition}:{trace_id}"
            benign[qualified] = trace
            partition_ids[partition].append(qualified)
            for event in trace:
                event_actors = _actor_ids(event)
                repository = _repository_id(event)
                if not event_actors or not repository:
                    raise RuntimeError(
                        f"explicit {partition} trace {trace_id!r} lacks actor/repository identity"
                    )
                actors[partition].update(event_actors)
                repositories[partition].add(repository)
                value = _text(event)
                if value:
                    texts[partition].append(value)
                timestamps.append(float(event.get("timestamp") or 0.0))
        time_ranges[partition] = (min(timestamps), max(timestamps))

    for left, right in (("fit", "validation"), ("fit", "test"), ("validation", "test")):
        if actors[left] & actors[right]:
            raise RuntimeError(f"actor identity overlaps explicit {left}/{right} partitions")
        if repositories[left] & repositories[right]:
            raise RuntimeError(f"repository identity overlaps explicit {left}/{right} partitions")
    if not (
        time_ranges["fit"][1] < time_ranges["validation"][0]
        and time_ranges["validation"][1] < time_ranges["test"][0]
    ):
        raise RuntimeError("explicit partitions are not strictly chronological")

    test_index = TextOverlapIndex(texts["test"], shingle_size=text_shingle_size)
    if any(
        test_index.overlaps(value, threshold=text_overlap_threshold)
        for value in texts["validation"]
    ):
        raise RuntimeError("validation text is near-duplicate of test text")
    later_index = TextOverlapIndex(
        texts["validation"] + texts["test"],
        shingle_size=text_shingle_size,
    )
    if any(
        later_index.overlaps(value, threshold=text_overlap_threshold)
        for value in texts["fit"]
    ):
        raise RuntimeError("fit text is near-duplicate of validation/test text")

    return benign, partition_ids, {
        "type": "explicit_chronological_identity_and_text_disjoint",
        "directories": {key: str(value.resolve()) for key, value in directories.items()},
        "time_ranges": {
            key: {"minimum": value[0], "maximum": value[1]}
            for key, value in time_ranges.items()
        },
        "actors": {key: len(value) for key, value in actors.items()},
        "repositories": {key: len(value) for key, value in repositories.items()},
        "text_overlap_jaccard_threshold": text_overlap_threshold,
        "text_shingle_size": text_shingle_size,
    }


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


def sessionize(trace: Trace, *, gap_seconds: float = 1800.0) -> list[Trace]:
    """Split one trace at inactivity gaps without using any evaluation labels."""

    sessions: list[Trace] = []
    current: Trace = []
    previous: float | None = None
    for event in sorted(trace, key=lambda row: float(row.get("timestamp") or 0.0)):
        timestamp = float(event.get("timestamp") or 0.0)
        if current and previous is not None and timestamp - previous > gap_seconds:
            sessions.append(current)
            current = []
        current.append(event)
        previous = timestamp
    if current:
        sessions.append(current)
    return sessions


def workflow_phase(position: int, total: int) -> str:
    if total <= 1:
        return "single"
    ratio = position / max(total - 1, 1)
    if ratio < 1 / 3:
        return "opening"
    if ratio < 2 / 3:
        return "working"
    return "closing"


def learn_hierarchical_priors(
    traces: dict[str, Trace],
    *,
    session_gap_seconds: float = 1800.0,
) -> dict[str, Any]:
    """Fit a hierarchical semi-Markov model on fit traces only.

    The hierarchy is trace -> session -> workflow phase -> state run -> event.
    Timing, run lengths, revisits, and artifact identities are conditioned at
    the level where they are observed instead of sampled from global marginals.
    """

    session_counts: list[int] = []
    session_lengths: list[int] = []
    inter_session_gaps: list[float] = []
    first_timestamps: list[float] = []
    initial_states: dict[str, Counter] = defaultdict(Counter)
    transitions: dict[tuple[str, tuple[str, str]], Counter] = defaultdict(Counter)
    run_lengths: dict[tuple[str, tuple[str, str]], list[int]] = defaultdict(list)
    within_run_deltas: dict[tuple[str, tuple[str, str]], list[float]] = defaultdict(list)
    between_run_deltas: dict[
        tuple[str, tuple[str, str], tuple[str, str]], list[float]
    ] = defaultdict(list)
    same_artifact_within_run: dict[tuple[str, tuple[str, str]], Counter] = defaultdict(Counter)
    revisit_by_phase_class: dict[tuple[str, str], Counter] = defaultdict(Counter)
    revisit_distances: dict[tuple[str, str], list[int]] = defaultdict(list)
    artifact_pools: dict[str, set[str]] = defaultdict(set)
    templates_by_state: dict[tuple[str, str], list[Event]] = defaultdict(list)
    global_states: Counter = Counter()
    global_deltas: list[float] = []
    global_run_lengths: list[int] = []
    trace_profiles: list[dict[str, Any]] = []

    for trace in traces.values():
        sessions = sessionize(trace, gap_seconds=session_gap_seconds)
        if not sessions:
            continue
        ordered = [event for session in sessions for event in session]
        profile_within_session_deltas = [
            max(
                1.0,
                float(right.get("timestamp") or 0.0)
                - float(left.get("timestamp") or 0.0),
            )
            for session in sessions
            for left, right in zip(session, session[1:])
            if float(right.get("timestamp") or 0.0)
            >= float(left.get("timestamp") or 0.0)
        ]
        profile_inter_session_gaps = [
            max(
                session_gap_seconds + 1.0,
                float(right[0].get("timestamp") or 0.0)
                - float(left[-1].get("timestamp") or 0.0),
            )
            for left, right in zip(sessions, sessions[1:])
        ]
        trace_profiles.append({
            "session_lengths": [len(session) for session in sessions],
            "state_counts": Counter(state_key(event) for event in ordered),
            "within_session_deltas": profile_within_session_deltas or [60.0],
            "inter_session_gaps": profile_inter_session_gaps,
        })
        session_counts.append(len(sessions))
        first_timestamps.append(float(sessions[0][0].get("timestamp") or 0.0))
        for left, right in zip(sessions, sessions[1:]):
            inter_session_gaps.append(
                max(
                    session_gap_seconds + 1.0,
                    float(right[0].get("timestamp") or 0.0)
                    - float(left[-1].get("timestamp") or 0.0),
                )
            )

        last_seen_artifact: dict[str, int] = {}
        trace_event_index = 0
        for session in sessions:
            session_lengths.append(len(session))
            runs: list[tuple[tuple[str, str], Trace]] = []
            for event in session:
                state = state_key(event)
                global_states[state] += 1
                templates_by_state[state].append(event)
                cls = state[0]
                key = artifact_key(event)
                if key:
                    artifact_pools[cls].add(key)
                if runs and runs[-1][0] == state:
                    runs[-1][1].append(event)
                else:
                    runs.append((state, [event]))

            previous_state: tuple[str, str] | None = None
            previous_last_timestamp: float | None = None
            for run_index, (state, events) in enumerate(runs):
                phase = workflow_phase(run_index, len(runs))
                if previous_state is None:
                    initial_states[phase][state] += 1
                else:
                    transitions[(phase, previous_state)][state] += 1
                    delta = float(events[0].get("timestamp") or 0.0) - float(previous_last_timestamp or 0.0)
                    if delta >= 0:
                        between_run_deltas[(phase, previous_state, state)].append(max(1.0, delta))
                        global_deltas.append(max(1.0, delta))
                run_lengths[(phase, state)].append(len(events))
                global_run_lengths.append(len(events))
                prior_artifact = None
                prior_timestamp = None
                for event in events:
                    timestamp = float(event.get("timestamp") or 0.0)
                    key = artifact_key(event)
                    cls = state[0]
                    if prior_timestamp is not None and timestamp >= prior_timestamp:
                        delta = max(1.0, timestamp - prior_timestamp)
                        within_run_deltas[(phase, state)].append(delta)
                        global_deltas.append(delta)
                    if prior_artifact is not None:
                        same_artifact_within_run[(phase, state)][key == prior_artifact] += 1
                    was_revisit = key in last_seen_artifact
                    revisit_by_phase_class[(phase, cls)][was_revisit] += 1
                    if was_revisit:
                        revisit_distances[(phase, cls)].append(
                            max(1, trace_event_index - last_seen_artifact[key])
                        )
                    if key:
                        last_seen_artifact[key] = trace_event_index
                    prior_artifact = key
                    prior_timestamp = timestamp
                    trace_event_index += 1
                previous_state = state
                previous_last_timestamp = float(events[-1].get("timestamp") or 0.0)

    if not session_counts or not global_states:
        raise RuntimeError("cannot fit hierarchical generator without non-empty fit traces")
    return {
        "model_type": "hierarchical_semi_markov_random_effects_v3",
        "session_gap_seconds": session_gap_seconds,
        "session_counts": session_counts,
        "session_lengths": session_lengths,
        "inter_session_gaps": inter_session_gaps or [session_gap_seconds + 1.0],
        "first_timestamps": first_timestamps,
        "initial_states": initial_states,
        "transitions": transitions,
        "run_lengths": run_lengths,
        "within_run_deltas": within_run_deltas,
        "between_run_deltas": between_run_deltas,
        "same_artifact_within_run": same_artifact_within_run,
        "revisit_by_phase_class": revisit_by_phase_class,
        "revisit_distances": revisit_distances,
        "artifact_pools": {key: sorted(values) for key, values in artifact_pools.items()},
        "templates_by_state": templates_by_state,
        "global_states": global_states,
        "global_deltas": global_deltas or [60.0],
        "global_run_lengths": global_run_lengths or [1],
        "trace_profiles": trace_profiles,
    }


def _sample_list(values: list[Any] | None, fallback: list[Any], rng: random.Random) -> Any:
    return rng.choice(values or fallback)


def _counter_probability(counter: Counter, key: Any, default: float) -> float:
    total = sum(counter.values())
    return counter[key] / total if total else default


def _profile_conditioned_counter(
    base: Counter,
    profile: Counter,
    *,
    profile_strength: float,
) -> Counter:
    """Apply a sampled trace-level random effect to a local transition law."""

    if not 0.0 <= profile_strength <= 1.0:
        raise ValueError("profile_strength must be in [0, 1]")
    base_total = sum(base.values())
    profile_total = sum(profile.values())
    if base_total <= 0 or profile_total <= 0:
        raise RuntimeError("state distributions must be non-empty")
    states = set(base) | set(profile)
    return Counter({
        state: (
            (1.0 - profile_strength) * base[state] / base_total
            + profile_strength * profile[state] / profile_total
        )
        for state in states
    })


def generate_hierarchical_trace(
    priors: dict[str, Any],
    rng: random.Random,
    idx: int,
    *,
    profile_strength: float = 0.8,
) -> Trace:
    profile = rng.choice(priors["trace_profiles"])
    profile_states = Counter(profile["state_counts"])
    profile_session_lengths = list(profile["session_lengths"])
    number_sessions = len(profile_session_lengths)
    timestamp = float(rng.choice(priors["first_timestamps"])) + rng.randint(-7 * 86400, 7 * 86400)
    artifact_memory: dict[str, list[str]] = defaultdict(list)
    recent_artifacts: list[str] = []
    output: Trace = []
    previous_state: tuple[str, str] | None = None

    for session_index in range(number_sessions):
        if session_index:
            timestamp += float(rng.choice(
                profile["inter_session_gaps"] or priors["inter_session_gaps"]
            ))
        target_length = max(1, int(profile_session_lengths[session_index]))
        generated_in_session = 0
        run_index = 0
        while generated_in_session < target_length:
            phase = workflow_phase(generated_in_session, target_length)
            if previous_state is None or generated_in_session == 0:
                initial = priors["initial_states"].get(phase)
                state = sample_counter(
                    _profile_conditioned_counter(
                        initial or priors["global_states"],
                        profile_states,
                        profile_strength=profile_strength,
                    ),
                    rng,
                )
            else:
                options = priors["transitions"].get((phase, previous_state))
                state = sample_counter(
                    _profile_conditioned_counter(
                        options or priors["global_states"],
                        profile_states,
                        profile_strength=profile_strength,
                    ),
                    rng,
                )
                delay = rng.choice(profile["within_session_deltas"])
                timestamp += max(1.0, float(delay))

            run_length = int(_sample_list(
                priors["run_lengths"].get((phase, state)),
                priors["global_run_lengths"],
                rng,
            ))
            run_length = max(1, min(run_length, target_length - generated_in_session))
            prior_artifact = None
            for event_in_run in range(run_length):
                if event_in_run:
                    delay = rng.choice(profile["within_session_deltas"])
                    timestamp += max(1.0, float(delay))
                cls, action = state
                pool = priors["artifact_pools"].get(cls) or [f"generated-{cls}"]
                same_counter = priors["same_artifact_within_run"].get((phase, state), Counter())
                same_probability = _counter_probability(same_counter, True, 0.0)
                revisit_counter = priors["revisit_by_phase_class"].get((phase, cls), Counter())
                revisit_probability = _counter_probability(revisit_counter, True, 0.25)
                if prior_artifact and rng.random() < same_probability:
                    ident = prior_artifact
                elif artifact_memory[cls] and rng.random() < revisit_probability:
                    distances = priors["revisit_distances"].get((phase, cls)) or [1]
                    distance = max(1, int(rng.choice(distances)))
                    candidates = recent_artifacts[-distance:]
                    class_candidates = [value for value in candidates if value in artifact_memory[cls]]
                    ident = rng.choice(class_candidates or artifact_memory[cls])
                else:
                    ident = rng.choice(pool)
                    artifact_memory[cls].append(ident)
                recent_artifacts.append(ident)
                template = rng.choice(priors["templates_by_state"].get(state) or [{}])
                try:
                    identifier = json.loads(ident) if ident.startswith("[") else ident
                except json.JSONDecodeError:
                    identifier = ident
                output.append({
                    "role": "generated_hierarchical_behavior",
                    "epoch": len(output),
                    "artifact_class": cls,
                    "identifier": identifier,
                    "url": template.get("url", "") if isinstance(template, dict) else "",
                    "timestamp": timestamp,
                    "action_type": action,
                    "metadata": [],
                    "semantic_text": "",
                    "semantic_content_type": f"{cls}:{action}",
                    "workflow_phase": phase,
                    "session_index": session_index,
                })
                prior_artifact = ident
                generated_in_session += 1
            previous_state = state
            run_index += 1
    return output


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


def generate_template_bootstrap_trace(source: Trace, rng: random.Random, idx: int) -> Trace:
    """Bootstrap a whole benign behavioral template with small timestamp jitter.

    This models the structural-parity evaluation path: behavior is sampled as a
    coherent trace rather than event-by-event from independent marginals.
    """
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


def generate_empirical_path_replay_control(
    source: Trace,
    artifact_pools: dict[str, list[str]],
    rng: random.Random,
    idx: int,
) -> Trace:
    """Replay a source path while changing artifact identities.

    The older independent sampler matched individual priors but broke the
    correlations that GitHub traces visibly have: long repository-view runs,
    slow per-trace timing rhythms, and artifact revisit structure. This sampler
    keeps the state/delta path from a randomly selected benign trace, then
    resamples artifact identities within artifact class. This is deliberately
    a replay control, not evidence that an independent generator matches real
    traces.
    """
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
        row["role"] = "empirical_path_replay_control"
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


def source_group_auc_inference(
    rows: list[dict[str, Any]],
    scores: list[float],
    *,
    seed: int,
    iterations: int = 2000,
) -> dict[str, Any]:
    by_source: dict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        by_source[str(row["source_trace_id"])].append(index)
    source_ids = sorted(by_source)
    labels = [int(row["label"]) for row in rows]
    rng = random.Random(seed)
    bootstrap_values: list[float] = []
    for _ in range(iterations):
        sampled = [rng.choice(source_ids) for _ in source_ids]
        indices = [index for source_id in sampled for index in by_source[source_id]]
        value = auc([labels[index] for index in indices], [scores[index] for index in indices])
        if math.isfinite(value):
            bootstrap_values.append(value)
    if not bootstrap_values:
        raise RuntimeError("no valid source-group bootstrap samples")
    bootstrap_values.sort()

    observed = auc(labels, scores)
    observed_extreme = abs(observed - 0.5)
    extreme_count = 0
    valid_permutations = 0
    for _ in range(iterations):
        permuted = labels[:]
        for indices in by_source.values():
            if rng.random() < 0.5:
                values = [permuted[index] for index in indices]
                if len(values) == 2:
                    values.reverse()
                else:
                    rng.shuffle(values)
                for index, value in zip(indices, values):
                    permuted[index] = value
        value = auc(permuted, scores)
        if not math.isfinite(value):
            continue
        valid_permutations += 1
        if abs(value - 0.5) >= observed_extreme - 1e-12:
            extreme_count += 1
    return {
        "grouping": "source_trace_id",
        "auc_ci_low": quantile(bootstrap_values, 0.025),
        "auc_ci_high": quantile(bootstrap_values, 0.975),
        "bootstrap_valid": len(bootstrap_values),
        "permutation_p_value": (
            (extreme_count + 1) / (valid_permutations + 1)
            if valid_permutations
            else None
        ),
        "permutation_valid": valid_permutations,
    }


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
    parser.add_argument("--benign-dir", type=Path)
    parser.add_argument("--fit-dir", type=Path)
    parser.add_argument("--validation-dir", type=Path)
    parser.add_argument("--test-dir", type=Path)
    parser.add_argument("--out-dir", type=Path, default=Path("experiments/local_paper_additions_20260614/behavioral_prior_validation"))
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--target-fpr", type=float, default=0.05)
    parser.add_argument("--equivalence-margin", type=float, default=0.05)
    parser.add_argument("--equivalence-confidence", type=float, default=0.95)
    parser.add_argument("--minimum-test-groups", type=int, default=100)
    parser.add_argument(
        "--profile-strength",
        type=float,
        default=0.8,
        help="Preregistered weight of the sampled trace-level state-mixture random effect.",
    )
    parser.add_argument(
        "--mode",
        choices=(
            "hierarchical_semi_markov",
            "independent_markov",
            "empirical_path_replay_control",
            "template_bootstrap_control",
        ),
        default="hierarchical_semi_markov",
        help=(
            "hierarchical_semi_markov is the primary fit-only independent generator; "
            "independent_markov is a legacy diagnostic; replay/bootstrap modes are "
            "source-grouped controls and cannot support a generator claim."
        ),
    )
    args = parser.parse_args()

    rng = random.Random(args.seed)
    explicit_values = (args.fit_dir, args.validation_dir, args.test_dir)
    if any(explicit_values):
        if not all(explicit_values) or args.benign_dir is not None:
            parser.error("use either --benign-dir or all of --fit-dir/--validation-dir/--test-dir")
        benign, partition_ids, partition_source = load_explicit_partitions(
            {
                "fit": args.fit_dir,
                "validation": args.validation_dir,
                "test": args.test_dir,
            }
        )
        trace_ids = sorted(benign)
    else:
        benign_dir = args.benign_dir or Path(
            "datasets/deploystega_bench_public_20260606/benign_traces"
        )
        benign = load_traces(benign_dir)
        if len(benign) < 10:
            raise RuntimeError("need at least 10 benign traces")
        trace_ids = sorted(benign)
        rng.shuffle(trace_ids)
        train_cut = max(1, int(0.60 * len(trace_ids)))
        val_cut = max(train_cut + 1, int(0.80 * len(trace_ids)))
        if val_cut >= len(trace_ids):
            val_cut = len(trace_ids) - 1
        partition_ids = {
            "fit": trace_ids[:train_cut],
            "validation": trace_ids[train_cut:val_cut],
            "test": trace_ids[val_cut:],
        }
        partition_source = {
            "type": "legacy_seeded_identity_partition",
            "directory": str(benign_dir.resolve()),
        }
    if any(not ids for ids in partition_ids.values()):
        raise RuntimeError("need non-empty fit, validation, and test source partitions")

    fit_benign = {trace_id: benign[trace_id] for trace_id in partition_ids["fit"]}
    priors = learn_priors(fit_benign)
    generated_by_source: dict[str, Trace] = {}
    if args.mode == "hierarchical_semi_markov":
        hierarchical = learn_hierarchical_priors(fit_benign)
        for index, trace_id in enumerate(trace_ids):
            generated_by_source[trace_id] = generate_hierarchical_trace(
                hierarchical,
                rng,
                index,
                profile_strength=args.profile_strength,
            )
        diagnostic_scope = (
            "independent fit-only hierarchical semi-Markov sampler over sessions, workflow "
            "phases, state runs, conditional timing, revisits, and class-conditioned artifacts; "
            "source IDs are split before evaluation; no held-out paths are replayed"
        )
        claim_status = "independent_hierarchical_generator_diagnostic"
        generator_model = {
            "type": hierarchical["model_type"],
            "fit_trace_count": len(fit_benign),
            "session_gap_seconds": hierarchical["session_gap_seconds"],
            "observed_sessions": sum(hierarchical["session_counts"]),
            "states": len(hierarchical["global_states"]),
            "artifact_classes": sorted(hierarchical["artifact_pools"]),
            "profile_strength": args.profile_strength,
        }
    elif args.mode == "independent_markov":
        for index, trace_id in enumerate(trace_ids):
            generated_by_source[trace_id] = generate_trace(priors, rng, index)
        diagnostic_scope = (
            "behavior-only independent Markov/timing/revisit sampler learned from fit traces only; "
            "source IDs are split before evaluation; no semantic encoder or receiver behavior"
        )
        claim_status = "independent_generator_diagnostic"
        generator_model = {"type": "legacy_first_order_markov"}
    elif args.mode == "empirical_path_replay_control":
        for partition_name, ids in partition_ids.items():
            partition_traces = {trace_id: benign[trace_id] for trace_id in ids}
            pools = artifact_pool_by_class(partition_traces)
            for index, trace_id in enumerate(ids):
                generated_by_source[trace_id] = generate_empirical_path_replay_control(
                    benign[trace_id],
                    pools,
                    rng,
                    index,
                )
        diagnostic_scope = (
            "source-grouped empirical state/timing path replay with resampled artifact identities; "
            "control only, not an independent behavioral generator"
        )
        claim_status = "control_only_not_generator_evidence"
        generator_model = {"type": "empirical_path_replay_control"}
    else:
        for index, trace_id in enumerate(trace_ids):
            generated_by_source[trace_id] = generate_template_bootstrap_trace(
                benign[trace_id],
                rng,
                index,
            )
        diagnostic_scope = (
            "source-grouped whole-trace template bootstrap; control only, not an independent "
            "behavioral generator"
        )
        claim_status = "control_only_not_generator_evidence"
        generator_model = {"type": "template_bootstrap_control"}

    transition_training_traces = [benign[trace_id] for trace_id in partition_ids["fit"]] + [
        generated_by_source[trace_id] for trace_id in partition_ids["fit"]
    ]
    transition_names = top_transition_feature_names(transition_training_traces)
    rows_by_partition: dict[str, list[dict[str, Any]]] = {}
    for partition_name, ids in partition_ids.items():
        rows: list[dict[str, Any]] = []
        for trace_id in ids:
            rows.append(
                {
                    "trace_id": trace_id,
                    "source_trace_id": trace_id,
                    "label": 0,
                    "features": extract_features(benign[trace_id], transition_names),
                }
            )
            rows.append(
                {
                    "trace_id": f"generated:{trace_id}",
                    "source_trace_id": trace_id,
                    "label": 1,
                    "features": extract_features(generated_by_source[trace_id], transition_names),
                }
            )
        rng.shuffle(rows)
        rows_by_partition[partition_name] = rows

    train = rows_by_partition["fit"]
    val = rows_by_partition["validation"]
    test = rows_by_partition["test"]
    all_rows = train + val + test
    feature_names = sorted(train[0]["features"].keys())
    model = fit_centroid(vectorize([r["features"] for r in train], feature_names), [r["label"] for r in train])
    val_scores = score_centroid(model, vectorize([r["features"] for r in val], feature_names))
    test_scores = score_centroid(model, vectorize([r["features"] for r in test], feature_names))
    val_labels = [r["label"] for r in val]
    test_labels = [r["label"] for r in test]
    threshold = threshold_at_fpr(val_labels, val_scores, args.target_fpr)
    validation_inference = source_group_auc_inference(
        val,
        val_scores,
        seed=args.seed + 101,
    )
    test_inference = source_group_auc_inference(
        test,
        test_scores,
        seed=args.seed + 202,
    )
    test_auc = auc(test_labels, test_scores)
    equivalence = auc_equivalence_decision(
        estimate=test_auc,
        ci_low=float(test_inference["auc_ci_low"]),
        ci_high=float(test_inference["auc_ci_high"]),
        margin=args.equivalence_margin,
        confidence=args.equivalence_confidence,
        observed_groups=len(partition_ids["test"]),
        minimum_groups=args.minimum_test_groups,
    )
    report = {
        "status": "complete",
        "mode": args.mode,
        "claim_status": claim_status,
        "diagnostic_scope": diagnostic_scope,
        "generator_model": generator_model,
        "num_real_benign": len(benign),
        "num_generated": len(generated_by_source),
        "source_group_split": {
            name: sorted(ids) for name, ids in partition_ids.items()
        },
        "partition_source": partition_source,
        "source_overlap_across_partitions": False,
        "feature_selection_partition": "fit_only",
        "classifier": "dependency-free z-scored nearest-centroid detector",
        "target_fpr": args.target_fpr,
        "validation_auc": auc(val_labels, val_scores),
        "test_auc": test_auc,
        "validation_auc_inference": validation_inference,
        "test_auc_inference": test_inference,
        "preregistered_equivalence": equivalence,
        "validation_threshold": threshold,
        "validation_rates": rates(val_labels, val_scores, threshold),
        "test_rates": rates(test_labels, test_scores, threshold),
        "feature_count": len(feature_names),
        "feature_names": feature_names,
        "top_feature_diagnostics": feature_diagnostics(all_rows, feature_names)[:30],
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "results.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with (args.out_dir / "generated_preview.jsonl").open("w", encoding="utf-8") as handle:
        for idx, trace in list(generated_by_source.items())[:5]:
            handle.write(json.dumps({"trace_id": idx, "events": trace[:5]}, sort_keys=True) + "\n")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
