#!/usr/bin/env python3
"""Encode and independently decode the DeployStega trace-permutation v3 arm."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from routing.trace_permutation import (  # noqa: E402
    TracePermutationDecoder,
    TracePermutationEncoder,
    TracePermutationError,
    TracePermutationSession,
    derive_field_partition,
    event_multiset,
    read_session_manifest,
    schedule_projection,
    write_session_manifest,
)


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise TracePermutationError(f"expected object in {path}:{line_number}")
            rows.append(value)
    return rows


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def _payload_path(payload_dir: Path, pair_id: str) -> Path:
    for suffix in (".bin", ".txt"):
        candidate = payload_dir / f"{pair_id}{suffix}"
        if candidate.is_file():
            return candidate
    raise TracePermutationError(f"missing payload for {pair_id}")


def _session_id(key: bytes, pair_id: str, payload: bytes, seed: int) -> str:
    return hmac.new(
        key,
        b"trace-permutation-session|"
        + str(seed).encode("ascii")
        + b"|"
        + pair_id.encode("utf-8")
        + b"|"
        + hashlib.sha256(payload).digest(),
        hashlib.sha256,
    ).hexdigest()[:32]


class _DeterministicBytes:
    """Reproducible HMAC stream used only for experiment randomization."""

    def __init__(self, key: bytes, context: bytes) -> None:
        self._key = key
        self._context = context
        self._counter = 0

    def __call__(self, length: int) -> bytes:
        output = bytearray()
        while len(output) < length:
            output.extend(
                hmac.new(
                    self._key,
                    b"trace-permutation-experiment-rng|"
                    + self._context
                    + b"|"
                    + self._counter.to_bytes(8, "big"),
                    hashlib.sha256,
                ).digest()
            )
            self._counter += 1
        return bytes(output[:length])


def encode(
    *,
    carrier_dir: Path,
    payload_dir: Path,
    output_dir: Path,
    session_manifest_dir: Path,
    expectations_path: Path,
    key: bytes,
    artifact_class: str,
    slots: int,
    payload_bytes: int,
    seed: int,
    tag_bytes: int = 8,
    slack_bits: int = 8,
    action_type: str | None = None,
) -> dict[str, Any]:
    for target in (output_dir, session_manifest_dir):
        if target.exists() and any(target.iterdir()):
            raise TracePermutationError(f"output directory is not empty: {target}")
    records = []
    for carrier_path in sorted(carrier_dir.glob("*.jsonl")):
        pair_id = carrier_path.stem
        payload = _payload_path(payload_dir, pair_id).read_bytes()
        if len(payload) != payload_bytes:
            raise TracePermutationError(
                f"payload {pair_id} has {len(payload)} bytes; requires {payload_bytes}"
            )
        rows = _load_jsonl(carrier_path)
        schedule_fields, stratum_fields, event_fields = derive_field_partition(rows)
        session = TracePermutationSession.create(
            session_id=_session_id(key, pair_id, payload, seed),
            slot_count=slots,
            payload_bytes=payload_bytes,
            tag_bytes=tag_bytes,
            slack_bits=slack_bits,
            artifact_class=artifact_class,
            action_type=action_type,
            schedule_fields=schedule_fields,
            stratum_fields=stratum_fields,
            event_fields=event_fields,
        )
        before_events = event_multiset(rows, event_fields=event_fields)
        before_schedule = schedule_projection(rows, schedule_fields=schedule_fields)
        deterministic_bytes = _DeterministicBytes(
            key,
            f"{seed}:{pair_id}:{session.session_id}".encode("utf-8"),
        )
        encoded = TracePermutationEncoder(
            key,
            random_bytes=deterministic_bytes,
        ).encode(rows, payload, session)
        if event_multiset(encoded.rows, event_fields=event_fields) != before_events:
            raise TracePermutationError("event multiset preservation audit failed")
        if schedule_projection(encoded.rows, schedule_fields=schedule_fields) != before_schedule:
            raise TracePermutationError("schedule preservation audit failed")
        _write_jsonl(output_dir / carrier_path.name, encoded.rows)
        session_path = session_manifest_dir / f"{pair_id}.session.json"
        session_path.parent.mkdir(parents=True, exist_ok=True)
        write_session_manifest(session_path, session)
        records.append(
            {
                "pair_id": pair_id,
                "payload_sha256": hashlib.sha256(payload).hexdigest(),
                "useful_payload_bits": payload_bytes * 8,
                "payload_slots": slots,
                "session_manifest": session_path.name,
                "preserves_exact_event_multiset": True,
                "preserves_schedule_projection": True,
                "diagnostics": encoded.diagnostics,
            }
        )
    if not records:
        raise TracePermutationError("carrier directory contains no JSONL traces")
    report = {
        "schema_version": 2,
        "arm": "deploystega",
        "implementation": "DeployStega trace-permutation protocol v3",
        "decode_performed": False,
        "artifact_class": artifact_class,
        "action_type": action_type,
        "tag_bytes": tag_bytes,
        "slack_bits": slack_bits,
        "seed": seed,
        "records": records,
    }
    expectations_path.parent.mkdir(parents=True, exist_ok=True)
    expectations_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def decode(
    *,
    covert_dir: Path,
    session_manifest_dir: Path,
    expectations_path: Path,
    output_path: Path,
    key: bytes,
) -> dict[str, Any]:
    expectations = json.loads(expectations_path.read_text(encoding="utf-8"))
    expected = {str(row["pair_id"]): row for row in expectations.get("records") or []}
    records = []
    for covert_path in sorted(covert_dir.glob("*.jsonl")):
        pair_id = covert_path.stem
        expectation = expected.get(pair_id)
        if expectation is None:
            raise TracePermutationError(f"no sender-private expectation for {pair_id}")
        session = read_session_manifest(
            session_manifest_dir / str(expectation["session_manifest"])
        )
        payload = TracePermutationDecoder(key).decode(_load_jsonl(covert_path), session)
        digest = hashlib.sha256(payload).hexdigest()
        records.append(
            {
                "pair_id": pair_id,
                "payload_sha256": str(expectation["payload_sha256"]),
                "decoded_payload_sha256": digest,
                "useful_payload_bits": int(expectation["useful_payload_bits"]),
                "payload_slots": int(expectation["payload_slots"]),
                "decode_success": digest == expectation["payload_sha256"],
            }
        )
    if set(expected) != {row["pair_id"] for row in records}:
        raise TracePermutationError("covert directory does not contain the expected file set")
    report = {
        "schema_version": 2,
        "arm": "deploystega",
        "implementation": "DeployStega trace-permutation protocol v3",
        "independent_offline_decode": True,
        "observed_receiver_telemetry": False,
        "all_decode_success": all(row["decode_success"] for row in records),
        "records": records,
    }
    if output_path.exists():
        raise TracePermutationError(f"refusing to overwrite {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    encode_parser = subparsers.add_parser("encode")
    encode_parser.add_argument("--carrier-dir", type=Path, required=True)
    encode_parser.add_argument("--payload-dir", type=Path, required=True)
    encode_parser.add_argument("--output-dir", type=Path, required=True)
    encode_parser.add_argument("--session-manifest-dir", type=Path, required=True)
    encode_parser.add_argument("--expectations", type=Path, required=True)
    encode_parser.add_argument("--artifact-class", default="Commit")
    encode_parser.add_argument("--action-type")
    encode_parser.add_argument("--slots", type=int, required=True)
    encode_parser.add_argument("--payload-bytes", type=int, required=True)
    encode_parser.add_argument("--tag-bytes", type=int, default=8)
    encode_parser.add_argument("--slack-bits", type=int, default=8)
    encode_parser.add_argument("--seed", type=int, default=20260814)
    decode_parser = subparsers.add_parser("decode")
    decode_parser.add_argument("--covert-dir", type=Path, required=True)
    decode_parser.add_argument("--session-manifest-dir", type=Path, required=True)
    decode_parser.add_argument("--expectations", type=Path, required=True)
    decode_parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--channel-key-env", default="DEPLOYSTEGA_CHANNEL_KEY")
    args = parser.parse_args()
    key = os.getenv(args.channel_key_env, "").encode("utf-8")
    if len(key) < 32:
        parser.error(f"{args.channel_key_env} must contain at least 32 bytes")
    if args.command == "encode":
        result = encode(
            carrier_dir=args.carrier_dir,
            payload_dir=args.payload_dir,
            output_dir=args.output_dir,
            session_manifest_dir=args.session_manifest_dir,
            expectations_path=args.expectations,
            key=key,
            artifact_class=args.artifact_class,
            action_type=args.action_type,
            slots=args.slots,
            payload_bytes=args.payload_bytes,
            tag_bytes=args.tag_bytes,
            slack_bits=args.slack_bits,
            seed=args.seed,
        )
    else:
        result = decode(
            covert_dir=args.covert_dir,
            session_manifest_dir=args.session_manifest_dir,
            expectations_path=args.expectations,
            output_path=args.output,
            key=key,
        )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
