#!/usr/bin/env python3
"""Materialize receiver-side event logs for sender/covert traces.

Older DeployStega generation wrote receiver JSONL files as decode summaries only.
That is enough to check reliability, but not enough to evaluate a pairwise
sender/receiver adversary. This script turns each sender trace into a matched
receiver event trace by adding realistic background browsing plus receiver reads
of the sender's payload-bearing artifacts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from pathlib import Path
from typing import Any, Literal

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


PayloadPolicy = Literal["auto", "payload_markers", "semantic", "write_like", "all"]


def has_payload_marker(event: Event) -> bool:
    return event.get("payload_chunk_index") is not None or event.get("payload_bits") is not None


def payload_events(events: list[Event], *, policy: PayloadPolicy) -> list[Event]:
    marked = [ev for ev in events if has_payload_marker(ev)]
    if policy in {"auto", "payload_markers"} and marked:
        return marked
    if policy == "payload_markers":
        return []

    semantic_events = [
        ev for ev in events
        if str(ev.get("semantic_text") or ev.get("semantic_content") or "").strip()
    ]
    if policy in {"auto", "semantic"} and semantic_events:
        return semantic_events
    if policy == "semantic":
        return []

    write_like = [
        ev for ev in events
        if str(ev.get("action_type") or ev.get("action") or "").lower() in {"edit", "comment", "review", "create"}
    ]
    if policy in {"auto", "write_like"} and write_like:
        return write_like
    if policy == "write_like":
        return []
    return events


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
    event["paired_sender_timestamp"] = sender_event.get("timestamp")
    event["paired_sender_action_type"] = sender_event.get("action_type") or sender_event.get("action")
    return event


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
            if artifact_key(ev) and not has_payload_marker(ev)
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
    output_dir: Path,
    seed: int,
    lag_min_seconds: int,
    lag_max_seconds: int,
    background_fraction: float,
    payload_policy: PayloadPolicy,
    decoy_dir: Path | None,
    decoy_events_per_trace: int,
) -> dict[str, Any]:
    sender_paths = sorted(sender_dir.glob("*.jsonl"))
    benign_templates = sorted(benign_dir.glob("*.jsonl"))
    decoy_pool = collect_decoy_events(decoy_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    reports = []
    for sender_path in sender_paths:
        sender_events = load_jsonl_events(sender_path)
        if not sender_events:
            continue
        rng = trace_rng(seed, sender_path.stem)
        payload = payload_events(sender_events, policy=payload_policy)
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
        for idx, sender_event in enumerate(payload):
            st = float(sender_event.get("timestamp") or 0.0)
            lag = rng.randint(lag_min_seconds, lag_max_seconds)
            receiver_events.append(receiver_read_event(sender_event, timestamp=st + lag, idx=len(receiver_events) + idx))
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
        "sender_dir": str(sender_dir),
        "benign_background_dir": str(benign_dir),
        "receiver_dir": str(output_dir),
        "seed": seed,
        "lag_min_seconds": lag_min_seconds,
        "lag_max_seconds": lag_max_seconds,
        "background_fraction": background_fraction,
        "payload_policy": payload_policy,
        "decoy_dir": str(decoy_dir) if decoy_dir else None,
        "decoy_events_per_trace": decoy_events_per_trace,
        "num_receiver_traces": len(reports),
        "traces": reports[:200],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sender-dir", type=Path, required=True)
    parser.add_argument("--benign-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--lag-min-seconds", type=int, default=600)
    parser.add_argument("--lag-max-seconds", type=int, default=86400)
    parser.add_argument("--background-fraction", type=float, default=1.0)
    parser.add_argument("--payload-policy", choices=("auto", "payload_markers", "semantic", "write_like", "all"), default="auto")
    parser.add_argument("--decoy-dir", type=Path)
    parser.add_argument("--decoy-events-per-trace", type=int, default=0)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    report = materialize(
        sender_dir=args.sender_dir,
        benign_dir=args.benign_dir,
        output_dir=args.output_dir,
        seed=args.seed,
        lag_min_seconds=args.lag_min_seconds,
        lag_max_seconds=args.lag_max_seconds,
        background_fraction=args.background_fraction,
        payload_policy=args.payload_policy,
        decoy_dir=args.decoy_dir,
        decoy_events_per_trace=args.decoy_events_per_trace,
    )
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
