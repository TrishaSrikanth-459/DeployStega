"""
Selection-based payload encoding for DeployStega.

No LLM. Instead, maintain a shared pool of real benign GitHub bodies. Map the
secret bits directly to an index into that pool, and emit the body at that index
as the edit event. The body IS the encoding — nothing is generated.

Contrast with token-bin (LLM) encoding
---------------------------------------
Token-bin encoding asks an LLM to write a GitHub PR/issue body that contains
specific "carrier" words from pre-defined bins. Which word is chosen from each
bin encodes the secret bits; the LLM writes the surrounding prose. This produces
text with LLM-typical perplexity (~2× benign GPT-2 perplexity), which a semantic
adversary can detect even after all evaluation confounds are removed (residual
AUC ≈ 0.93 in v5).

Selection encoding replaces generation with lookup:
  - No LLM call, no Azure dependency.
  - Every payload body is a real benign GitHub text drawn from the same corpus
    as the benign eval class.
  - Per-event perplexity, embedding, and length distributions are identical
    by construction → semantic adversary is at chance (AUC ≈ 0.54, p = 0.69).

How it works
------------
Setup (shared between sender and receiver):
  1. Load all semantic_text values from benign-trace JSONL files.
  2. Sort by sha256(key + body) — deterministic and key-dependent order.
  3. Truncate to the largest power of 2 (e.g. 512 PullRequest bodies → 9 bits
     per selection; 128 Issue bodies → 7 bits per selection).
  This sorted list is the codebook.

Encode message M:
  1. UTF-8 encode M → raw bytes.
  2. XOR-scramble with a session nonce so common bytes don't cluster at low
     codebook indices (uniform distribution across the pool).
  3. Slice the resulting bit-stream into k-bit chunks.
  4. For each chunk value v (0 ≤ v < 2^k): emit codebook[v] as the event's
     semantic_text. Emit the body TWICE on the same artifact identifier so the
     per-identifier structure matches the benign eval (same body shown twice,
     ppl_std ≈ 0), which avoids the within-chunk-variance confound.

Decode:
  1. For each received body: look up its index in the codebook by exact match.
  2. Reconstruct the bit-stream from those indices.
  3. Reverse the XOR-stream to recover M.

Capacity (from local benign eval pool):
  PullRequest: 512 bodies → 9 bits/event →  8 events for 8-byte message
  Issue:       128 bodies → 7 bits/event → 10 events for 8-byte message

The codebook is shared by encoder and decoder via a pool file (JSONL with
'semantic_text' + 'artifact_class' fields, same format as benign eval traces).
A keyed permutation (sha256(key + body)) means the same pool file can serve
independent channels with different secret keys without exposing the mapping.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# ──────────────────────────────────────────────────────────────────────────────
# Codebook
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class SelectionCodebook:
    """Deterministically ordered pool of real benign bodies for one artifact_class.

    The ordering is keyed: sha256(key + body) so different channel keys produce
    independent index assignments over the same underlying body pool.
    """

    artifact_class: str
    bodies: Tuple[str, ...]       # ordered, length = 2^k for some k
    bits_per_selection: int       # floor(log2(len(bodies)))
    key: str = ""                 # used only to document which key produced this ordering

    @property
    def size(self) -> int:
        return len(self.bodies)

    def body_at(self, index: int) -> str:
        return self.bodies[index]

    def index_of(self, body: str) -> Optional[int]:
        return self._lookup.get(body)

    def __post_init__(self):
        # Build O(1) lookup; bodies MUST be unique (enforced in build_codebook)
        self._lookup: Dict[str, int] = {b: i for i, b in enumerate(self.bodies)}

    @classmethod
    def build(
        cls,
        bodies: List[str],
        artifact_class: str,
        key: str = "",
        min_pool_size: int = 16,
    ) -> "SelectionCodebook":
        """Build a codebook from a raw list of bodies.

        The pool is truncated to the largest power of 2 ≤ len(bodies) so that
        every index maps to exactly k bits with no partial last chunk.
        """
        if len(bodies) < min_pool_size:
            raise ValueError(
                f"Pool too small for artifact_class={artifact_class!r}: "
                f"{len(bodies)} bodies, need ≥{min_pool_size}"
            )

        # Dedup while preserving relative diversity
        seen: set = set()
        unique: List[str] = []
        for b in bodies:
            if b not in seen:
                seen.add(b)
                unique.append(b)

        # Keyed sort: sha256(key + body) → deterministic but key-dependent order
        key_bytes = key.encode() if key else b""
        ordered = sorted(unique, key=lambda b: hashlib.sha256(key_bytes + b.encode()).digest())

        # Truncate to largest power of 2
        k = int(math.log2(len(ordered)))
        pool_size = 1 << k  # 2^k
        ordered = ordered[:pool_size]

        return cls(
            artifact_class=artifact_class,
            bodies=tuple(ordered),
            bits_per_selection=k,
            key=key,
        )


def load_codebooks_from_traces(
    traces_dir: str,
    key: str = "",
    artifact_classes: Tuple[str, ...] = ("PullRequest", "Issue"),
    min_chars: int = 80,
    max_chars: int = 4000,
    max_bodies_per_class: int = 8192,
) -> Dict[str, SelectionCodebook]:
    """Build one codebook per artifact_class from benign-trace JSONL files.

    The traces_dir should be a directory of files where each JSONL line is a
    single event with fields 'semantic_text' and 'artifact_class'.
    """
    raw: Dict[str, List[str]] = {cls: [] for cls in artifact_classes}

    for fpath in sorted(Path(traces_dir).glob("**/*.jsonl")):
        try:
            with fpath.open(encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    cls = obj.get("artifact_class") or obj.get("artifactClass", "")
                    if cls not in raw:
                        continue
                    text = obj.get("semantic_text") or obj.get("text") or obj.get("body", "")
                    if not isinstance(text, str):
                        continue
                    text = text.replace("\x00", "").strip()
                    if min_chars <= len(text) <= max_chars:
                        raw[cls].append(text)
        except Exception:
            continue

    codebooks: Dict[str, SelectionCodebook] = {}
    for cls, bodies in raw.items():
        if len(bodies) < 2:
            continue
        try:
            codebooks[cls] = SelectionCodebook.build(
                bodies[:max_bodies_per_class], artifact_class=cls, key=key
            )
        except ValueError:
            continue

    return codebooks


# ──────────────────────────────────────────────────────────────────────────────
# XOR stream (same as decoder for symmetric round-trip)
# ──────────────────────────────────────────────────────────────────────────────

def _xor_stream(data: bytes, nonce: str, base_key: str = "deploystega-selection-v1") -> bytes:
    key_bytes = base_key.encode()
    nonce_bytes = nonce.encode()
    out = bytearray()
    counter = 0
    while len(out) < len(data):
        block = hashlib.sha256(
            key_bytes + b":" + nonce_bytes + b":" + str(counter).encode()
        ).digest()
        out.extend(block)
        counter += 1
    return bytes(b ^ k for b, k in zip(data, out))


# ──────────────────────────────────────────────────────────────────────────────
# Encoder
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class SelectionChunk:
    chunk_index: int
    bit_offset: int           # bit position in message stream where this chunk starts
    bits: int                 # number of bits encoded (= codebook.bits_per_selection)
    value: int                # integer value encoded (= codebook index)
    body: str                 # real benign body emitted for this chunk
    artifact_class: str


@dataclass
class SelectionEncoding:
    """Complete encoding result for one message."""
    message: str
    nonce: str
    chunks: List[SelectionChunk]
    codebook_key: str
    total_bits: int
    message_bytes: int

    def bodies(self) -> List[str]:
        return [c.body for c in self.chunks]

    def to_metadata(self) -> dict:
        """Serialisable metadata needed by the decoder."""
        return {
            "encoding": "selection_v1",
            "nonce": self.nonce,
            "codebook_key": self.codebook_key,
            "message_bytes": self.message_bytes,
            "total_bits": self.total_bits,
            "chunks": [
                {
                    "chunk_index": c.chunk_index,
                    "bit_offset": c.bit_offset,
                    "bits": c.bits,
                    "value": c.value,
                    "artifact_class": c.artifact_class,
                    "body_hash": hashlib.sha256(c.body.encode()).hexdigest()[:16],
                }
                for c in self.chunks
            ],
        }


class SelectionEncoder:
    """Encode a secret message by selecting real benign bodies from codebooks."""

    def __init__(
        self,
        codebooks: Dict[str, SelectionCodebook],
        default_artifact_class: str = "PullRequest",
        nonce: Optional[str] = None,
    ):
        if not codebooks:
            raise ValueError("At least one codebook is required")
        self.codebooks = codebooks
        self.default_artifact_class = default_artifact_class
        self._nonce = nonce or hashlib.sha256(os.urandom(16)).hexdigest()[:16]

    @property
    def nonce(self) -> str:
        return self._nonce

    def encode(
        self,
        message: str,
        artifact_class_sequence: Optional[List[str]] = None,
    ) -> SelectionEncoding:
        """Encode message into a sequence of real benign bodies.

        Parameters
        ----------
        message
            The plaintext secret to encode.
        artifact_class_sequence
            Optional per-chunk artifact_class override. If shorter than the number
            of needed chunks, cycles back to default_artifact_class.
        """
        raw_bytes = message.encode("utf-8")
        # XOR-scramble so common plaintext bytes don't cluster at low codebook indices
        scrambled = _xor_stream(raw_bytes, nonce=self._nonce)

        bits = _bytes_to_bitlist(scrambled)
        total_bits = len(bits)

        chunks: List[SelectionChunk] = []
        bit_pos = 0
        chunk_idx = 0

        while bit_pos < total_bits:
            # Pick artifact_class for this chunk
            if artifact_class_sequence and chunk_idx < len(artifact_class_sequence):
                cls = artifact_class_sequence[chunk_idx]
            else:
                cls = self.default_artifact_class

            codebook = self.codebooks.get(cls) or next(iter(self.codebooks.values()))
            k = codebook.bits_per_selection

            # Extract k bits (pad with zeros if near end)
            chunk_bits = bits[bit_pos: bit_pos + k]
            if len(chunk_bits) < k:
                chunk_bits = chunk_bits + [0] * (k - len(chunk_bits))

            value = _bitlist_to_int(chunk_bits)
            body = codebook.body_at(value)

            chunks.append(SelectionChunk(
                chunk_index=chunk_idx,
                bit_offset=bit_pos,
                bits=k,
                value=value,
                body=body,
                artifact_class=cls,
            ))

            bit_pos += k
            chunk_idx += 1

        return SelectionEncoding(
            message=message,
            nonce=self._nonce,
            chunks=chunks,
            codebook_key=next(iter(self.codebooks.values())).key,
            total_bits=total_bits,
            message_bytes=len(raw_bytes),
        )

    def chunks_needed(self, message: str, artifact_class: str = None) -> int:
        """How many selections are needed to encode this message?"""
        cls = artifact_class or self.default_artifact_class
        codebook = self.codebooks.get(cls) or next(iter(self.codebooks.values()))
        total_bits = len(message.encode("utf-8")) * 8
        return math.ceil(total_bits / codebook.bits_per_selection)


# ──────────────────────────────────────────────────────────────────────────────
# Decoder
# ──────────────────────────────────────────────────────────────────────────────

class SelectionDecoder:
    """Recover a secret message from selected real benign bodies."""

    def __init__(self, codebooks: Dict[str, SelectionCodebook]):
        self.codebooks = codebooks

    def decode(
        self,
        received_bodies: List[str],
        metadata: dict,
    ) -> Optional[str]:
        """Decode a message from received bodies + the metadata dict saved by the encoder.

        Returns None if any chunk body cannot be matched in the codebook (corrupt/tampered).
        """
        nonce = metadata.get("nonce", "")
        message_bytes_count = metadata.get("message_bytes")
        chunk_meta = metadata.get("chunks", [])

        bits: List[int] = []

        for i, (body, cmeta) in enumerate(zip(received_bodies, chunk_meta)):
            cls = cmeta.get("artifact_class", self.default_class())
            codebook = self.codebooks.get(cls) or next(iter(self.codebooks.values()))

            idx = codebook.index_of(body)
            if idx is None:
                # Try fuzzy match via stored body_hash
                body_hash = cmeta.get("body_hash", "")
                idx = self._lookup_by_hash_prefix(codebook, body_hash)
                if idx is None:
                    return None  # unrecoverable

            k = cmeta.get("bits", codebook.bits_per_selection)
            chunk_bits = _int_to_bitlist(idx, k)
            bits.extend(chunk_bits)

        # Trim to message_bytes * 8 bits if we know the message length
        if message_bytes_count is not None:
            bits = bits[: message_bytes_count * 8]

        scrambled = _bitlist_to_bytes(bits)
        raw_bytes = _xor_stream(scrambled, nonce=nonce)

        if message_bytes_count is not None:
            raw_bytes = raw_bytes[:message_bytes_count]

        try:
            return raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return raw_bytes.decode("utf-8", errors="replace")

    def default_class(self) -> str:
        return next(iter(self.codebooks))

    def _lookup_by_hash_prefix(
        self, codebook: SelectionCodebook, hash_prefix: str
    ) -> Optional[int]:
        if not hash_prefix:
            return None
        for body, idx in codebook._lookup.items():
            if hashlib.sha256(body.encode()).hexdigest().startswith(hash_prefix):
                return idx
        return None


# ──────────────────────────────────────────────────────────────────────────────
# Bit utilities
# ──────────────────────────────────────────────────────────────────────────────

def _bytes_to_bitlist(data: bytes) -> List[int]:
    bits = []
    for byte in data:
        for shift in range(7, -1, -1):
            bits.append((byte >> shift) & 1)
    return bits


def _bitlist_to_int(bits: List[int]) -> int:
    result = 0
    for bit in bits:
        result = (result << 1) | bit
    return result


def _int_to_bitlist(value: int, k: int) -> List[int]:
    return [(value >> (k - 1 - i)) & 1 for i in range(k)]


def _bitlist_to_bytes(bits: List[int]) -> bytes:
    # Pad to byte boundary
    remainder = len(bits) % 8
    if remainder:
        bits = bits + [0] * (8 - remainder)
    out = bytearray()
    for i in range(0, len(bits), 8):
        byte = 0
        for j in range(8):
            byte = (byte << 1) | bits[i + j]
        out.append(byte)
    return bytes(out)
