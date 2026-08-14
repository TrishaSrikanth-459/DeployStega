"""Authenticated trace-permutation channel for DeployStega v3.

The encoder carries a fixed-size payload by permuting complete, authentic event
payloads among exchangeable schedule positions.  The schedule stays fixed and
the event multiset stays exact.  A receiver needs only the observed trace, a
public session manifest, and the shared key.

This construction does not by itself prove that the chosen events are
exchangeable.  Ordering, routing, and workflow adversaries must be evaluated on
development data before any new final evaluation is acquired.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence


DEFAULT_SCHEDULE_FIELDS = (
    "timestamp",
    "epoch",
    "role",
    "actor_id",
    "user_key",
    "event_order",
    "row_sequence",
    "window_name",
    "experiment_id",
    "source_trace_id",
    "source_label",
    "trace_id",
    "pair_id",
    "paired_covert_trace_id",
    "paired_covert_source_file",
)

DEFAULT_EVENT_FIELDS = (
    "artifact_id",
    "artifact_key",
    "identifier",
    "url",
    "html_url",
    "semantic_text",
    "text",
    "message",
    "title",
    "body",
)

DEFAULT_STRATUM_FIELDS = (
    "artifact_class",
    "artifactClass",
    "action_type",
    "action",
    "repository_id",
    "repo_id",
    "repository",
    "repo",
)


class TracePermutationError(ValueError):
    """Base class for trace-permutation failures."""


class TracePermutationCapacityError(TracePermutationError):
    """The eligible trace does not provide the requested authenticated capacity."""


class TracePermutationDecodeError(TracePermutationError):
    """The observed trace cannot be authenticated or decoded."""


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _derive(key: bytes, label: bytes, context: bytes, length: int) -> bytes:
    output = bytearray()
    counter = 0
    while len(output) < length:
        counter_bytes = counter.to_bytes(4, "big")
        output.extend(hmac.new(key, label + b"\x00" + context + counter_bytes, hashlib.sha256).digest())
        counter += 1
    return bytes(output[:length])


def _xor(left: bytes, right: bytes) -> bytes:
    if len(left) != len(right):
        raise TracePermutationError("XOR operands have different lengths")
    return bytes(a ^ b for a, b in zip(left, right))


def _uniform_below(
    upper: int,
    random_bytes: Callable[[int], bytes] = secrets.token_bytes,
) -> int:
    """Sample uniformly from the integers below upper using rejection sampling."""

    if upper <= 0:
        raise TracePermutationError("upper bound must be positive")
    width = max(1, (upper.bit_length() + 7) // 8)
    ceiling = 1 << (width * 8)
    limit = ceiling - (ceiling % upper)
    while True:
        candidate = int.from_bytes(random_bytes(width), "big")
        if candidate < limit:
            return candidate % upper


def _first_text(row: Mapping[str, Any]) -> str:
    for key in ("semantic_text", "text", "message", "title", "body"):
        value = row.get(key)
        if value not in (None, ""):
            return str(value)
    return ""


def event_payload(
    row: Mapping[str, Any],
    *,
    event_fields: Sequence[str] = DEFAULT_EVENT_FIELDS,
) -> dict[str, Any]:
    """Return the complete movable event payload from a trace row."""

    payload = {field: row[field] for field in event_fields if field in row}
    payload["__semantic_text__"] = _first_text(row)
    return payload


def derive_field_partition(
    rows: Sequence[Mapping[str, Any]],
    *,
    schedule_fields: Sequence[str] = DEFAULT_SCHEDULE_FIELDS,
    stratum_fields: Sequence[str] = DEFAULT_STRATUM_FIELDS,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Derive fixed schedule/stratum fields and the complete movable field set."""

    all_fields = {str(field) for row in rows for field in row}
    strata = tuple(field for field in stratum_fields if field in all_fields)
    fixed = tuple(
        field for field in (*schedule_fields, *strata) if field in all_fields
    )
    movable = tuple(sorted(all_fields - set(fixed)))
    if not movable:
        raise TracePermutationError("carrier has no movable event fields")
    return fixed, strata, movable


def _event_key(
    row: Mapping[str, Any],
    *,
    event_fields: Sequence[str] = DEFAULT_EVENT_FIELDS,
) -> str:
    return _canonical_json(event_payload(row, event_fields=event_fields))


def permutation_capacity_bits(slot_count: int) -> int:
    """Return floor(log2(slot_count!))."""

    if slot_count < 0:
        raise TracePermutationCapacityError("slot count cannot be negative")
    return math.factorial(slot_count).bit_length() - 1


