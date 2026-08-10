#!/usr/bin/env python3
"""Materialize simulation-only receiver event logs for sensitivity analysis.

Older DeployStega generation wrote receiver JSONL files as decode summaries only.
That is enough to check reliability, but not enough to evaluate a pairwise
sender/receiver adversary. This script samples background browsing and receiver
reads under an explicitly synthetic policy. Its output is not observed receiver
telemetry and must not be used to support a real-world coordination claim.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import shutil
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from routing.semantic.selection_encoder import (  # noqa: E402
    PublicSlotContext,
    observation_matches_context,
    read_session_manifest,
)

Event = dict[str, Any]


def load_jsonl_events(path: Path) -> list[Event]:
    rows: list[Event] = []
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for line in handle:
            if not line.strip():
                continue
            obj = json.loads(line)
            if isinstance(obj, dict) and isinstance(obj.get("events"), list):
                rows.extend(ev for ev in obj["events"] if isinstance(ev, dict))
            elif isinstance(obj, dict):
                rows.append(obj)
    return sorted(rows, key=lambda e: float(e.get("timestamp") or 0.0))


def write_jsonl(path: Path, rows: list[Event]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def trace_rng(seed: int, trace_id: str) -> random.Random:
    digest = hashlib.sha256(f"{seed}:{trace_id}".encode("utf-8")).hexdigest()
    return random.Random(int(digest[:16], 16))


def payload_events(
    events: list[Event],
    contexts: list[PublicSlotContext],
) -> list[Event]:
    selected: list[Event] = []
    search_start = 0
    for context in contexts:
        match = None
        for index in range(search_start, len(events)):
            event = events[index]
            action = str(event.get("action_type") or event.get("action") or "").lower()
            if action == "edit" and observation_matches_context(event, context):
                match = index
                break
        if match is None:
            raise RuntimeError(f"cannot match protocol slot {context.sequence} in sender trace")
        selected.append(events[match])
        search_start = match + 1
    return selected


def receiver_read_event(sender_event: Event, *, timestamp: float, idx: int) -> Event:
    event = dict(sender_event)
    event["role"] = "receiver"
    event["timestamp"] = float(timestamp)
    event["action_type"] = "view"
    event["epoch"] = idx
    event.pop("payload_chunk_index", None)
    event.pop("payload_bits", None)
    event.pop("decoded_secret", None)
    event["semantic_content_type"] = f"{event.get('artifact_class', 'unknown')}:view"
    event.pop("paired_sender_timestamp", None)
    event.pop("paired_sender_action_type", None)
    return event


def ordered_receiver_timestamps(
    sender_events: list[Event],
    *,
    rng: random.Random,
    lag_min_seconds: int,
    lag_max_seconds: int,
) -> list[float]:
    """Sample bounded lags while preserving the protocol slot sequence."""
    timestamps: list[float] = []
    previous: float | None = None
    for sender_event in sender_events:
        sender_timestamp = float(sender_event.get("timestamp") or 0.0)
        lower = int(math.ceil(sender_timestamp + lag_min_seconds))
        upper = int(math.floor(sender_timestamp + lag_max_seconds))
        if previous is not None:
            lower = max(lower, int(math.floor(previous)) + 1)
        if lower > upper:
            raise RuntimeError(
                "cannot preserve receiver slot order within configured lag bounds"
            )
        sampled = float(rng.randint(lower, upper))
        timestamps.append(sampled)
        previous = sampled
    return timestamps


def background_events(
    benign_templates: list[Path],
    *,
    rng: random.Random,
    target_count: int,
    window_start: float,
    window_end: float,
) -> list[Event]:
    if not benign_templates or target_count <= 0:
        return []
    out: list[Event] = []
    attempts = 0
    while len(out) < target_count and attempts < target_count * 10:
        attempts += 1
        template = rng.choice(benign_templates)
        rows = load_jsonl_events(template)
        if not rows:
            continue
        first_ts = float(rows[0].get("timestamp") or 0.0)
        last_ts = float(rows[-1].get("timestamp") or first_ts)
        duration = max(1.0, last_ts - first_ts)
        max_anchor = max(window_start, window_end - duration)
        anchor = rng.uniform(window_start, max_anchor) if max_anchor > window_start else window_start
        offset = anchor - first_ts
        for row in rows:
            if len(out) >= target_count:
                break
            ev = dict(row)
            ev["role"] = "receiver"
            ev["epoch"] = len(out)
            ev["timestamp"] = float(ev.get("timestamp") or first_ts) + offset + rng.randint(-90, 90)
            ev.pop("payload_chunk_index", None)
            ev.pop("payload_bits", None)
            out.append(ev)
    return out


def collect_decoy_events(trace_dir: Path | None) -> dict[str, list[Event]]:
    if trace_dir is None:
        return {}
    out: dict[str, list[Event]] = {}
    for path in sorted(trace_dir.glob("*.jsonl")):
        rows = [
            ev for ev in load_jsonl_events(path)
            if artifact_key(ev)
        ]
        if rows:
            out[path.stem] = rows
    return out


def artifact_key(event: Event) -> str:
    ident = event.get("identifier") or event.get("artifact_ids") or event.get("artifact_id") or event.get("url")
    if isinstance(ident, list):
        return json.dumps(ident, sort_keys=True, separators=(",", ":"))
    return str(ident or "")


def decoy_receiver_events(
    decoy_pool: dict[str, list[Event]],
    *,
    rng: random.Random,
    trace_stem: str,
    target_count: int,
    window_start: float,
    window_end: float,
) -> list[Event]:
    if target_count <= 0 or not decoy_pool:
        return []
    candidate_stems = [stem for stem in decoy_pool if stem != trace_stem]
    if not candidate_stems:
        candidate_stems = list(decoy_pool)
    out: list[Event] = []
    for idx in range(target_count):
        source = rng.choice(decoy_pool[rng.choice(candidate_stems)])
        ev = dict(source)
        ev["role"] = "receiver"
        ev["epoch"] = idx
        ev["action_type"] = "view"
        ev["timestamp"] = rng.uniform(window_start, window_end)
        ev["semantic_content_type"] = f"{ev.get('artifact_class', 'unknown')}:view"
        ev.pop("payload_chunk_index", None)
        ev.pop("payload_bits", None)
        out.append(ev)
    return out


def materialize(
    *,
    sender_dir: Path,
    benign_dir: Path,
    session_manifest_dir: Path,
    output_dir: Path,
    seed: int,
    lag_min_seconds: int,
    lag_max_seconds: int,
    background_fraction: float,
    decoy_dir: Path | None,
    decoy_events_per_trace: int,
    overwrite: bool,
) -> dict[str, Any]:
    if lag_min_seconds < 0 or lag_max_seconds < lag_min_seconds:
        raise ValueError("receiver lag must satisfy 0 <= minimum <= maximum")
    if background_fraction < 0 or decoy_events_per_trace < 0:
        raise ValueError("background fraction and decoy count must be non-negative")
    if output_dir.exists() and any(output_dir.iterdir()):
        if not overwrite:
            raise ValueError(
                f"output directory is not empty: {output_dir}; pass --overwrite to replace it"
            )
        resolved = output_dir.resolve()
        if resolved == Path(resolved.anchor):
            raise ValueError("refusing to overwrite a filesystem root")
        shutil.rmtree(resolved)
    sender_paths = sorted(sender_dir.glob("*.jsonl"))
    benign_templates = sorted(benign_dir.glob("*.jsonl"))
    if not sender_paths:
        raise ValueError(f"no sender JSONL files found under {sender_dir}")
    if not benign_templates and background_fraction > 0:
        raise ValueError(f"no benign background JSONL files found under {benign_dir}")
    decoy_pool = collect_decoy_events(decoy_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    reports = []
    for sender_path in sender_paths:
        sender_events = load_jsonl_events(sender_path)
        if not sender_events:
            continue
        rng = trace_rng(seed, sender_path.stem)
        session_path = session_manifest_dir / f"{sender_path.stem}.session.json"
        _session, contexts = read_session_manifest(session_path)
        payload = payload_events(sender_events, contexts)
        if not payload:
            continue
        bg_count = int(round(len(sender_events) * max(background_fraction, 0.0)))
        sender_times = [float(ev.get("timestamp") or 0.0) for ev in sender_events]
        window_start = min(sender_times) if sender_times else 1_748_736_000.0
        window_end = (max(sender_times) if sender_times else window_start) + lag_max_seconds
        receiver_events = background_events(
            benign_templates,
            rng=rng,
            target_count=bg_count,
            window_start=window_start,
            window_end=window_end,
        )
        receiver_events.extend(decoy_receiver_events(
            decoy_pool,
            rng=rng,
            trace_stem=sender_path.stem,
            target_count=decoy_events_per_trace,
            window_start=window_start,
            window_end=window_end,
        ))
        receiver_timestamps = ordered_receiver_timestamps(
            payload,
            rng=rng,
            lag_min_seconds=lag_min_seconds,
            lag_max_seconds=lag_max_seconds,
        )
        for idx, (sender_event, receiver_timestamp) in enumerate(
            zip(payload, receiver_timestamps)
        ):
            receiver_events.append(
                receiver_read_event(
                    sender_event,
                    timestamp=receiver_timestamp,
                    idx=len(receiver_events) + idx,
                )
            )
        receiver_events.sort(key=lambda e: float(e.get("timestamp") or 0.0))
        write_jsonl(output_dir / sender_path.name, receiver_events)
        reports.append({
            "trace": sender_path.name,
            "sender_events": len(sender_events),
            "receiver_events": len(receiver_events),
            "payload_receiver_reads": len(payload),
            "background_receiver_events": bg_count,
            "decoy_receiver_events": decoy_events_per_trace,
        })

    return {
        "status": "complete",
        "evidence_type": "synthetic_receiver_policy",
        "claim_status": "simulation_sensitivity_only",
        "observed_receiver_telemetry": False,
        "sender_dir": str(sender_dir),
        "benign_background_dir": str(benign_dir),
        "receiver_dir": str(output_dir),
        "session_manifest_dir": str(session_manifest_dir),
        "seed": seed,
        "lag_min_seconds": lag_min_seconds,
        "lag_max_seconds": lag_max_seconds,
        "background_fraction": background_fraction,
        "payload_policy": "protocol_v2_session_slots",
        "decoy_dir": str(decoy_dir) if decoy_dir else None,
        "decoy_events_per_trace": decoy_events_per_trace,
        "num_receiver_traces": len(reports),
        "traces": reports[:200],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sender-dir", type=Path, required=True)
    parser.add_argument("--benign-dir", type=Path, required=True)
    parser.add_argument("--session-manifest-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--lag-min-seconds", type=int, default=600)
    parser.add_argument("--lag-max-seconds", type=int, default=86400)
    parser.add_argument("--background-fraction", type=float, default=1.0)
    parser.add_argument("--decoy-dir", type=Path)
    parser.add_argument("--decoy-events-per-trace", type=int, default=0)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    report = materialize(
        sender_dir=args.sender_dir,
        benign_dir=args.benign_dir,
        session_manifest_dir=args.session_manifest_dir,
        output_dir=args.output_dir,
        seed=args.seed,
        lag_min_seconds=args.lag_min_seconds,
        lag_max_seconds=args.lag_max_seconds,
        background_fraction=args.background_fraction,
        decoy_dir=args.decoy_dir,
        decoy_events_per_trace=args.decoy_events_per_trace,
        overwrite=args.overwrite,
    )
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
