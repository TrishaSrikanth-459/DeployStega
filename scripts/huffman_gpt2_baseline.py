#!/usr/bin/env python3
"""Capacity-matched Huffman-over-GPT-2 encoder with independent decoding."""

from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import torch
import torch.nn.functional as F

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.adversarial_evaluation import require_immutable_model_revision  # noqa: E402
from routing.semantic.selection_encoder import (  # noqa: E402
    PAYLOAD_ACTION_TYPES,
    event_text,
    set_event_text,
)


@dataclass
class HuffmanNode:
    token_position: int | None
    left: "HuffmanNode | None" = None
    right: "HuffmanNode | None" = None


def _huffman_tree(probabilities: Sequence[float]) -> tuple[HuffmanNode, dict[int, list[int]]]:
    heap: list[tuple[float, int, HuffmanNode]] = []
    serial = 0
    for position, probability in enumerate(probabilities):
        heapq.heappush(heap, (float(probability), serial, HuffmanNode(position)))
        serial += 1
    while len(heap) > 1:
        left_probability, _left_serial, left = heapq.heappop(heap)
        right_probability, _right_serial, right = heapq.heappop(heap)
        heapq.heappush(
            heap,
            (left_probability + right_probability, serial, HuffmanNode(None, left, right)),
        )
        serial += 1
    root = heap[0][2]
    codes: dict[int, list[int]] = {}

    def visit(node: HuffmanNode, prefix: list[int]) -> None:
        if node.token_position is not None:
            codes[node.token_position] = prefix or [0]
            return
        if node.left is None or node.right is None:
            raise ValueError("malformed Huffman tree")
        visit(node.left, [*prefix, 0])
        visit(node.right, [*prefix, 1])

    visit(root, [])
    return root, codes


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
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


def _stored_huffman_text(row: Mapping[str, Any]) -> str:
    """Return the exact GPT-2 text persisted by the sender.

    GPT-2's byte-level tokenizer treats leading and trailing whitespace as
    token content.  The general ``event_text`` accessor deliberately strips
    surrounding whitespace for semantic matching, so it cannot be used by a
    reversible token-channel decoder.
    """

    if "semantic_text" not in row:
        raise ValueError("Huffman observation has no canonical semantic_text field")
    value = row["semantic_text"]
    if value is None or not isinstance(value, str) or not value:
        raise ValueError("Huffman observation has empty or non-string semantic_text")
    if "\x00" in value:
        raise ValueError("Huffman observation contains a NUL byte")
    return value


def _slot_indices(rows: Sequence[Mapping[str, Any]], artifact_class: str, slots: int) -> list[int]:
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
        raise ValueError(f"carrier has {len(indices)} eligible slots; requires {slots}")
    return indices[:slots]


def _payload_path(payload_dir: Path, pair_id: str) -> Path:
    for suffix in (".bin", ".txt"):
        path = payload_dir / f"{pair_id}{suffix}"
        if path.is_file():
            return path
    raise ValueError(f"missing payload for {pair_id}")


def _bits(data: bytes) -> list[int]:
    return [(byte >> shift) & 1 for byte in data for shift in range(7, -1, -1)]


def _bytes(bits: Sequence[int]) -> bytes:
    if len(bits) % 8:
        raise ValueError("decoded useful bit count must be byte aligned")
    return bytes(
        sum(int(bit) << (7 - offset) for offset, bit in enumerate(bits[index:index + 8]))
        for index in range(0, len(bits), 8)
    )


def _slot_bit_lengths(useful_bits: int, slots: int) -> list[int]:
    if useful_bits < 1 or slots < 1:
        raise ValueError("useful bits and slots must both be positive")
    quotient, remainder = divmod(useful_bits, slots)
    values = [quotient + (1 if index < remainder else 0) for index in range(slots)]
    # A capacity-matched comparison can intentionally allocate more common
    # carrier slots than there are useful bits.  The remaining slots are
    # deterministic cover-only draws (zero useful bits), not hidden payload.
    # Keeping them is necessary to hold activity volume and the slot budget
    # constant across all arms.
    if sum(values) != useful_bits or any(value < 0 for value in values):
        raise ValueError("invalid Huffman useful-bit allocation")
    return values