def minimum_slots(payload_bytes: int, tag_bytes: int = 8, slack_bits: int = 8) -> int:
    """Return the theoretical minimum when all selected slots share one stratum."""

    if payload_bytes < 0 or tag_bytes <= 0 or slack_bits < 0:
        raise TracePermutationCapacityError("invalid frame parameters")
    required = 8 * (payload_bytes + tag_bytes) + slack_bits
    slots = 1
    while permutation_capacity_bits(slots) < required:
        slots += 1
    return slots


def _rank_permutation(canonical_keys: Sequence[str], observed_keys: Sequence[str]) -> int:
    if len(canonical_keys) != len(observed_keys):
        raise TracePermutationDecodeError("permutation lengths differ")
    if len(set(canonical_keys)) != len(canonical_keys):
        raise TracePermutationError("event payloads must be unique")
    positions = {key: index for index, key in enumerate(canonical_keys)}
    try:
        permutation = [positions[key] for key in observed_keys]
    except KeyError as exc:
        raise TracePermutationDecodeError("observed event is outside the session multiset") from exc
    if len(set(permutation)) != len(permutation):
        raise TracePermutationDecodeError("observed event multiset has duplicates or omissions")

    available = list(range(len(permutation)))
    rank = 0
    for index, value in enumerate(permutation):
        digit = available.index(value)
        rank += digit * math.factorial(len(permutation) - index - 1)
        del available[digit]
    return rank


def _unrank_permutation(canonical: Sequence[Mapping[str, Any]], rank: int) -> list[Mapping[str, Any]]:
    count = len(canonical)
    domain = math.factorial(count)
    if rank < 0 or rank >= domain:
        raise TracePermutationError("permutation rank is outside its domain")
    available = list(canonical)
    result: list[Mapping[str, Any]] = []
    remainder = rank
    for remaining in range(count, 0, -1):
        factor = math.factorial(remaining - 1)
        digit, remainder = divmod(remainder, factor)
        result.append(available.pop(digit))
    return result


@dataclass(frozen=True)
class TracePermutationSession:
    """Public parameters needed to decode one carrier trace."""

    protocol: str
    session_id: str
    slot_count: int
    payload_bytes: int
    tag_bytes: int
    slack_bits: int
    artifact_class: str | None
    action_type: str | None
    schedule_fields: tuple[str, ...]
    stratum_fields: tuple[str, ...]
    event_fields: tuple[str, ...]

    @classmethod
    def create(
        cls,
        *,
        session_id: str,
        slot_count: int,
        payload_bytes: int,
        tag_bytes: int = 8,
        slack_bits: int = 8,
        artifact_class: str | None = None,
        action_type: str | None = None,
        schedule_fields: Sequence[str] = DEFAULT_SCHEDULE_FIELDS,
        stratum_fields: Sequence[str] = DEFAULT_STRATUM_FIELDS,
        event_fields: Sequence[str] = DEFAULT_EVENT_FIELDS,
    ) -> "TracePermutationSession":
        fixed_schedule = tuple(dict.fromkeys((*schedule_fields, *stratum_fields)))
        session = cls(
            protocol="deploystega-trace-permutation-v3",
            session_id=str(session_id),
            slot_count=int(slot_count),
            payload_bytes=int(payload_bytes),
            tag_bytes=int(tag_bytes),
            slack_bits=int(slack_bits),
            artifact_class=artifact_class,
            action_type=action_type,
            schedule_fields=fixed_schedule,
            stratum_fields=tuple(stratum_fields),
            event_fields=tuple(event_fields),
        )
        session.validate()
        return session

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "TracePermutationSession":
        if value.get("protocol") != "deploystega-trace-permutation-v3":
            raise TracePermutationDecodeError("unsupported trace-permutation protocol")
        allowed = {
            "protocol",
            "session_id",
            "slot_count",
            "payload_bytes",
            "tag_bytes",
            "slack_bits",
            "artifact_class",
            "action_type",
            "schedule_fields",
            "stratum_fields",
            "event_fields",
        }
        unknown = set(value) - allowed
        if unknown:
            raise TracePermutationDecodeError(
                f"session manifest has unsupported fields: {sorted(unknown)}"
            )
        session = cls(
            protocol=str(value["protocol"]),
            session_id=str(value["session_id"]),
            slot_count=int(value["slot_count"]),
            payload_bytes=int(value["payload_bytes"]),
            tag_bytes=int(value["tag_bytes"]),
            slack_bits=int(value["slack_bits"]),
            artifact_class=value.get("artifact_class"),
            action_type=value.get("action_type"),
            schedule_fields=tuple(value.get("schedule_fields", DEFAULT_SCHEDULE_FIELDS)),
            stratum_fields=tuple(value.get("stratum_fields", DEFAULT_STRATUM_FIELDS)),
            event_fields=tuple(value.get("event_fields", DEFAULT_EVENT_FIELDS)),
        )
        session.validate()
        return session

    def validate(self) -> None:
        if self.protocol != "deploystega-trace-permutation-v3":
            raise TracePermutationError("unsupported protocol")
        if not self.session_id:
            raise TracePermutationError("session id is required")
        if self.slot_count <= 1:
            raise TracePermutationCapacityError("at least two slots are required")
        if self.payload_bytes < 0 or self.tag_bytes <= 0 or self.slack_bits < 0:
            raise TracePermutationCapacityError("invalid frame parameters")
        if self.slot_count < minimum_slots(self.payload_bytes, self.tag_bytes, self.slack_bits):
            raise TracePermutationCapacityError(
                "slot count is too small for the authenticated payload and tail slack"
            )
        overlap = set(self.schedule_fields) & set(self.event_fields)
        if overlap:
            raise TracePermutationError(
                f"schedule and event fields overlap: {sorted(overlap)}"
            )
        if not set(self.stratum_fields) <= set(self.schedule_fields):
            raise TracePermutationError("stratum fields must be fixed schedule fields")

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "session_id": self.session_id,
            "slot_count": self.slot_count,
            "payload_bytes": self.payload_bytes,
            "tag_bytes": self.tag_bytes,
            "slack_bits": self.slack_bits,
            "artifact_class": self.artifact_class,
            "action_type": self.action_type,
            "schedule_fields": list(self.schedule_fields),
            "stratum_fields": list(self.stratum_fields),
            "event_fields": list(self.event_fields),
        }


