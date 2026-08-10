#!/usr/bin/env python3
"""Decode one receiver-observation trace under selection protocol version 2.

The observation file must contain exactly one receiver-observed event per
scheduled slot, in schedule order.  It may contain view events; each event must
refer to the artifact identified in the public session manifest.  No encoder
metadata or original replaced body is read.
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
sys.path.insert(0, str(PROJECT_ROOT))

from routing.semantic.selection_encoder import (  # noqa: E402
    SelectionDecoder,
    SelectionDecodeError,
    SelectionProtocolError,
    event_text,
    load_codebooks_from_traces,
    observation_matches_context,
    read_session_manifest,
)


def _load_observations(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SelectionDecodeError(f"invalid JSON in {path}:{line_number}: {exc}") from exc
            if not isinstance(value, dict):
                raise SelectionDecodeError(f"expected object in {path}:{line_number}")
            rows.append(value)
    return rows


def decode_observation_trace(
    *,
    codebook_dir: Path,
    observation_trace: Path,
    session_manifest: Path,
    channel_key: str,
) -> bytes:
    session, contexts = read_session_manifest(session_manifest)
    artifact_classes = tuple(sorted({context.artifact_class for context in contexts}))
    codebooks = load_codebooks_from_traces(
        codebook_dir,
        artifact_classes=artifact_classes,
    )
    observations = _load_observations(observation_trace)
    if len(observations) != len(contexts):
        raise SelectionDecodeError(
            f"observation count {len(observations)} does not match scheduled slots {len(contexts)}"
        )

    bodies: List[str] = []
    for position, (observation, context) in enumerate(zip(observations, contexts)):
        if not observation_matches_context(observation, context):
            raise SelectionDecodeError(
                f"observation {position} does not match scheduled artifact for slot {context.sequence}"
            )
        body = event_text(observation)
        if not body:
            raise SelectionDecodeError(f"observation {position} contains no semantic text")
        bodies.append(body)

    decoder = SelectionDecoder(codebooks, channel_key=channel_key)
    return decoder.decode_bytes(bodies, contexts=contexts, session=session)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codebook-dir", type=Path, required=True)
    parser.add_argument("--observation-trace", type=Path, required=True)
    parser.add_argument("--session-manifest", type=Path, required=True)
    parser.add_argument("--channel-key-env", default="DEPLOYSTEGA_CHANNEL_KEY")
    parser.add_argument("--output", type=Path, help="optional decoded payload output")
    args = parser.parse_args()

    channel_key = os.getenv(args.channel_key_env, "")
    if not channel_key:
        parser.error(f"environment variable {args.channel_key_env!r} is required")

    try:
        payload = decode_observation_trace(
            codebook_dir=args.codebook_dir,
            observation_trace=args.observation_trace,
            session_manifest=args.session_manifest,
            channel_key=channel_key,
        )
    except SelectionProtocolError as exc:
        parser.exit(2, f"decode failed: {exc}\n")

    result = {
        "status": "decoded",
        "payload_bytes": len(payload),
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
    }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(payload)
        result["output"] = str(args.output)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
