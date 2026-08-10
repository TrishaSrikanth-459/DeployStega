from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def test_sender_and_receiver_commands_share_no_encoder_private_state(tmp_path):
    codebook_dir = tmp_path / "codebook_train"
    carrier_dir = tmp_path / "carrier_holdout"
    secrets_dir = tmp_path / "secrets"
    output_dir = tmp_path / "generated"
    secrets_dir.mkdir()
    (secrets_dir / "secret_case.txt").write_text("ok", encoding="utf-8")

    _write_jsonl(
        codebook_dir / "pool.jsonl",
        [
            {
                "artifact_class": "PullRequest",
                "action_type": "edit",
                "semantic_text": (
                    f"Candidate {index:04d}: update dependency constraints and document the "
                    "associated compatibility behavior for maintainers."
                ),
            }
            for index in range(256)
        ],
    )
    _write_jsonl(
        carrier_dir / "carrier.jsonl",
        [
            {
                "artifact_class": "PullRequest",
                "action_type": "edit",
                "identifier": ["test-owner", "test-repository", index],
                "url": f"https://example.invalid/test/repository/pull/{index}",
                "artifact_title": f"maintenance change {index}",
                "semantic_text": f"Original held-out carrier body {index}",
                "timestamp": 1_700_000_000 + index,
            }
            for index in range(40)
        ],
    )

    environment = os.environ.copy()
    environment["DEPLOYSTEGA_CHANNEL_KEY"] = "black-box-test-channel-key-at-least-16-bytes"
    subprocess.run(
        [
            sys.executable,
            str(PROJECT_ROOT / "scripts/generate_selection_traces.py"),
            "--codebook-dir",
            str(codebook_dir),
            "--carrier-dir",
            str(carrier_dir),
            "--secrets-dir",
            str(secrets_dir),
            "--output-dir",
            str(output_dir),
            "--channel-id",
            "black-box-test",
            "--num-traces",
            "1",
            "--allow-unvalidated-splits",
            "--max-secret-bytes",
            "8",
        ],
        cwd=PROJECT_ROOT,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )

    session_path = output_dir / "receiver_session_manifests/trace_000000.session.json"
    sender_path = output_dir / "sender/trace_000000.jsonl"
    session = json.loads(session_path.read_text(encoding="utf-8"))
    slots = session["slots"]
    sender_rows = [json.loads(line) for line in sender_path.read_text(encoding="utf-8").splitlines()]
    by_identifier = {
        json.dumps(row["identifier"], sort_keys=True, separators=(",", ":")): row
        for row in sender_rows
    }
    observations = []
    for slot in slots:
        row = dict(by_identifier[slot["artifact_id"]])
        row["role"] = "receiver"
        row["action_type"] = "view"
        observations.append(row)
    observation_path = tmp_path / "receiver_observations.jsonl"
    _write_jsonl(observation_path, observations)

    decoded_path = tmp_path / "decoded.bin"
    subprocess.run(
        [
            sys.executable,
            str(PROJECT_ROOT / "scripts/decode_selection_trace.py"),
            "--codebook-dir",
            str(codebook_dir),
            "--observation-trace",
            str(observation_path),
            "--session-manifest",
            str(session_path),
            "--output",
            str(decoded_path),
        ],
        cwd=PROJECT_ROOT,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )

    assert decoded_path.read_bytes() == b"ok"
