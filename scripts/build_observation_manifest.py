#!/usr/bin/env python3
"""Bind authorized, test-owned receiver telemetry to an immutable manifest."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(PROJECT_ROOT))

from pairwise_coupling_detector import PairwiseEvaluationError, _directory_digest  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sender-dir", type=Path, required=True)
    parser.add_argument("--receiver-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--owner", required=True, help="owner of every test identity/account")
    parser.add_argument("--authorization-basis", required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--collector", required=True)
    parser.add_argument("--collector-version", required=True)
    parser.add_argument("--collection-window", required=True)
    args = parser.parse_args()

    if args.output.exists():
        parser.error(f"refusing to overwrite existing manifest: {args.output}")
    try:
        sender_digest = _directory_digest(args.sender_dir)
        receiver_digest = _directory_digest(args.receiver_dir)
    except PairwiseEvaluationError as exc:
        parser.error(str(exc))

    manifest = {
        "schema_version": 1,
        "evidence_type": "observed_test_owned",
        "test_owned_assertion": True,
        "authorization": {
            "owner": args.owner,
            "basis": args.authorization_basis,
            "scope": args.scope,
        },
        "collection_protocol": {
            "collector": args.collector,
            "version": args.collector_version,
            "collection_window": args.collection_window,
        },
        "sender_dir": str(args.sender_dir.resolve()),
        "receiver_dir": str(args.receiver_dir.resolve()),
        "sender_dir_sha256": sender_digest,
        "receiver_dir_sha256": receiver_digest,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
