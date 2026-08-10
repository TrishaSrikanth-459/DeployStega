"""Receiver-reconstructible selection steganography protocol.

This module contains the canonical DeployStega selection protocol.  Version 1
of the research code decoded with encoder-private metadata (the replaced body,
nonce, plaintext length, and per-chunk records).  That was an encoder
self-check, not an operational receiver.  Protocol version 2 deliberately
separates the two roles:

* both parties share a channel key and an immutable codebook manifest;
* both parties observe the same public slot schedule;
* candidate sets and nonces are derived from that shared/public state;
* message length and integrity are carried inside an authenticated frame; and
* the decoder accepts only observed bodies, public slot contexts, session
  identifiers, the shared key, and the frozen codebooks.

The implementation uses only standard-library cryptographic building blocks
(HMAC-SHA256 and an HMAC-derived stream) for the framing layer.  It does not
claim that this construction has a formal cryptographic proof.  The research
must describe it as an implemented, authenticated protocol and evaluate it as
such.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import linear_kernel


PROTOCOL_NAME = "deploystega-selection"
PROTOCOL_VERSION = 2
PAYLOAD_ACTION_TYPES = frozenset({"edit", "create", "comment", "review"})
FRAME_MAGIC = b"DPS2"
FRAME_HEADER_BYTES = len(FRAME_MAGIC) + 1 + 4
FRAME_TAG_BYTES = 16
DEFAULT_HARD_NEGATIVE_CANDIDATES = 256

TEXT_KEYS = ("semantic_text", "text", "body", "message", "content")
PUBLIC_CONTEXT_KEYS = (
    "public_context",
    "artifact_title",
    "repository_description",
    "repository_name",
    "url",
)


class SelectionProtocolError(ValueError):
    """Raised when protocol inputs are incomplete or inconsistent."""


class SelectionCapacityError(SelectionProtocolError):
    """Raised when the public slot schedule cannot carry the framed payload."""


class SelectionDecodeError(SelectionProtocolError):
    """Raised when observed bodies do not decode to an authentic frame."""


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _normalise_text(value: str) -> str:
    return " ".join(value.replace("\x00", "").split())


def _event_identifier(event: Mapping[str, Any]) -> str:
    value = event.get("identifier") or event.get("artifact_ids") or event.get("artifact_id")
    if value not in (None, "", []):
        return _canonical_json(value)
    url = str(event.get("url") or "").strip()
    if url:
        return url
    raise SelectionProtocolError("slot event has no receiver-visible artifact identifier or URL")


def _public_anchor(event: Mapping[str, Any]) -> Tuple[str, str]:
    """Return a receiver-visible retrieval anchor and its provenance.

    Payload-bearing text fields are intentionally excluded.  A descriptive
    public context is preferred; URL/identifier fallback remains operational
    but should be reported separately because it provides weaker semantic
    matching.
    """

    for key in PUBLIC_CONTEXT_KEYS:
        value = event.get(key)
        if value is not None and str(value).strip():
            return _normalise_text(str(value))[:4000], key
    return _event_identifier(event), "identifier"


def event_text(event: Mapping[str, Any]) -> str:
    for key in TEXT_KEYS:
        value = event.get(key)
        if value is not None and str(value).strip():
            return str(value).replace("\x00", "").strip()
    return ""


def set_event_text(event: Dict[str, Any], text: str) -> None:
    """Set the canonical text and update only aliases already present."""

    event["semantic_text"] = text
    for key in TEXT_KEYS[1:]:
        if key in event:
            event[key] = text


def observation_matches_context(
    event: Mapping[str, Any],
    context: "PublicSlotContext",
) -> bool:
    """Check that a receiver observation refers to the scheduled artifact.

    A receiver normally observes a ``view`` while the scheduled sender action
    is an ``edit``, so action types are deliberately not compared here.
    """

    artifact_class = str(event.get("artifact_class") or event.get("artifactClass") or "")
    if artifact_class != context.artifact_class:
        return False
    try:
        return _event_identifier(event) == context.artifact_id
    except SelectionProtocolError:
        return False


@dataclass(frozen=True)
class PublicSlotContext:
    """Receiver-visible state used to reconstruct one candidate set."""

    sequence: int
    artifact_class: str
    action_type: str
    artifact_id: str
    public_anchor: str
    anchor_source: str
    revision: str = ""

    def __post_init__(self) -> None:
        if self.sequence < 0:
            raise SelectionProtocolError("slot sequence must be non-negative")
        if not self.artifact_class:
            raise SelectionProtocolError("slot artifact_class is required")
        if self.action_type.lower() not in PAYLOAD_ACTION_TYPES:
            raise SelectionProtocolError(
                "payload slots must be receiver-visible content-bearing write events"
            )
        if not self.artifact_id:
            raise SelectionProtocolError("slot artifact_id is required")
        if not self.public_anchor:
            raise SelectionProtocolError("slot public_anchor is required")

    @classmethod
    def from_event(cls, event: Mapping[str, Any], *, sequence: int) -> "PublicSlotContext":
        artifact_class = str(event.get("artifact_class") or event.get("artifactClass") or "").strip()
        action_type = str(event.get("action_type") or event.get("action") or "").strip().lower()
        anchor, source = _public_anchor(event)
        revision = str(
            event.get("revision")
            or event.get("revision_id")
            or event.get("updated_at")
            or ""
        ).strip()
        return cls(
            sequence=sequence,
            artifact_class=artifact_class,
            action_type=action_type,
            artifact_id=_event_identifier(event),
            public_anchor=anchor,
            anchor_source=source,
            revision=revision,
        )

    def binding(self) -> bytes:
        return _canonical_json(
            {
                "sequence": self.sequence,
                "artifact_class": self.artifact_class,
                "action_type": self.action_type,
                "artifact_id": self.artifact_id,
                "public_anchor": self.public_anchor,
                "anchor_source": self.anchor_source,
                "revision": self.revision,
            }
        ).encode("utf-8")

    def to_dict(self) -> Dict[str, Any]:
        return json.loads(self.binding().decode("utf-8"))

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PublicSlotContext":
        return cls(
            sequence=int(value["sequence"]),
            artifact_class=str(value["artifact_class"]),
            action_type=str(value["action_type"]),
            artifact_id=str(value["artifact_id"]),
            public_anchor=str(value["public_anchor"]),
            anchor_source=str(value["anchor_source"]),
            revision=str(value.get("revision") or ""),
        )


@dataclass(frozen=True)
class SelectionSession:
    """Public identifiers that bind one message to one channel schedule."""

    channel_id: str
    message_id: str
    codebook_id: str
    retrieval_mode: str = "hard-negative"
    candidate_count: int = DEFAULT_HARD_NEGATIVE_CANDIDATES
    protocol_version: int = PROTOCOL_VERSION

    def __post_init__(self) -> None:
        if not self.channel_id or not self.message_id or not self.codebook_id:
            raise SelectionProtocolError("channel_id, message_id, and codebook_id are required")
        if self.protocol_version != PROTOCOL_VERSION:
            raise SelectionProtocolError(
                f"unsupported protocol version {self.protocol_version}; expected {PROTOCOL_VERSION}"
            )
        if self.retrieval_mode not in {"hard-negative", "random", "global"}:
            raise SelectionProtocolError(
                "retrieval_mode must be 'hard-negative', 'random', or 'global'"
            )
        if self.retrieval_mode in {"hard-negative", "random"}:
            if self.candidate_count < 2 or self.candidate_count & (self.candidate_count - 1):
                raise SelectionProtocolError("candidate_count must be a power of two >= 2")

    def binding(self) -> bytes:
        return _canonical_json(
            {
                "protocol": PROTOCOL_NAME,
                "protocol_version": self.protocol_version,
                "channel_id": self.channel_id,
                "message_id": self.message_id,
                "codebook_id": self.codebook_id,
                "retrieval_mode": self.retrieval_mode,
                "candidate_count": self.candidate_count,
            }
        ).encode("utf-8")

    def to_dict(self) -> Dict[str, Any]:
        return json.loads(self.binding().decode("utf-8"))

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "SelectionSession":
        return cls(
            channel_id=str(value["channel_id"]),
            message_id=str(value["message_id"]),
            codebook_id=str(value["codebook_id"]),
            retrieval_mode=str(value.get("retrieval_mode") or "hard-negative"),
            candidate_count=int(value.get("candidate_count") or DEFAULT_HARD_NEGATIVE_CANDIDATES),
            protocol_version=int(value.get("protocol_version") or PROTOCOL_VERSION),
        )


@dataclass
class SelectionCodebook:
    """Immutable, deterministic pool of unique real bodies for one artifact class."""

    artifact_class: str
    bodies: Tuple[str, ...]
    bits_per_selection: int
    source_digest: str = ""
    _lookup: Dict[str, int] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if len(self.bodies) < 2 or len(self.bodies) & (len(self.bodies) - 1):
            raise SelectionProtocolError("codebook size must be a power of two >= 2")
        if len(set(self.bodies)) != len(self.bodies):
            raise SelectionProtocolError("codebook bodies must be unique")
        expected_bits = int(math.log2(len(self.bodies)))
        if self.bits_per_selection != expected_bits:
            raise SelectionProtocolError("bits_per_selection does not match codebook size")
        self._lookup = {body: index for index, body in enumerate(self.bodies)}

    @property
    def size(self) -> int:
        return len(self.bodies)

    @property
    def manifest_id(self) -> str:
        digest = hashlib.sha256()
        digest.update(self.artifact_class.encode("utf-8"))
        for body in self.bodies:
            digest.update(hashlib.sha256(body.encode("utf-8")).digest())
        return digest.hexdigest()

    def body_at(self, index: int) -> str:
        return self.bodies[index]

    def index_of(self, body: str) -> Optional[int]:
        return self._lookup.get(body)

    @classmethod
    def build(
        cls,
        bodies: Sequence[str],
        artifact_class: str,
        *,
        min_pool_size: int = 16,
        source_digest: str = "",
    ) -> "SelectionCodebook":
        unique = sorted(
            {_normalise_text(body) for body in bodies if _normalise_text(body)},
            key=lambda body: hashlib.sha256(body.encode("utf-8")).digest(),
        )
        if len(unique) < min_pool_size:
            raise SelectionProtocolError(
                f"pool too small for {artifact_class!r}: {len(unique)} unique bodies; "
                f"need at least {min_pool_size}"
            )
        bits = int(math.log2(len(unique)))
        selected = tuple(unique[: 1 << bits])
        return cls(
            artifact_class=artifact_class,
            bodies=selected,
            bits_per_selection=bits,
            source_digest=source_digest,
        )


def codebook_manifest_id(codebooks: Mapping[str, SelectionCodebook]) -> str:
    if not codebooks:
        raise SelectionProtocolError("at least one codebook is required")
    digest = hashlib.sha256()
    for artifact_class, codebook in sorted(codebooks.items()):
        digest.update(artifact_class.encode("utf-8"))
        digest.update(codebook.manifest_id.encode("ascii"))
    return digest.hexdigest()


def _digest_files(paths: Iterable[Path], *, root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    return digest.hexdigest()


def load_codebooks_from_traces(
    traces_dir: str | Path,
    *,
    artifact_classes: Tuple[str, ...] = ("PullRequest", "Issue"),
    min_chars: int = 80,
    max_chars: int = 4000,
    max_bodies_per_class: int = 8192,
    min_pool_size: int = 16,
) -> Dict[str, SelectionCodebook]:
    """Build codebooks from a codebook-only split.

    Callers must pass the dedicated codebook/train directory produced by the
    research split builder.  Evaluation directories are rejected by name as a
    guardrail; the provenance validator performs the authoritative hash check.
    """

    root = Path(traces_dir).resolve()
    lowered_parts = {part.lower() for part in root.parts}
    forbidden = {"eval", "evaluation", "test", "benign_eval", "covert_eval"}
    if lowered_parts & forbidden:
        raise SelectionProtocolError(
            f"refusing to build a codebook from an evaluation/test directory: {root}"
        )

    paths = sorted(root.glob("**/*.jsonl"))
    if not paths:
        raise SelectionProtocolError(f"no JSONL files found under codebook directory {root}")
    source_digest = _digest_files(paths, root=root)
    raw: Dict[str, List[str]] = {artifact_class: [] for artifact_class in artifact_classes}

    for path in paths:
        with path.open(encoding="utf-8", errors="strict") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise SelectionProtocolError(f"invalid JSON in {path}:{line_number}: {exc}") from exc
                if not isinstance(event, dict):
                    raise SelectionProtocolError(f"expected object in {path}:{line_number}")
                artifact_class = str(
                    event.get("artifact_class") or event.get("artifactClass") or ""
                )
                if artifact_class not in raw:
                    continue
                text = _normalise_text(event_text(event))
                if min_chars <= len(text) <= max_chars:
                    raw[artifact_class].append(text)

    codebooks: Dict[str, SelectionCodebook] = {}
    for artifact_class, bodies in raw.items():
        if len(set(bodies)) < min_pool_size:
            continue
        codebooks[artifact_class] = SelectionCodebook.build(
            bodies[:max_bodies_per_class],
            artifact_class,
            min_pool_size=min_pool_size,
            source_digest=source_digest,
        )
    if not codebooks:
        raise SelectionProtocolError(f"no valid codebooks could be built from {root}")
    return codebooks


class ReceiverReconstructibleCandidateIndex:
    """Build deterministic, keyed candidate sets from public slot context."""

    def __init__(self, codebooks: Mapping[str, SelectionCodebook]):
        if not codebooks:
            raise SelectionProtocolError("at least one codebook is required")
        self.codebooks = dict(codebooks)
        self._vectorizers: Dict[str, TfidfVectorizer] = {}
        self._matrices: Dict[str, Any] = {}
        for artifact_class, codebook in self.codebooks.items():
            vectorizer = TfidfVectorizer(
                lowercase=True,
                strip_accents="unicode",
                ngram_range=(1, 2),
                min_df=1,
                max_features=50000,
            )
            self._vectorizers[artifact_class] = vectorizer
            self._matrices[artifact_class] = vectorizer.fit_transform(codebook.bodies)

    def candidates_for(
        self,
        context: PublicSlotContext,
        session: SelectionSession,
        channel_key: bytes,
    ) -> Tuple[str, ...]:
        codebook = self.codebooks.get(context.artifact_class)
        if codebook is None:
            raise SelectionProtocolError(
                f"no codebook for slot artifact class {context.artifact_class!r}"
            )

        if session.retrieval_mode == "global":
            count = codebook.size
            selected_indices = list(range(count))
        elif session.retrieval_mode == "hard-negative":
            count = session.candidate_count
            if codebook.size < count:
                raise SelectionProtocolError(
                    f"{context.artifact_class} codebook has {codebook.size} bodies; "
                    f"session requires {count}"
                )
            vectorizer = self._vectorizers[context.artifact_class]
            matrix = self._matrices[context.artifact_class]
            query = vectorizer.transform([context.public_anchor])
            similarities = linear_kernel(query, matrix).ravel()
            # Body hash provides deterministic tie-breaking when an identifier
            # or URL produces an all-zero TF-IDF query.
            selected_indices = sorted(
                range(codebook.size),
                key=lambda index: (
                    -float(similarities[index]),
                    hashlib.sha256(codebook.bodies[index].encode("utf-8")).digest(),
                ),
            )[:count]
        else:
            count = session.candidate_count
            if codebook.size < count:
                raise SelectionProtocolError(
                    f"{context.artifact_class} codebook has {codebook.size} bodies; "
                    f"session requires {count}"
                )
            subset_key = _derive_key(
                channel_key,
                b"random-candidate-subset|" + session.binding() + b"|" + context.binding(),
            )
            selected_indices = sorted(
                range(codebook.size),
                key=lambda index: hmac.new(
                    subset_key,
                    hashlib.sha256(codebook.bodies[index].encode("utf-8")).digest(),
                    hashlib.sha256,
                ).digest(),
            )[:count]

        order_key = _derive_key(
            channel_key,
            b"candidate-order|" + session.binding() + b"|" + context.binding(),
        )
        selected_indices.sort(
            key=lambda index: hmac.new(
                order_key,
                hashlib.sha256(codebook.bodies[index].encode("utf-8")).digest(),
                hashlib.sha256,
            ).digest()
        )
        return tuple(codebook.bodies[index] for index in selected_indices)


def _require_channel_key(channel_key: bytes | str) -> bytes:
    key = channel_key.encode("utf-8") if isinstance(channel_key, str) else bytes(channel_key)
    if len(key) < 16:
        raise SelectionProtocolError("channel key must contain at least 16 bytes")
    return key


def _derive_key(channel_key: bytes, label: bytes) -> bytes:
    return hmac.new(channel_key, b"deploystega-kdf-v2|" + label, hashlib.sha256).digest()


def _session_nonce(channel_key: bytes, session: SelectionSession) -> bytes:
    return hmac.new(
        _derive_key(channel_key, b"nonce"),
        session.binding(),
        hashlib.sha256,
    ).digest()[:16]


def _xor_stream(data: bytes, *, key: bytes, nonce: bytes) -> bytes:
    output = bytearray()
    counter = 0
    while len(output) < len(data):
        output.extend(
            hmac.new(
                key,
                b"stream|" + nonce + counter.to_bytes(8, "big"),
                hashlib.sha256,
            ).digest()
        )
        counter += 1
    return bytes(value ^ mask for value, mask in zip(data, output))


def _build_frame(payload: bytes, *, channel_key: bytes, session: SelectionSession) -> bytes:
    if len(payload) > 0xFFFFFFFF:
        raise SelectionCapacityError("payload exceeds the four-byte frame length")
    header = FRAME_MAGIC + bytes([PROTOCOL_VERSION]) + len(payload).to_bytes(4, "big")
    nonce = _session_nonce(channel_key, session)
    encryption_key = _derive_key(channel_key, b"encryption|" + session.binding())
    ciphertext = _xor_stream(payload, key=encryption_key, nonce=nonce)
    authentication_key = _derive_key(channel_key, b"authentication|" + session.binding())
    tag = hmac.new(
        authentication_key,
        session.binding() + header + ciphertext,
        hashlib.sha256,
    ).digest()[:FRAME_TAG_BYTES]
    return header + ciphertext + tag


def _parse_frame(frame: bytes, *, channel_key: bytes, session: SelectionSession) -> bytes:
    if len(frame) < FRAME_HEADER_BYTES + FRAME_TAG_BYTES:
        raise SelectionDecodeError("observations do not contain a complete frame")
    if frame[: len(FRAME_MAGIC)] != FRAME_MAGIC:
        raise SelectionDecodeError("frame magic mismatch")
    version = frame[len(FRAME_MAGIC)]
    if version != PROTOCOL_VERSION:
        raise SelectionDecodeError(f"frame version {version} is unsupported")
    payload_length = int.from_bytes(frame[len(FRAME_MAGIC) + 1 : FRAME_HEADER_BYTES], "big")
    required = FRAME_HEADER_BYTES + payload_length + FRAME_TAG_BYTES
    if len(frame) < required:
        raise SelectionDecodeError(
            f"incomplete frame: need {required} bytes, reconstructed {len(frame)}"
        )
    header = frame[:FRAME_HEADER_BYTES]
    ciphertext = frame[FRAME_HEADER_BYTES : FRAME_HEADER_BYTES + payload_length]
    received_tag = frame[FRAME_HEADER_BYTES + payload_length : required]
    authentication_key = _derive_key(channel_key, b"authentication|" + session.binding())
    expected_tag = hmac.new(
        authentication_key,
        session.binding() + header + ciphertext,
        hashlib.sha256,
    ).digest()[:FRAME_TAG_BYTES]
    if not hmac.compare_digest(received_tag, expected_tag):
        raise SelectionDecodeError("frame authentication failed")
    nonce = _session_nonce(channel_key, session)
    encryption_key = _derive_key(channel_key, b"encryption|" + session.binding())
    return _xor_stream(ciphertext, key=encryption_key, nonce=nonce)


@dataclass(frozen=True)
class SelectionChunk:
    slot_sequence: int
    bits: int
    body: str
    artifact_class: str


@dataclass(frozen=True)
class SelectionEncoding:
    """Sender-private encoding result; never pass this object to the decoder."""

    chunks: Tuple[SelectionChunk, ...]
    frame_bytes: int
    payload_bytes: int

    def bodies(self) -> List[str]:
        return [chunk.body for chunk in self.chunks]

    def private_report(self) -> Dict[str, Any]:
        return {
            "frame_bytes": self.frame_bytes,
            "payload_bytes": self.payload_bytes,
            "chunks": len(self.chunks),
            "slot_sequences": [chunk.slot_sequence for chunk in self.chunks],
            "body_hashes": [
                hashlib.sha256(chunk.body.encode("utf-8")).hexdigest()
                for chunk in self.chunks
            ],
        }


class SelectionEncoder:
    """Encode an authenticated frame into receiver-reconstructible selections."""

    def __init__(
        self,
        codebooks: Mapping[str, SelectionCodebook],
        *,
        channel_key: bytes | str,
    ):
        self.codebooks = dict(codebooks)
        self.channel_key = _require_channel_key(channel_key)
        self.candidates = ReceiverReconstructibleCandidateIndex(self.codebooks)
        self.codebook_id = codebook_manifest_id(self.codebooks)

    def encode(
        self,
        message: str | bytes,
        *,
        contexts: Sequence[PublicSlotContext],
        session: SelectionSession,
    ) -> SelectionEncoding:
        if session.codebook_id != self.codebook_id:
            raise SelectionProtocolError("session codebook_id does not match loaded codebooks")
        payload = message.encode("utf-8") if isinstance(message, str) else bytes(message)
        frame = _build_frame(payload, channel_key=self.channel_key, session=session)
        bits = _bytes_to_bitlist(frame)
        bit_offset = 0
        chunks: List[SelectionChunk] = []

        for context in contexts:
            candidates = self.candidates.candidates_for(context, session, self.channel_key)
            bits_per_selection = int(math.log2(len(candidates)))
            chunk_bits = bits[bit_offset : bit_offset + bits_per_selection]
            if not chunk_bits:
                break
            if len(chunk_bits) < bits_per_selection:
                chunk_bits += [0] * (bits_per_selection - len(chunk_bits))
            value = _bitlist_to_int(chunk_bits)
            chunks.append(
                SelectionChunk(
                    slot_sequence=context.sequence,
                    bits=bits_per_selection,
                    body=candidates[value],
                    artifact_class=context.artifact_class,
                )
            )
            bit_offset += bits_per_selection

        if bit_offset < len(bits):
            raise SelectionCapacityError(
                f"slot schedule carries {bit_offset} bits but framed payload needs {len(bits)}"
            )
        return SelectionEncoding(
            chunks=tuple(chunks),
            frame_bytes=len(frame),
            payload_bytes=len(payload),
        )

    def chunks_needed(
        self,
        message: str | bytes,
        *,
        contexts: Sequence[PublicSlotContext],
        session: SelectionSession,
    ) -> int:
        payload = message.encode("utf-8") if isinstance(message, str) else bytes(message)
        bits_required = len(_build_frame(payload, channel_key=self.channel_key, session=session)) * 8
        capacity = 0
        for position, context in enumerate(contexts, start=1):
            candidates = self.candidates.candidates_for(context, session, self.channel_key)
            capacity += int(math.log2(len(candidates)))
            if capacity >= bits_required:
                return position
        raise SelectionCapacityError(
            f"slot schedule carries {capacity} bits but framed payload needs {bits_required}"
        )


class SelectionDecoder:
    """Decode from observations without encoder-private state."""

    def __init__(
        self,
        codebooks: Mapping[str, SelectionCodebook],
        *,
        channel_key: bytes | str,
    ):
        self.codebooks = dict(codebooks)
        self.channel_key = _require_channel_key(channel_key)
        self.candidates = ReceiverReconstructibleCandidateIndex(self.codebooks)
        self.codebook_id = codebook_manifest_id(self.codebooks)

    def decode_bytes(
        self,
        received_bodies: Sequence[str],
        *,
        contexts: Sequence[PublicSlotContext],
        session: SelectionSession,
    ) -> bytes:
        if session.codebook_id != self.codebook_id:
            raise SelectionDecodeError("session codebook_id does not match loaded codebooks")
        if len(received_bodies) != len(contexts):
            raise SelectionDecodeError(
                "received body count must equal the public slot context count"
            )

        bits: List[int] = []
        for body, context in zip(received_bodies, contexts):
            candidates = self.candidates.candidates_for(context, session, self.channel_key)
            try:
                value = candidates.index(_normalise_text(body))
            except ValueError as exc:
                raise SelectionDecodeError(
                    f"observed body is not in the candidate set for slot {context.sequence}"
                ) from exc
            bits.extend(_int_to_bitlist(value, int(math.log2(len(candidates)))))

        frame = _bitlist_to_bytes(bits)
        return _parse_frame(frame, channel_key=self.channel_key, session=session)

    def decode_text(
        self,
        received_bodies: Sequence[str],
        *,
        contexts: Sequence[PublicSlotContext],
        session: SelectionSession,
    ) -> str:
        payload = self.decode_bytes(received_bodies, contexts=contexts, session=session)
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SelectionDecodeError("authenticated payload is not valid UTF-8") from exc


def write_session_manifest(
    path: str | Path,
    *,
    session: SelectionSession,
    contexts: Sequence[PublicSlotContext],
) -> None:
    """Write only receiver-allowed state; no encoder output is accepted here."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "session": session.to_dict(),
        "slots": [context.to_dict() for context in contexts],
    }
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def read_session_manifest(path: str | Path) -> Tuple[SelectionSession, List[PublicSlotContext]]:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if set(value) != {"session", "slots"}:
        raise SelectionProtocolError("session manifest may contain only 'session' and 'slots'")
    session = SelectionSession.from_dict(value["session"])
    contexts = [PublicSlotContext.from_dict(item) for item in value["slots"]]
    if [context.sequence for context in contexts] != list(range(len(contexts))):
        raise SelectionProtocolError("session slot sequences must be contiguous and ordered")
    return session, contexts


def _bytes_to_bitlist(data: bytes) -> List[int]:
    return [((byte >> shift) & 1) for byte in data for shift in range(7, -1, -1)]


def _bitlist_to_int(bits: Sequence[int]) -> int:
    value = 0
    for bit in bits:
        value = (value << 1) | int(bit)
    return value


def _int_to_bitlist(value: int, width: int) -> List[int]:
    return [(value >> (width - 1 - offset)) & 1 for offset in range(width)]


def _bitlist_to_bytes(bits: Sequence[int]) -> bytes:
    padded = list(bits)
    remainder = len(padded) % 8
    if remainder:
        padded.extend([0] * (8 - remainder))
    output = bytearray()
    for offset in range(0, len(padded), 8):
        output.append(_bitlist_to_int(padded[offset : offset + 8]))
    return bytes(output)
