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
from typing import Any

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


def payload_events(events: list[Event]) -> list[Event]:
    semantic_events = [
        ev for ev in events
        if str(ev.get("semantic_text") or ev.get("semantic_content") or "").strip()
    ]
    if semantic_events:
        return semantic_events
    write_like = [
        ev for ev in events
        if str(ev.get("action_type") or ev.get("action") or "").lower() in {"edit", "comment", "review", "create"}
    ]
    return write_like or events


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


def background_events(benign_templates: list[Path], *, rng: random.Random, target_count: int) -> list[Event]:
    if not benign_templates or target_count <= 0:
        return []
    template = rng.choice(benign_templates)
    rows = load_jsonl_events(template)
    if not rows:
        return []
    rows = rows[:target_count]
    out: list[Event] = []
    for idx, row in enumerate(rows):
        ev = dict(row)
        ev["role"] = "receiver"
        ev["epoch"] = idx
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
) -> dict[str, Any]:
    sender_paths = sorted(sender_dir.glob("*.jsonl"))
    benign_templates = sorted(benign_dir.glob("*.jsonl"))
    output_dir.mkdir(parents=True, exist_ok=True)

    reports = []
    for sender_path in sender_paths:
        sender_events = load_jsonl_events(sender_path)
        if not sender_events:
            continue
        rng = trace_rng(seed, sender_path.stem)
        payload = payload_events(sender_events)
        bg_count = int(round(len(sender_events) * max(background_fraction, 0.0)))
        receiver_events = background_events(benign_templates, rng=rng, target_count=bg_count)
        for idx, sender_event in enumerate(payload):
            st = float(sender_event.get("timestamp") or 0.0)
            lag = rng.randint(lag_min_seconds, lag_max_seconds)
            receiver_events.append(receiver_read_event(sender_event, timestamp=st + lag, idx=bg_count + idx))
        receiver_events.sort(key=lambda e: float(e.get("timestamp") or 0.0))
        write_jsonl(output_dir / sender_path.name, receiver_events)
        reports.append({
            "trace": sender_path.name,
            "sender_events": len(sender_events),
            "receiver_events": len(receiver_events),
            "payload_receiver_reads": len(payload),
            "background_receiver_events": bg_count,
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
        "payload_policy": "all events with semantic_text/semantic_content; fallback to write-like actions; fallback to all events",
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
    )
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
