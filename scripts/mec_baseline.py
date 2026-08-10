#!/usr/bin/env python3
"""Encode or independently decode a fit-codebook FIMEC baseline arm.

This wrapper uses the upstream ``mec`` reference implementation pinned in
``requirements-mec.txt``. The ciphertext marginal is uniform encrypted bytes;
the cover marginal is a fixed-length autoregressive sequence of fit-only
codebook choices with artifact-class-conditioned empirical probabilities.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import random
from collections import defaultdict
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

try:
    from mec import FIMEC
except ImportError:  # pragma: no cover - exercised only without optional dependency
    FIMEC = None

try:
    from routing.semantic.selection_encoder import PAYLOAD_ACTION_TYPES, event_text, set_event_text
except ImportError:  # pragma: no cover
    from selection_encoder import PAYLOAD_ACTION_TYPES, event_text, set_event_text


MEC_UPSTREAM_REVISION = "e56ad6619498914fe289d91516febb1fa3be050f"


class UniformBytes:
    def __init__(self, length: int):
        if length < 1:
            raise ValueError("ciphertext length must be positive")
        self.component_distributions = [np.ones(256, dtype=float) / 256.0 for _ in range(length)]
        self._log_likelihood = length * math_log(1.0 / 256.0)

    def evaluate(self, value: list[int]) -> float:
        if len(value) != len(self.component_distributions) or any(item < 0 or item > 255 for item in value):
            return float("-inf")
        return self._log_likelihood

    def sample(self) -> tuple[list[int], float]:
        return np.random.randint(0, 256, size=len(self.component_distributions)).tolist(), self._log_likelihood


class CodebookSequenceMarginal:
    def __init__(self, slots: Sequence[tuple[str, list[dict[str, Any]]]]):
        if not slots or any(not candidates for _artifact, candidates in slots):
            raise ValueError("every MEC slot requires at least one codebook candidate")
        self.slots = list(slots)
        self.branching_factor = max(len(candidates) for _artifact, candidates in self.slots)
        self._probabilities = []
        for _artifact, candidates in self.slots:
            weights = np.asarray([max(1, int(row.get("fit_frequency") or 1)) for row in candidates], dtype=float)
            self._probabilities.append(weights / weights.sum())

    def conditional(self, prefix: list[int]) -> np.ndarray:
        if len(prefix) >= len(self.slots):
            raise ValueError("MEC cover prefix is already terminal")
        return self._probabilities[len(prefix)]

    def is_terminal(self, prefix: list[int]) -> bool:
        if len(prefix) > len(self.slots):
            raise ValueError("MEC cover prefix is too long")
        return len(prefix) == len(self.slots)

    def evaluate(self, value: list[int]) -> float:
        if len(value) != len(self.slots):
            return float("-inf")
        total = 0.0
        for index, candidate_index in enumerate(value):
            probabilities = self._probabilities[index]
            if candidate_index < 0 or candidate_index >= len(probabilities):
                return float("-inf")
            total += math_log(float(probabilities[candidate_index]))
        return total

    def sample(self) -> tuple[list[int], float]:
        value = [
            int(np.random.choice(len(probabilities), p=probabilities))
            for probabilities in self._probabilities
        ]
        return value, self.evaluate(value)

    def texts(self, value: Sequence[int]) -> list[str]:
        return [
            str(self.slots[index][1][candidate_index]["semantic_text"])
            for index, candidate_index in enumerate(value)
        ]

    def indices(self, texts: Sequence[str]) -> list[int]:
        output = []
        for index, text in enumerate(texts):
            candidates = self.slots[index][1]
            matches = [candidate_index for candidate_index, row in enumerate(candidates) if row["semantic_text"] == text]
            if len(matches) != 1:
                raise ValueError(f"MEC slot {index} text does not identify exactly one candidate")
            output.append(matches[0])
        return output


def math_log(value: float) -> float:
    return float(np.log(value))


def _require_mec() -> None:
    if FIMEC is None:
        raise RuntimeError(
            "the pinned MEC dependency is not installed; run "
            "python -m pip install -r requirements-mec.txt"
        )


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line_number, line in enumerate(handle, start=1):
            if line.strip():
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError(f"expected object in {path}:{line_number}")
                rows.append(value)
    return rows


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def load_codebook(path: Path) -> dict[str, list[dict[str, Any]]]:
    pools: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen: dict[str, set[str]] = defaultdict(set)
    for row in _load_jsonl(path):
        artifact = str(row.get("artifact_class") or "")
        text = str(row.get("semantic_text") or "")
        digest = str(row.get("text_sha256") or hashlib.sha256(text.encode("utf-8")).hexdigest())
        if artifact and text and digest not in seen[artifact]:
            seen[artifact].add(digest)
            pools[artifact].append({**row, "text_sha256": digest})
    for artifact in pools:
        pools[artifact].sort(key=lambda row: row["text_sha256"])
    if not pools:
        raise ValueError("codebook contains no usable candidates")
    return dict(pools)


def _slot_indices(
    rows: Sequence[Mapping[str, Any]],
    *,
    slots: int,
    artifact_class: str | None = None,
) -> list[int]:
    indices = [
        index
        for index, row in enumerate(rows)
        if str(row.get("action_type") or row.get("action") or "").lower() in PAYLOAD_ACTION_TYPES
        and event_text(row)
        and (
            artifact_class is None
            or str(row.get("artifact_class") or row.get("artifactClass") or "")
            == artifact_class
        )
    ]
    if len(indices) < slots:
        raise ValueError(f"carrier has {len(indices)} eligible content slots; requires {slots}")
    return indices[:slots]


def _cover_marginal(
    rows: Sequence[Mapping[str, Any]],
    slot_indices: Sequence[int],
    pools: Mapping[str, list[dict[str, Any]]],
) -> CodebookSequenceMarginal:
    slots = []
    for index in slot_indices:
        artifact = str(rows[index].get("artifact_class") or rows[index].get("artifactClass") or "")
        candidates = pools.get(artifact)
        if not candidates:
            raise ValueError(f"codebook contains no candidates for artifact class {artifact!r}")
        slots.append((artifact, candidates))
    return CodebookSequenceMarginal(slots)


def _pad(key: bytes, pair_id: str, length: int) -> bytes:
    output = bytearray()
    counter = 0
    while len(output) < length:
        output.extend(hmac.new(key, f"mec:{pair_id}:{counter}".encode("utf-8"), hashlib.sha256).digest())
        counter += 1
    return bytes(output[:length])


def _cipher(payload: bytes, key: bytes, pair_id: str) -> list[int]:
    return [left ^ right for left, right in zip(payload, _pad(key, pair_id, len(payload)))]


def _plain(ciphertext: Sequence[int], key: bytes, pair_id: str) -> bytes:
    pad = _pad(key, pair_id, len(ciphertext))
    return bytes(int(left) ^ right for left, right in zip(ciphertext, pad))


def _trace_seed(seed: int, pair_id: str) -> int:
    return int(hashlib.sha256(f"{seed}:{pair_id}".encode("utf-8")).hexdigest()[:8], 16)


def _payload_path(payload_dir: Path, pair_id: str) -> Path:
    candidates = [payload_dir / f"{pair_id}.bin", payload_dir / f"{pair_id}.txt"]
    for path in candidates:
        if path.is_file():
            return path
    raise ValueError(f"missing payload for {pair_id}; expected .bin or .txt")


def encode(
    *,
    carrier_dir: Path,
    codebook_path: Path,
    payload_dir: Path,
    output_dir: Path,
    expectations_path: Path,
    key: bytes,
    slots: int,
    payload_bytes: int,
    seed: int,
    artifact_class: str | None = None,
) -> dict[str, Any]:
    _require_mec()
    if output_dir.exists() and any(output_dir.iterdir()):
        raise ValueError(f"output directory is not empty: {output_dir}")
    pools = load_codebook(codebook_path)
    records = []
    for carrier_path in sorted(carrier_dir.glob("*.jsonl")):
        pair_id = carrier_path.stem
        payload = _payload_path(payload_dir, pair_id).read_bytes()
        if len(payload) != payload_bytes:
            raise ValueError(f"payload {pair_id} has {len(payload)} bytes; requires exactly {payload_bytes}")
        rows = _load_jsonl(carrier_path)
        indices = _slot_indices(rows, slots=slots, artifact_class=artifact_class)
        cover = _cover_marginal(rows, indices, pools)
        ciphertext = _cipher(payload, key, pair_id)
        np.random.seed(_trace_seed(seed, pair_id))
        coupling = FIMEC(UniformBytes(payload_bytes), cover)
        choices, _log_probability = coupling.sample_y_given_x(ciphertext)
        for event_index, text in zip(indices, cover.texts(choices)):
            set_event_text(rows[event_index], text)
        _write_jsonl(output_dir / carrier_path.name, rows)
        records.append({
            "pair_id": pair_id,
            "payload_sha256": hashlib.sha256(payload).hexdigest(),
            "useful_payload_bits": payload_bytes * 8,
            "payload_slots": slots,
        })
    if not records:
        raise ValueError("carrier directory contains no JSONL traces")
    report = {
        "schema_version": 1,
        "arm": "mec",
        "implementation": "FIMEC",
        "upstream_revision": MEC_UPSTREAM_REVISION,
        "decode_performed": False,
        "seed": seed,
        "artifact_class": artifact_class,
        "records": records,
    }
    expectations_path.parent.mkdir(parents=True, exist_ok=True)
    expectations_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def decode(
    *,
    covert_dir: Path,
    codebook_path: Path,
    expectations_path: Path,
    output_path: Path,
    key: bytes,
    seed: int,
) -> dict[str, Any]:
    _require_mec()
    expectations = json.loads(expectations_path.read_text(encoding="utf-8"))
    expected = {str(row["pair_id"]): row for row in expectations.get("records") or []}
    pools = load_codebook(codebook_path)
    records = []
    for covert_path in sorted(covert_dir.glob("*.jsonl")):
        pair_id = covert_path.stem
        if pair_id not in expected:
            raise ValueError(f"no sender-private expectation for {pair_id}")
        expectation = expected[pair_id]
        slots = int(expectation["payload_slots"])
        payload_bytes = int(expectation["useful_payload_bits"]) // 8
        rows = _load_jsonl(covert_path)
        indices = _slot_indices(
            rows,
            slots=slots,
            artifact_class=(
                str(expectations["artifact_class"])
                if expectations.get("artifact_class")
                else None
            ),
        )
        cover = _cover_marginal(rows, indices, pools)
        observed_texts = [event_text(rows[index]) for index in indices]
        choices = cover.indices(observed_texts)
        np.random.seed(_trace_seed(seed, pair_id))
        coupling = FIMEC(UniformBytes(payload_bytes), cover)
        estimated_ciphertext, _log_probability = coupling.estimate_x_given_y(choices)
        payload = _plain(estimated_ciphertext, key, pair_id)
        digest = hashlib.sha256(payload).hexdigest()
        records.append({
            "pair_id": pair_id,
            "payload_sha256": str(expectation["payload_sha256"]),
            "decoded_payload_sha256": digest,
            "useful_payload_bits": int(expectation["useful_payload_bits"]),
            "payload_slots": slots,
            "decode_success": digest == expectation["payload_sha256"],
        })
    if set(expected) != {row["pair_id"] for row in records}:
        raise ValueError("covert directory does not contain the complete expected carrier set")
    report = {
        "schema_version": 1,
        "arm": "mec",
        "implementation": "FIMEC",
        "upstream_revision": MEC_UPSTREAM_REVISION,
        "independent_decode_command": True,
        "all_decode_success": all(row["decode_success"] for row in records),
        "records": records,
    }
    if output_path.exists():
        raise ValueError(f"refusing to overwrite existing payload manifest: {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    encode_parser = subparsers.add_parser("encode")
    encode_parser.add_argument("--carrier-dir", type=Path, required=True)
    encode_parser.add_argument("--codebook", type=Path, required=True)
    encode_parser.add_argument("--payload-dir", type=Path, required=True)
    encode_parser.add_argument("--output-dir", type=Path, required=True)
    encode_parser.add_argument("--expectations", type=Path, required=True)
    encode_parser.add_argument("--slots", type=int, required=True)
    encode_parser.add_argument("--payload-bytes", type=int, required=True)
    encode_parser.add_argument("--seed", type=int, default=42)
    encode_parser.add_argument("--artifact-class")
    decode_parser = subparsers.add_parser("decode")
    decode_parser.add_argument("--covert-dir", type=Path, required=True)
    decode_parser.add_argument("--codebook", type=Path, required=True)
    decode_parser.add_argument("--expectations", type=Path, required=True)
    decode_parser.add_argument("--output", type=Path, required=True)
    decode_parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--channel-key-env", default="DEPLOYSTEGA_MEC_KEY")
    args = parser.parse_args()
    key = os.getenv(args.channel_key_env, "").encode("utf-8")
    if len(key) < 32:
        parser.error(f"{args.channel_key_env} must contain at least 32 bytes")
    if args.command == "encode":
        result = encode(
            carrier_dir=args.carrier_dir,
            codebook_path=args.codebook,
            payload_dir=args.payload_dir,
            output_dir=args.output_dir,
            expectations_path=args.expectations,
            key=key,
            slots=args.slots,
            payload_bytes=args.payload_bytes,
            seed=args.seed,
            artifact_class=args.artifact_class,
        )
    else:
        result = decode(
            covert_dir=args.covert_dir,
            codebook_path=args.codebook,
            expectations_path=args.expectations,
            output_path=args.output,
            key=key,
            seed=args.seed,
        )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
