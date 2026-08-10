#!/usr/bin/env python3
"""Encode or independently decode DeployStega and random-selection arms.

Both arms use protocol-v2 framing and the same fit-only real-text codebook.
The DeployStega arm retrieves semantic hard negatives; the random arm selects
a deterministic keyed random subset.  Decoding reads only the covert traces,
public session manifests, frozen codebook, and shared key.
"""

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

from routing.semantic.selection_encoder import (  # noqa: E402
    PAYLOAD_ACTION_TYPES,
    PublicSlotContext,
    SelectionDecoder,
    SelectionEncoder,
    SelectionProtocolError,
    SelectionSession,
    codebook_manifest_id,
    event_text,
    load_codebooks_from_traces,
    read_session_manifest,
    set_event_text,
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
                raise SelectionProtocolError(f"expected object in {path}:{line_number}")
            rows.append(value)
    return rows


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def _slot_indices(
    rows: Sequence[Mapping[str, Any]],
    *,
    artifact_class: str,
    slots: int,
) -> list[int]:
    indices = [
        index
        for index, row in enumerate(rows)
        if str(row.get("artifact_class") or row.get("artifactClass") or "")
        == artifact_class
        and str(row.get("action_type") or row.get("action") or "").lower()
        in PAYLOAD_ACTION_TYPES
        and event_text(row)
    ]
    if len(indices) < slots:
        raise SelectionProtocolError(
            f"carrier has {len(indices)} {artifact_class} content slots; requires {slots}"
        )
    return indices[:slots]


def _payload_path(payload_dir: Path, pair_id: str) -> Path:
    for suffix in (".bin", ".txt"):
        candidate = payload_dir / f"{pair_id}{suffix}"
        if candidate.is_file():
            return candidate
    raise SelectionProtocolError(f"missing payload for {pair_id}")


def _message_id(key: bytes, pair_id: str, payload: bytes) -> str:
    return hmac.new(
        key,
        b"selection-baseline-message|" + pair_id.encode("utf-8") + b"|" + payload,
        hashlib.sha256,
    ).hexdigest()[:32]


def _load_codebooks(
    codebook_dir: Path,
    *,
    artifact_class: str,
    min_body_chars: int,
    max_body_chars: int,
):
    return load_codebooks_from_traces(
        codebook_dir,
        artifact_classes=(artifact_class,),
        min_chars=min_body_chars,
        max_chars=max_body_chars,
        max_bodies_per_class=65536,
    )


def encode(
    *,
    arm: str,
    carrier_dir: Path,
    codebook_dir: Path,
    payload_dir: Path,
    output_dir: Path,
    session_manifest_dir: Path,
    expectations_path: Path,
    key: bytes,
    artifact_class: str,
    slots: int,
    payload_bytes: int,
    candidate_count: int,
    min_body_chars: int,
    max_body_chars: int,
) -> dict[str, Any]:
    if arm not in {"deploystega", "random_selection"}:
        raise SelectionProtocolError(f"unsupported selection arm: {arm}")
    for target in (output_dir, session_manifest_dir):
        if target.exists() and any(target.iterdir()):
            raise SelectionProtocolError(f"output directory is not empty: {target}")
    codebooks = _load_codebooks(
        codebook_dir,
        artifact_class=artifact_class,
        min_body_chars=min_body_chars,
        max_body_chars=max_body_chars,
    )
    manifest_id = codebook_manifest_id(codebooks)
    encoder = SelectionEncoder(codebooks, channel_key=key)
    retrieval_mode = "hard-negative" if arm == "deploystega" else "random"
    records = []
    for carrier_path in sorted(carrier_dir.glob("*.jsonl")):
        pair_id = carrier_path.stem
        payload = _payload_path(payload_dir, pair_id).read_bytes()
        if len(payload) != payload_bytes:
            raise SelectionProtocolError(
                f"payload {pair_id} has {len(payload)} bytes; requires {payload_bytes}"
            )
        rows = _load_jsonl(carrier_path)
        indices = _slot_indices(rows, artifact_class=artifact_class, slots=slots)
        contexts = [
            PublicSlotContext.from_event(rows[row_index], sequence=sequence)
            for sequence, row_index in enumerate(indices)
        ]
        session = SelectionSession(
            channel_id=f"capacity-{arm}",
            message_id=_message_id(key, pair_id, payload),
            codebook_id=manifest_id,
            retrieval_mode=retrieval_mode,
            candidate_count=candidate_count,
        )
        encoded = encoder.encode(payload, contexts=contexts, session=session)
        if len(encoded.chunks) != slots:
            raise SelectionProtocolError(
                f"declared slot budget {slots} differs from protocol use {len(encoded.chunks)}"
            )
        covert_rows = [dict(row) for row in rows]
        for chunk, row_index in zip(encoded.chunks, indices):
            set_event_text(covert_rows[row_index], chunk.body)
        _write_jsonl(output_dir / carrier_path.name, covert_rows)
        session_path = session_manifest_dir / f"{pair_id}.session.json"
        write_session_manifest(session_path, session=session, contexts=contexts)
        records.append(
            {
                "pair_id": pair_id,
                "payload_sha256": hashlib.sha256(payload).hexdigest(),
                "useful_payload_bits": payload_bytes * 8,
                "payload_slots": slots,
                "session_manifest": session_path.name,
            }
        )
    if not records:
        raise SelectionProtocolError("carrier directory contains no JSONL traces")
    report = {
        "schema_version": 1,
        "arm": arm,
        "implementation": "DeployStega protocol v2",
        "retrieval_mode": retrieval_mode,
        "candidate_count": candidate_count,
        "decode_performed": False,
        "artifact_class": artifact_class,
        "min_body_chars": min_body_chars,
        "max_body_chars": max_body_chars,
        "records": records,
    }
    expectations_path.parent.mkdir(parents=True, exist_ok=True)
    expectations_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def decode(
    *,
    covert_dir: Path,
    codebook_dir: Path,
    session_manifest_dir: Path,
    expectations_path: Path,
    output_path: Path,
    key: bytes,
) -> dict[str, Any]:
    expectations = json.loads(expectations_path.read_text(encoding="utf-8"))
    artifact_class = str(expectations["artifact_class"])
    codebooks = _load_codebooks(
        codebook_dir,
        artifact_class=artifact_class,
        min_body_chars=int(expectations["min_body_chars"]),
        max_body_chars=int(expectations["max_body_chars"]),
    )
    decoder = SelectionDecoder(codebooks, channel_key=key)
    expected = {str(row["pair_id"]): row for row in expectations.get("records") or []}
    records = []
    for covert_path in sorted(covert_dir.glob("*.jsonl")):
        pair_id = covert_path.stem
        expectation = expected.get(pair_id)
        if expectation is None:
            raise SelectionProtocolError(f"no sender-private expectation for {pair_id}")
        session, contexts = read_session_manifest(
            session_manifest_dir / str(expectation["session_manifest"])
        )
        rows = _load_jsonl(covert_path)
        indices = _slot_indices(
            rows,
            artifact_class=artifact_class,
            slots=int(expectation["payload_slots"]),
        )
        bodies = [event_text(rows[index]) for index in indices]
        payload = decoder.decode_bytes(bodies, contexts=contexts, session=session)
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
        raise SelectionProtocolError("covert directory does not contain the expected file set")
    report = {
        "schema_version": 1,
        "arm": expectations["arm"],
        "implementation": expectations["implementation"],
        "independent_offline_decode": True,
        "observed_receiver_telemetry": False,
        "all_decode_success": all(row["decode_success"] for row in records),
        "records": records,
    }
    if output_path.exists():
        raise SelectionProtocolError(f"refusing to overwrite {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    encode_parser = subparsers.add_parser("encode")
    encode_parser.add_argument("--arm", choices=("deploystega", "random_selection"), required=True)
    encode_parser.add_argument("--carrier-dir", type=Path, required=True)
    encode_parser.add_argument("--codebook-dir", type=Path, required=True)
    encode_parser.add_argument("--payload-dir", type=Path, required=True)
    encode_parser.add_argument("--output-dir", type=Path, required=True)
    encode_parser.add_argument("--session-manifest-dir", type=Path, required=True)
    encode_parser.add_argument("--expectations", type=Path, required=True)
    encode_parser.add_argument("--artifact-class", default="Commit")
    encode_parser.add_argument("--slots", type=int, required=True)
    encode_parser.add_argument("--payload-bytes", type=int, required=True)
    encode_parser.add_argument("--candidate-count", type=int, default=256)
    encode_parser.add_argument("--min-body-chars", type=int, default=1)
    encode_parser.add_argument("--max-body-chars", type=int, default=4000)
    decode_parser = subparsers.add_parser("decode")
    decode_parser.add_argument("--covert-dir", type=Path, required=True)
    decode_parser.add_argument("--codebook-dir", type=Path, required=True)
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
            arm=args.arm,
            carrier_dir=args.carrier_dir,
            codebook_dir=args.codebook_dir,
            payload_dir=args.payload_dir,
            output_dir=args.output_dir,
            session_manifest_dir=args.session_manifest_dir,
            expectations_path=args.expectations,
            key=key,
            artifact_class=args.artifact_class,
            slots=args.slots,
            payload_bytes=args.payload_bytes,
            candidate_count=args.candidate_count,
            min_body_chars=args.min_body_chars,
            max_body_chars=args.max_body_chars,
        )
    else:
        result = decode(
            covert_dir=args.covert_dir,
            codebook_dir=args.codebook_dir,
            session_manifest_dir=args.session_manifest_dir,
            expectations_path=args.expectations,
            output_path=args.output,
            key=key,
        )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