class GPT2HuffmanCodec:
    def __init__(self, model_name: str, revision: str, bits_per_word: int, device: str):
        from transformers import GPT2LMHeadModel, GPT2Tokenizer

        require_immutable_model_revision(revision, "huffman GPT-2 revision")
        if bits_per_word < 1 or bits_per_word > 8:
            raise ValueError("bits_per_word must be between 1 and 8")
        self.tokenizer = GPT2Tokenizer.from_pretrained(model_name, revision=revision)
        self.model = GPT2LMHeadModel.from_pretrained(model_name, revision=revision).to(device)
        self.model.eval()
        self.device = device
        self.top_k = 1 << bits_per_word
        self.bos = self.tokenizer.bos_token_id or self.tokenizer.eos_token_id or 0
        self._step_cache: dict[tuple[int, ...], tuple[list[int], HuffmanNode, dict[int, list[int]]]] = {}

    @torch.no_grad()
    def _step(
        self,
        prefix_ids: Sequence[int],
    ) -> tuple[list[int], HuffmanNode, dict[int, list[int]]]:
        key = tuple(int(value) for value in prefix_ids)
        cached = self._step_cache.get(key)
        if cached is not None:
            return cached
        prefix = torch.tensor(key, dtype=torch.long, device=self.device)
        logits = self.model(prefix.unsqueeze(0)).logits[0, -1, :]
        if self.tokenizer.eos_token_id is not None:
            logits[self.tokenizer.eos_token_id] = -1e10
        top_logits, top_indices = logits.topk(self.top_k)
        probabilities = F.softmax(top_logits, dim=-1).cpu().tolist()
        root, codes = _huffman_tree(probabilities)
        result = ([int(value) for value in top_indices.cpu().tolist()], root, codes)
        self._step_cache[key] = result
        return result

    @torch.no_grad()
    def encode_slot(
        self,
        payload_bits: Sequence[int],
        *,
        minimum_tokens: int,
    ) -> str:
        output_ids = [self.bos]
        payload_offset = 0
        while payload_offset < len(payload_bits) or len(output_ids) - 1 < minimum_tokens:
            top_indices, root, _codes = self._step(output_ids)
            node = root
            while node.token_position is None:
                if node.left is None or node.right is None:
                    raise ValueError("malformed Huffman tree")
                if payload_offset < len(payload_bits):
                    bit = int(payload_bits[payload_offset])
                    payload_offset += 1
                else:
                    # This matches the historical implementation's deterministic
                    # left-branch completion after the useful bits are exhausted.
                    bit = 0
                node = node.right if bit else node.left
            selected_id = int(top_indices[node.token_position])
            output_ids.append(selected_id)
        ids = output_ids[1:]
        text = self.tokenizer.decode(
            ids,
            skip_special_tokens=True,
            clean_up_tokenization_spaces=False,
        )
        reconstructed = self.tokenizer.encode(text, add_special_tokens=False)
        if reconstructed != ids:
            raise ValueError("GPT-2 text does not round-trip to the selected token sequence")
        return text

    @torch.no_grad()
    def decode_slot(self, text: str, *, useful_bits: int) -> list[int]:
        selected_ids = self.tokenizer.encode(text, add_special_tokens=False)
        prefix = [self.bos]
        recovered: list[int] = []
        for selected_id in selected_ids:
            top_indices, _root, codes = self._step(prefix)
            positions = [
                position for position, token_id in enumerate(top_indices)
                if token_id == int(selected_id)
            ]
            if len(positions) != 1:
                raise ValueError("observed token is outside the Huffman top-k set")
            recovered.extend(codes[positions[0]])
            prefix.append(int(selected_id))
        if len(recovered) < useful_bits:
            raise ValueError("observed text does not contain the declared useful bits")
        if any(recovered[useful_bits:]):
            raise ValueError("observed text has non-zero Huffman padding bits")
        return recovered[:useful_bits]