def _session_context(session: TracePermutationSession) -> bytes:
    return _canonical_json(session.to_dict()).encode("utf-8")


def _selected_indices(
    rows: Sequence[Mapping[str, Any]],
    session: TracePermutationSession,
) -> list[int]:
    eligible_by_stratum: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        if session.artifact_class is not None and str(row.get("artifact_class", "")) != session.artifact_class:
            continue
        if session.action_type is not None and str(row.get("action_type", "")) != session.action_type:
            continue
        if not _first_text(row):
            continue
        eligible_by_stratum.setdefault(_stratum_key(row, session), []).append(index)
    indices: list[int] = []
    for _key, candidates in sorted(
        eligible_by_stratum.items(),
        key=lambda item: (-len(item[1]), item[0]),
    ):
        remaining = session.slot_count - len(indices)
        if remaining <= 0:
            break
        indices.extend(candidates[:remaining])
    indices.sort()
    if len(indices) != session.slot_count:
        raise TracePermutationCapacityError(
            f"trace provides {len(indices)} eligible slots; {session.slot_count} required"
        )
    keys = [_event_key(rows[index], event_fields=session.event_fields) for index in indices]
    if len(set(keys)) != len(keys):
        raise TracePermutationError("selected event payloads must be unique")
    return indices


def _frame(payload: bytes, key: bytes, session: TracePermutationSession) -> bytes:
    if len(payload) != session.payload_bytes:
        raise TracePermutationError(
            f"payload has {len(payload)} bytes; exactly {session.payload_bytes} required"
        )
    context = _session_context(session)
    stream = _derive(key, b"trace-permutation-stream", context, len(payload))
    ciphertext = _xor(payload, stream)
    tag = hmac.new(
        key,
        b"trace-permutation-tag\x00" + context + ciphertext,
        hashlib.sha256,
    ).digest()[: session.tag_bytes]
    return ciphertext + tag


def _parse_frame(frame: bytes, key: bytes, session: TracePermutationSession) -> bytes:
    ciphertext = frame[: session.payload_bytes]
    observed_tag = frame[session.payload_bytes :]
    context = _session_context(session)
    expected_tag = hmac.new(
        key,
        b"trace-permutation-tag\x00" + context + ciphertext,
        hashlib.sha256,
    ).digest()[: session.tag_bytes]
    if not hmac.compare_digest(observed_tag, expected_tag):
        raise TracePermutationDecodeError("trace-permutation authentication failed")
    stream = _derive(key, b"trace-permutation-stream", context, len(ciphertext))
    return _xor(ciphertext, stream)


