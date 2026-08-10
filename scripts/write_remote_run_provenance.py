#!/usr/bin/env python3
"""Write a byte-level provenance manifest for a remote result directory."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
from datetime import datetime, timezone
from pathlib import Path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--result-root", type=Path, required=True)
    parser.add_argument("--audit-report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--semantic-lm-revision", required=True)
    parser.add_argument("--semantic-embedding-revision", required=True)
    args = parser.parse_args()

    project_root = Path(__file__).resolve().parent.parent
    files = [
        {
            "path": str(path.relative_to(args.result_root)),
            "size_bytes": path.stat().st_size,
            "sha256": sha256_file(path),
        }
        for path in sorted(args.result_root.rglob("*"))
        if path.is_file() and path.resolve() != args.output.resolve()
    ]
    manifest = {
        "schema_version": 1,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "analysis_mode": args.mode,
        "source_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=project_root, text=True
        ).strip(),
        "runner": {
            "github_run_id": os.environ.get("GITHUB_RUN_ID"),
            "github_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
            "github_workflow_ref": os.environ.get("GITHUB_WORKFLOW_REF"),
            "runner_os": os.environ.get("RUNNER_OS"),
            "python": platform.python_version(),
            "platform": platform.platform(),
        },
        "semantic_model_revisions": {
            "lm": args.semantic_lm_revision,
            "embedding": args.semantic_embedding_revision,
        },
        "input_audit": {
            "path": str(args.audit_report),
            "sha256": sha256_file(args.audit_report),
        },
        "claim_restrictions": {
            "observed_receiver_telemetry": False,
            "permission_matched_legitimate_dyads": False,
            "historical_mode_is_headline_evidence": False,
        },
        "files": files,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
