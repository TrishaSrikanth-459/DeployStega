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

from pairwise_coupling_detector import (  # noqa: E402
    PairwiseEvaluationError,
    _directory_digest,
    _directory_file_manifest,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sender-dir", type=Path, required=True)
    parser.add_argument("--receiver-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--owner", required=True, help="owner of every test identity/account")
    parser.add_argument("--authorization-basis", required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--approval-reference", required=True)
    parser.add_argument("--collector", required=True)
    parser.add_argument("--collector-version", required=True)
    parser.add_argument("--collector-sha256", required=True)
    parser.add_argument("--collection-window", required=True)
    parser.add_argument("--clock-source", required=True)
    parser.add_argument("--export-method", required=True)
    parser.add_argument("--attest-no-copied-sender-events", action="store_true")
    parser.add_argument("--attest-no-simulator-outputs", action="store_true")
    args = parser.parse_args()

    if args.output.exists():
        parser.error(f"refusing to overwrite existing manifest: {args.output}")
    try:
        if not args.attest_no_copied_sender_events or not args.attest_no_simulator_outputs:
            parser.error("both observed-telemetry attestations are required")
        sender_digest = _directory_digest(args.sender_dir)
        receiver_digest = _directory_digest(args.receiver_dir)
        sender_files = _directory_file_manifest(args.sender_dir)
        receiver_files = _directory_file_manifest(args.receiver_dir)
    except PairwiseEvaluationError as exc:
        parser.error(str(exc))

    manifest = {
        "schema_version": 2,
        "evidence_type": "observed_test_owned",
        "test_owned_assertion": True,
        "authorization": {
            "owner": args.owner,
            "basis": args.authorization_basis,
            "scope": args.scope,
            "approval_reference": args.approval_reference,
            "review_status": "approved",
        },
        "collection_protocol": {
            "collector": args.collector,
            "version": args.collector_version,
            "collector_sha256": args.collector_sha256,
            "collection_window": args.collection_window,
            "clock_source": args.clock_source,
            "export_method": args.export_method,
        },
        "attestation": {
            "test_owned_accounts_and_repositories": True,
            "no_copied_sender_events": True,
            "no_simulator_outputs": True,
        },
        "sender_dir": str(args.sender_dir.resolve()),
        "receiver_dir": str(args.receiver_dir.resolve()),
        "sender_dir_sha256": sender_digest,
        "receiver_dir_sha256": receiver_digest,
        "sender_files": sender_files,
        "receiver_files": receiver_files,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