def _rank_parameters(
    session: TracePermutationSession,
    rank_domain: int,
) -> tuple[int, int, int, int]:
    frame_bits = 8 * (session.payload_bytes + session.tag_bytes)
    frame_domain = 1 << frame_bits
    quotient = rank_domain // frame_domain
    if quotient < (1 << session.slack_bits):
        raise TracePermutationCapacityError("permutation domain does not satisfy tail-slack requirement")
    usable_domain = quotient * frame_domain
    return frame_domain, rank_domain, quotient, usable_domain


def _stratum_key(row: Mapping[str, Any], session: TracePermutationSession) -> str:
    return _canonical_json(
        {field: row.get(field) for field in session.stratum_fields}
    )


def _selected_strata(
    rows: Sequence[Mapping[str, Any]],
    indices: Sequence[int],
    session: TracePermutationSession,
) -> list[tuple[str, list[tuple[int, Mapping[str, Any]]]]]:
    grouped: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    for index in indices:
        key = _stratum_key(rows[index], session)
        grouped.setdefault(key, []).append((index, rows[index]))
    return [(key, grouped[key]) for key in sorted(grouped)]


def _stratified_rank_domain(
    strata: Sequence[tuple[str, Sequence[tuple[int, Mapping[str, Any]]]]],
) -> int:
    domain = 1
    for _key, members in strata:
        domain *= math.factorial(len(members))
    return domain


def stratified_capacity_bits(
    rows: Sequence[Mapping[str, Any]],
    session: TracePermutationSession,
) -> int:
    """Return usable permutation capacity before authenticated-frame encoding."""

    session.validate()
    indices = _selected_indices(rows, session)
    strata = _selected_strata(rows, indices, session)
    return _stratified_rank_domain(strata).bit_length() - 1


@dataclass(frozen=True)
class TracePermutationEncoding:
    rows: list[dict[str, Any]]
    session: TracePermutationSession
    diagnostics: dict[str, Any]


