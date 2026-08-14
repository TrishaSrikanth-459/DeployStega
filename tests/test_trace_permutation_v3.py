from __future__ import annotations

from copy import deepcopy
import json

import pytest

from routing.trace_permutation import (
    TracePermutationCapacityError,
    TracePermutationDecodeError,
    TracePermutationDecoder,
    TracePermutationEncoder,
    TracePermutationError,
    TracePermutationSession,
    event_multiset,
    minimum_slots,
    schedule_projection,
)
from scripts.trace_permutation_arm import decode as decode_arm
from scripts.trace_permutation_arm import encode as encode_arm


KEY = b"trace-permutation-test-key-32-bytes"


def _rows(count: int = 96) -> list[dict]:
    return [
        {
            "timestamp": f"2025-01-01T00:{index:02d}:00Z",
            "epoch": index,
            "role": "sender" if index % 2 == 0 else "receiver",
            "actor_id": f"actor-{index % 7}",
            "event_order": index,
            "artifact_class": "Commit",
            "action_type": "create",
            "repository": f"org/repository-{index // 64:03d}",
            "artifact_id": f"artifact-{index:03d}",
            "url": f"https://example.invalid/{index:03d}",
            "semantic_text": f"Authentic complete event message number {index:03d}",
            "unmoved_metadata": f"schedule-note-{index:03d}",
        }
        for index in range(count)
    ]


def _session(payload_bytes: int = 16, **overrides) -> TracePermutationSession:
    values = {
        "session_id": "unit-session-001",
        "slot_count": minimum_slots(payload_bytes, tag_bytes=8, slack_bits=8),
        "payload_bytes": payload_bytes,
        "tag_bytes": 8,
        "slack_bits": 8,
        "artifact_class": "Commit",
        "action_type": "create",
    }
    values.update(overrides)
    return TracePermutationSession.create(**values)


def test_round_trip_requires_only_observed_rows_public_session_and_key() -> None:
    original = _rows()
    session = _session()
    payload = b"receiver-visible"

    encoded = TracePermutationEncoder(KEY).encode(original, payload, session)
    decoded = TracePermutationDecoder(KEY).decode(encoded.rows, session)

    assert decoded == payload
    assert encoded.diagnostics["useful_payload_bits"] == len(payload) * 8
    assert encoded.diagnostics["excluded_rank_fraction"] < 2 ** (-session.slack_bits)


def test_encoder_preserves_exact_event_multiset_and_schedule() -> None:
    original = _rows()
    frozen = deepcopy(original)
    session = _session(
        event_fields=(
            "artifact_id",
            "url",
            "semantic_text",
            "unmoved_metadata",
        )
    )

    encoded = TracePermutationEncoder(KEY).encode(
        original,
        b"receiver-visible",
        session,
    )

    assert original == frozen
    assert event_multiset(encoded.rows) == event_multiset(original)
    assert schedule_projection(encoded.rows) == schedule_projection(original)
    original_bundles = {
        row["semantic_text"]: (row["repository"], row["artifact_id"], row["unmoved_metadata"])
        for row in original
    }
    encoded_bundles = {
        row["semantic_text"]: (row["repository"], row["artifact_id"], row["unmoved_metadata"])
        for row in encoded.rows
    }
    assert encoded_bundles == original_bundles


def test_repository_action_strata_remain_fixed() -> None:
    original = _rows()
    session = _session(slot_count=80)

    encoded = TracePermutationEncoder(KEY).encode(
        original,
        b"receiver-visible",
        session,
    )

    assert TracePermutationDecoder(KEY).decode(encoded.rows, session) == b"receiver-visible"
    assert [row["repository"] for row in encoded.rows] == [
        row["repository"] for row in original
    ]
    assert [row["action_type"] for row in encoded.rows] == [
        row["action_type"] for row in original
    ]


def test_wrong_key_cannot_decode() -> None:
    session = _session()
    encoded = TracePermutationEncoder(KEY).encode(
        _rows(),
        b"receiver-visible",
        session,
    )

    with pytest.raises(TracePermutationDecodeError):
        TracePermutationDecoder(b"different-shared-key").decode(encoded.rows, session)


def test_insufficient_slots_fail_closed() -> None:
    with pytest.raises(TracePermutationCapacityError):
        TracePermutationSession.create(
            session_id="too-small",
            slot_count=5,
            payload_bytes=16,
        )


def test_duplicate_selected_event_payloads_fail_closed() -> None:
    rows = _rows()
    rows[1].update(
        {
            "artifact_class": rows[0]["artifact_class"],
            "action_type": rows[0]["action_type"],
            "repository": rows[0]["repository"],
            "artifact_id": rows[0]["artifact_id"],
            "url": rows[0]["url"],
            "semantic_text": rows[0]["semantic_text"],
        }
    )
    session = _session(payload_bytes=1)

    with pytest.raises(TracePermutationError, match="unique"):
        TracePermutationEncoder(KEY).encode(rows, b"x", session)


@pytest.mark.parametrize("payload_bytes", [0, 1, 16, 32, 64])
def test_minimum_slots_satisfy_requested_capacity(payload_bytes: int) -> None:
    slots = minimum_slots(payload_bytes, tag_bytes=8, slack_bits=8)
    session = _session(payload_bytes=payload_bytes, slot_count=slots)

    session.validate()
    if slots > 2:
        with pytest.raises(TracePermutationCapacityError):
            _session(payload_bytes=payload_bytes, slot_count=slots - 1)


def test_arm_round_trip_and_public_manifest_separation(tmp_path) -> None:
    carrier_dir = tmp_path / "carriers"
    payload_dir = tmp_path / "payloads"
    output_dir = tmp_path / "sender"
    sessions = tmp_path / "sessions"
    expectations = tmp_path / "private" / "expectations.json"
    decode_report = tmp_path / "decode.json"
    carrier_dir.mkdir()
    payload_dir.mkdir()
    carrier_path = carrier_dir / "trace-001.jsonl"
    carrier_path.write_text(
        "".join(json.dumps(row) + "\n" for row in _rows()),
        encoding="utf-8",
    )
    payload = b"receiver-visible"
    (payload_dir / "trace-001.bin").write_bytes(payload)
    slots = minimum_slots(len(payload), tag_bytes=8, slack_bits=8)

    encode_report = encode_arm(
        carrier_dir=carrier_dir,
        payload_dir=payload_dir,
        output_dir=output_dir,
        session_manifest_dir=sessions,
        expectations_path=expectations,
        key=KEY,
        artifact_class="Commit",
        slots=slots,
        payload_bytes=len(payload),
        seed=17,
    )
    result = decode_arm(
        covert_dir=output_dir,
        session_manifest_dir=sessions,
        expectations_path=expectations,
        output_path=decode_report,
        key=KEY,
    )

    assert encode_report["records"][0]["preserves_exact_event_multiset"] is True
    assert result["all_decode_success"] is True
    public = json.loads((sessions / "trace-001.session.json").read_text(encoding="utf-8"))
    assert set(public) == {"session"}
    assert "payload_sha256" not in json.dumps(public)
