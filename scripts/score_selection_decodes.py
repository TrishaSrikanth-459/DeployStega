#!/usr/bin/env python3
"""Batch-decode receiver observations and score against sender-private hashes.

The expected hashes are used only after each independent decoder call returns.
They are never passed into the decoder or session state.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(SCRIPTS_DIR))

from decode_selection_trace import decode_observation_trace  # noqa: E402
from routing.semantic.selection_encoder import (  # noqa: E402
    SelectionProtocolError,
    read_session_manifest,
)


def score_decodes(
    *,
    codebook_dir: Path,
    observation_dir: Path,
    session_manifest_dir: Path,
    expectations_path: Path,
    channel_key: str,
) -> Dict[str, Any]:
    expectations_value = json.loads(expectations_path.read_text(encoding="utf-8"))
    expectations = {
        str(record["trace"]): record
        for record in expectations_value.get("expectations", [])
    }
    if not expectations:
        raise SelectionProtocolError("sender-private expectation file contains no records")

    records: List[Dict[str, Any]] = []
    for trace_name, expected in sorted(expectations.items()):
        stem = Path(trace_name).stem
        observation_path = observation_dir / trace_name
        session_path = session_manifest_dir / f"{stem}.session.json"
        session, contexts = read_session_manifest(session_path)
        record: Dict[str, Any] = {
            "pair_id": stem,
            "message_id": session.message_id,
            "payload_sha256": expected["payload_sha256"],
            "useful_payload_bits": int(expected["payload_bytes"]) * 8,
            "payload_slots": len(contexts),
            "decode_success": False,
            "error": None,
        }
        try:
            payload = decode_observation_trace(
                codebook_dir=codebook_dir,
                observation_trace=observation_path,
                session_manifest=session_path,
                channel_key=channel_key,
            )
            observed_hash = hashlib.sha256(payload).hexdigest()
            record["observed_payload_sha256"] = observed_hash
            record["decode_success"] = observed_hash == expected["payload_sha256"]
            if not record["decode_success"]:
                record["error"] = "decoded payload hash does not match sender-private expectation"
        except (OSError, SelectionProtocolError) as exc:
            record["error"] = str(exc)
        records.append(record)

    successful = sum(record["decode_success"] is True for record in records)
    return {
        "schema_version": 1,
        "decoder": "scripts/decode_selection_trace.py",
        "receiver_observation_dir": str(observation_dir.resolve()),
        "total": len(records),
        "successful": successful,
        "decode_success_rate": successful / len(records),
        "records": records,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codebook-dir", type=Path, required=True)
    parser.add_argument("--observation-dir", type=Path, required=True)
    parser.add_argument("--session-manifest-dir", type=Path, required=True)
    parser.add_argument("--expectations", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--channel-key-env", default="DEPLOYSTEGA_CHANNEL_KEY")
    args = parser.parse_args()

    channel_key = os.getenv(args.channel_key_env, "")
    if not channel_key:
        parser.error(f"environment variable {args.channel_key_env!r} is required")
    result = score_decodes(
        codebook_dir=args.codebook_dir,
        observation_dir=args.observation_dir,
        session_manifest_dir=args.session_manifest_dir,
        expectations_path=args.expectations,
        channel_key=channel_key,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: result[key] for key in ("total", "successful", "decode_success_rate")}, indent=2))


if __name__ == "__main__":
    main()