class TracePermutationEncoder:
    def __init__(
        self,
        key: bytes,
        *,
        random_bytes: Callable[[int], bytes] = secrets.token_bytes,
    ) -> None:
        if not key:
            raise TracePermutationError("shared key is required")
        self._key = bytes(key)
        self._random_bytes = random_bytes

    def encode(
        self,
        rows: Sequence[Mapping[str, Any]],
        payload: bytes,
        session: TracePermutationSession,
    ) -> TracePermutationEncoding:
        session.validate()
        indices = _selected_indices(rows, session)
        strata = _selected_strata(rows, indices, session)
        rank_domain = _stratified_rank_domain(strata)

        packed = _frame(payload, self._key, session)
        frame_value = int.from_bytes(packed, "big")
        frame_domain, rank_domain, quotient, usable_domain = _rank_parameters(
            session,
            rank_domain,
        )
        quotient_value = _uniform_below(quotient, self._random_bytes)
        base_rank = frame_value + frame_domain * quotient_value
        context = _session_context(session)
        offset_seed = _derive(
            self._key,
            b"trace-permutation-offset",
            context,
            max(1, (rank_domain.bit_length() + 7) // 8),
        )
        offset = int.from_bytes(offset_seed, "big") % rank_domain
        observed_rank = (base_rank + offset) % rank_domain
        output = [dict(row) for row in rows]
        per_stratum_ranks: list[int] = []
        remainder = observed_rank
        for _key, members in reversed(strata):
            domain = math.factorial(len(members))
            remainder, stratum_rank = divmod(remainder, domain)
            per_stratum_ranks.append(stratum_rank)
        per_stratum_ranks.reverse()
        if remainder:
            raise TracePermutationError("combined permutation rank decomposition failed")

        for (_key, members), stratum_rank in zip(strata, per_stratum_ranks):
            canonical = sorted(
                (row for _index, row in members),
                key=lambda row: _event_key(row, event_fields=session.event_fields),
            )
            permuted = _unrank_permutation(canonical, stratum_rank)
            for (target_index, _target_source), source in zip(members, permuted):
                target = output[target_index]
                for field in session.event_fields:
                    target.pop(field, None)
                for field in session.event_fields:
                    if field in source:
                        target[field] = source[field]

        return TracePermutationEncoding(
            rows=output,
            session=session,
            diagnostics={
                "protocol": session.protocol,
                "slot_count": session.slot_count,
                "frame_bits": packed.__len__() * 8,
                "permutation_capacity_bits": rank_domain.bit_length() - 1,
                "rank_domain": str(rank_domain),
                "usable_rank_domain": str(usable_domain),
                "excluded_rank_fraction": (rank_domain - usable_domain) / rank_domain,
                "tail_slack_bits": session.slack_bits,
                "useful_payload_bits": len(payload) * 8,
                "stratum_count": len(strata),
                "stratum_sizes": [len(members) for _key, members in strata],
            },
        )


class TracePermutationDecoder:
    def __init__(self, key: bytes) -> None:
        if not key:
            raise TracePermutationDecodeError("shared key is required")
        self._key = bytes(key)

    def decode(
        self,
        rows: Sequence[Mapping[str, Any]],
        session: TracePermutationSession,
    ) -> bytes:
        session.validate()
        indices = _selected_indices(rows, session)
        strata = _selected_strata(rows, indices, session)
        rank_domain = _stratified_rank_domain(strata)
        observed_rank = 0
        for _key, members in strata:
            observed_keys = [
                _event_key(row, event_fields=session.event_fields)
                for _index, row in members
            ]
            canonical_keys = sorted(observed_keys)
            stratum_rank = _rank_permutation(canonical_keys, observed_keys)
            observed_rank = observed_rank * math.factorial(len(members)) + stratum_rank
        frame_domain, rank_domain, _quotient, usable_domain = _rank_parameters(
            session,
            rank_domain,
        )
        context = _session_context(session)
        offset_seed = _derive(
            self._key,
            b"trace-permutation-offset",
            context,
            max(1, (rank_domain.bit_length() + 7) // 8),
        )
        offset = int.from_bytes(offset_seed, "big") % rank_domain
        base_rank = (observed_rank - offset) % rank_domain
        if base_rank >= usable_domain:
            raise TracePermutationDecodeError("observed rank lies in the excluded tail")
        frame_value = base_rank % frame_domain
        frame_length = session.payload_bytes + session.tag_bytes
        packed = frame_value.to_bytes(frame_length, "big")
        return _parse_frame(packed, self._key, session)


def event_multiset(
    rows: Iterable[Mapping[str, Any]],
    *,
    event_fields: Sequence[str] = DEFAULT_EVENT_FIELDS,
) -> Counter[str]:
    """Return a canonical multiset for preservation audits."""

    return Counter(_event_key(row, event_fields=event_fields) for row in rows)


def schedule_projection(
    rows: Iterable[Mapping[str, Any]],
    *,
    schedule_fields: Sequence[str] = DEFAULT_SCHEDULE_FIELDS,
) -> list[dict[str, Any]]:
    """Return schedule-only rows for preservation audits."""

    return [{field: row.get(field) for field in schedule_fields} for row in rows]


def assert_trace_permutation_preservation(
    benign_rows: Sequence[Mapping[str, Any]],
    covert_rows: Sequence[Mapping[str, Any]],
) -> None:
    """Fail unless a covert trace satisfies the complete v3 preservation contract."""

    if len(benign_rows) != len(covert_rows):
        raise TracePermutationError("trace-permutation changes event count")
    schedule_fields, stratum_fields, event_fields = derive_field_partition(benign_rows)
    (
        covert_schedule_fields,
        covert_stratum_fields,
        covert_event_fields,
    ) = derive_field_partition(covert_rows)
    if (
        schedule_fields != covert_schedule_fields
        or stratum_fields != covert_stratum_fields
        or event_fields != covert_event_fields
    ):
        raise TracePermutationError("trace-permutation changes the trace schema")
    if schedule_projection(
        benign_rows, schedule_fields=schedule_fields
    ) != schedule_projection(covert_rows, schedule_fields=schedule_fields):
        raise TracePermutationError("trace-permutation changes the fixed schedule")
    if event_multiset(
        benign_rows, event_fields=event_fields
    ) != event_multiset(covert_rows, event_fields=event_fields):
        raise TracePermutationError("trace-permutation changes the exact event multiset")


def write_session_manifest(path: str | Path, session: TracePermutationSession) -> None:
    Path(path).write_text(
        json.dumps({"session": session.to_dict()}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def read_session_manifest(path: str | Path) -> TracePermutationSession:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if set(value) != {"session"}:
        raise TracePermutationDecodeError("session manifest contains private or unsupported fields")
    return TracePermutationSession.from_dict(value["session"])