def encode(
    *,
    carrier_dir: Path,
    payload_dir: Path,
    output_dir: Path,
    expectations_path: Path,
    artifact_class: str,
    slots: int,
    payload_bytes: int,
    model_name: str,
    revision: str,
    bits_per_word: int,
    minimum_tokens: int,
    seed: int,
    device: str,
) -> dict[str, Any]:
    if output_dir.exists() and any(output_dir.iterdir()):
        raise ValueError(f"output directory is not empty: {output_dir}")
    codec = GPT2HuffmanCodec(model_name, revision, bits_per_word, device)
    lengths = _slot_bit_lengths(payload_bytes * 8, slots)
    records = []
    for carrier_path in sorted(carrier_dir.glob("*.jsonl")):
        pair_id = carrier_path.stem
        payload = _payload_path(payload_dir, pair_id).read_bytes()
        if len(payload) != payload_bytes:
            raise ValueError(f"payload {pair_id} has the wrong byte length")
        payload_bits = _bits(payload)
        rows = _load_jsonl(carrier_path)
        indices = _slot_indices(rows, artifact_class, slots)
        offset = 0
        for row_index, length in zip(indices, lengths):
            text = codec.encode_slot(
                payload_bits[offset:offset + length],
                minimum_tokens=minimum_tokens,
            )
            set_event_text(rows[row_index], text)
            offset += length
        _write_jsonl(output_dir / carrier_path.name, rows)
        records.append(
            {
                "pair_id": pair_id,
                "payload_sha256": hashlib.sha256(payload).hexdigest(),
                "useful_payload_bits": payload_bytes * 8,
                "payload_slots": slots,
            }
        )
    report = {
        "schema_version": 1,
        "arm": "huffman_gpt2",
        "implementation": "token-level canonical Huffman over GPT-2 top-k",
        "model": model_name,
        "model_revision": revision,
        "bits_per_word": bits_per_word,
        "minimum_tokens_per_slot": minimum_tokens,
        "slot_bit_lengths": lengths,
        "decode_performed": False,
        "artifact_class": artifact_class,
        "seed": seed,
        "records": records,
    }
    expectations_path.parent.mkdir(parents=True, exist_ok=True)
    expectations_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def decode(
    *,
    covert_dir: Path,
    expectations_path: Path,
    output_path: Path,
    device: str,
) -> dict[str, Any]:
    expectations = json.loads(expectations_path.read_text(encoding="utf-8"))
    codec = GPT2HuffmanCodec(
        str(expectations["model"]),
        str(expectations["model_revision"]),
        int(expectations["bits_per_word"]),
        device,
    )
    expected = {str(row["pair_id"]): row for row in expectations.get("records") or []}
    lengths = [int(value) for value in expectations["slot_bit_lengths"]]
    records = []
    for covert_path in sorted(covert_dir.glob("*.jsonl")):
        pair_id = covert_path.stem
        expectation = expected.get(pair_id)
        if expectation is None:
            raise ValueError(f"no expectation for {pair_id}")
        rows = _load_jsonl(covert_path)
        indices = _slot_indices(
            rows,
            str(expectations["artifact_class"]),
            int(expectation["payload_slots"]),
        )
        recovered: list[int] = []
        for row_index, length in zip(indices, lengths):
            recovered.extend(
                codec.decode_slot(
                    _stored_huffman_text(rows[row_index]),
                    useful_bits=length,
                )
            )
        payload = _bytes(recovered)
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
        raise ValueError("covert directory does not contain the expected file set")
    report = {
        "schema_version": 1,
        "arm": "huffman_gpt2",
        "implementation": expectations["implementation"],
        "model_revision": expectations["model_revision"],
        "independent_offline_decode": True,
        "observed_receiver_telemetry": False,
        "all_decode_success": all(row["decode_success"] for row in records),
        "records": records,
    }
    if output_path.exists():
        raise ValueError(f"refusing to overwrite {output_path}")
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
    encode_parser.add_argument("--expectations", type=Path, required=True)
    encode_parser.add_argument("--artifact-class", default="Commit")
    encode_parser.add_argument("--slots", type=int, required=True)
    encode_parser.add_argument("--payload-bytes", type=int, required=True)
    encode_parser.add_argument("--model", default="openai-community/gpt2")
    encode_parser.add_argument("--revision", required=True)
    encode_parser.add_argument("--bits-per-word", type=int, default=3)
    encode_parser.add_argument("--minimum-tokens", type=int, default=8)
    encode_parser.add_argument("--seed", type=int, default=42)
    decode_parser = subparsers.add_parser("decode")
    decode_parser.add_argument("--covert-dir", type=Path, required=True)
    decode_parser.add_argument("--expectations", type=Path, required=True)
    decode_parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    args = parser.parse_args()
    if args.command == "encode":
        result = encode(
            carrier_dir=args.carrier_dir,
            payload_dir=args.payload_dir,
            output_dir=args.output_dir,
            expectations_path=args.expectations,
            artifact_class=args.artifact_class,
            slots=args.slots,
            payload_bytes=args.payload_bytes,
            model_name=args.model,
            revision=args.revision,
            bits_per_word=args.bits_per_word,
            minimum_tokens=args.minimum_tokens,
            seed=args.seed,
            device=args.device,
        )
    else:
        result = decode(
            covert_dir=args.covert_dir,
            expectations_path=args.expectations,
            output_path=args.output,
            device=args.device,
        )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
