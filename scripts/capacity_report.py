#!/usr/bin/env python3
"""Summarize DeployStega payload capacity from released trace metadata.

The public benchmark intentionally does not release raw decoded secrets.  The
receiver-side metadata does include the decoded secret length and payload chunk
count, which is enough to report capacity without exposing secret text.
"""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path
from typing import Iterable, Sequence


def percentile(sorted_values: Sequence[float], q: float) -> float:
    """Return a simple linear-interpolated percentile for q in [0, 1]."""
    if not sorted_values:
        raise ValueError("cannot compute percentile of empty sequence")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = q * (len(sorted_values) - 1)
    low = int(pos)
    high = min(low + 1, len(sorted_values) - 1)
    frac = pos - low
    return float(sorted_values[low] * (1 - frac) + sorted_values[high] * frac)


def summary(values: Iterable[float]) -> dict:
    vals = sorted(float(v) for v in values)
    if not vals:
        return {"n": 0}
    return {
        "n": len(vals),
        "min": vals[0],
        "p25": percentile(vals, 0.25),
        "median": float(statistics.median(vals)),
        "mean": float(sum(vals) / len(vals)),
        "p75": percentile(vals, 0.75),
        "max": vals[-1],
    }


def read_first_json(path: Path) -> dict:
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for line in handle:
            if line.strip():
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    raise ValueError(f"{path} did not contain a JSON object")
                return obj
    raise ValueError(f"{path} is empty")


def count_jsonl_rows(path: Path) -> int:
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        return sum(1 for line in handle if line.strip())


def build_capacity_report(dataset_dir: Path) -> dict:
    receiver_dir = dataset_dir / "receiver_traces"
    covert_dir = dataset_dir / "covert_traces"
    if not receiver_dir.is_dir():
        raise FileNotFoundError(f"missing receiver metadata directory: {receiver_dir}")
    if not covert_dir.is_dir():
        raise FileNotFoundError(f"missing covert trace directory: {covert_dir}")

    records = []
    for path in sorted(receiver_dir.glob("*.jsonl")):
        meta = read_first_json(path)
        trace_id = str(meta.get("paired_covert_trace_id") or path.stem)
        decoded_secret_length = int(meta.get("decoded_secret_length") or 0)
        payload_chunks = int(meta.get("payload_chunks") or 0)
        covert_path = covert_dir / f"{trace_id}.jsonl"
        sender_events = count_jsonl_rows(covert_path) if covert_path.exists() else None
        bits = decoded_secret_length * 8
        records.append(
            {
                "trace_id": trace_id,
                "decoded_secret_bytes": decoded_secret_length,
                "payload_bits": bits,
                "payload_chunks": payload_chunks,
                "sender_events": sender_events,
                "bits_per_payload_chunk": bits / payload_chunks if payload_chunks else None,
                "bits_per_sender_event": bits / sender_events if sender_events else None,
                "verification_passed": bool(meta.get("verification_passed")),
            }
        )

    if not records:
        raise RuntimeError(f"no receiver metadata records found in {receiver_dir}")

    verified = [r for r in records if r["verification_passed"]]
    report = {
        "dataset_dir": str(dataset_dir),
        "num_records": len(records),
        "num_verified": len(verified),
        "verification_rate": len(verified) / len(records),
        "total_payload_bits": sum(r["payload_bits"] for r in verified),
        "total_payload_bytes": sum(r["decoded_secret_bytes"] for r in verified),
        "capacity": {
            "bits_per_trace": summary(r["payload_bits"] for r in verified),
            "bytes_per_trace": summary(r["decoded_secret_bytes"] for r in verified),
            "payload_chunks_per_trace": summary(r["payload_chunks"] for r in verified),
            "sender_events_per_trace": summary(
                r["sender_events"] for r in verified if r["sender_events"] is not None
            ),
            "bits_per_payload_chunk": summary(
                r["bits_per_payload_chunk"]
                for r in verified
                if r["bits_per_payload_chunk"] is not None
            ),
            "bits_per_sender_event": summary(
                r["bits_per_sender_event"]
                for r in verified
                if r["bits_per_sender_event"] is not None
            ),
        },
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset-dir",
        type=Path,
        default=Path("datasets/deploystega_bench_public_20260606"),
    )
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    report = build_capacity_report(args.dataset_dir)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
