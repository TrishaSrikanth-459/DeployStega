from __future__ import annotations

import pytest

from routing.trace_permutation import (
    TracePermutationError,
    TracePermutationEncoder,
    TracePermutationSession,
    assert_trace_permutation_preservation,
    derive_field_partition,
    minimum_slots,
)


KEY = b"matrix-contract-test-key-32-bytes"


def _rows() -> list[dict]:
    return [
        {
            "timestamp": 1_700_000_000 + index,
            "epoch": index,
            "role": "sender",
            "actor_id": "actor-001",
            "user_key": "actor-001",
            "artifact_class": "Commit",
            "action_type": "create",
            "repository_id": "repository-001",
            "identifier": ["repository-001", "Commit", index],
            "url": f"https://example.invalid/commit/{index}",
            "semantic_text": f"Authentic message {index}",
        }
        for index in range(64)
    ]


def _encoded_rows() -> tuple[list[dict], list[dict]]:
    benign = _rows()
    schedule_fields, stratum_fields, event_fields = derive_field_partition(benign)
    session = TracePermutationSession.create(
        session_id="matrix-contract-session",
        slot_count=minimum_slots(8),
        payload_bytes=8,
        artifact_class="Commit",
        schedule_fields=schedule_fields,
        stratum_fields=stratum_fields,
        event_fields=event_fields,
    )
    covert = TracePermutationEncoder(KEY).encode(
        benign,
        b"payload!",
        session,
    ).rows
    return benign, covert


def test_v3_preservation_contract_accepts_valid_permutation() -> None:
    benign, covert = _encoded_rows()
    assert_trace_permutation_preservation(benign, covert)


def test_v3_preservation_contract_rejects_schedule_or_multiset_change() -> None:
    benign, covert = _encoded_rows()
    changed_schedule = [dict(row) for row in covert]
    changed_schedule[0]["timestamp"] += 1
    with pytest.raises(TracePermutationError, match="fixed schedule"):
        assert_trace_permutation_preservation(benign, changed_schedule)

    changed_multiset = [dict(row) for row in covert]
    changed_multiset[0]["semantic_text"] = "fabricated replacement"
    with pytest.raises(TracePermutationError, match="event multiset"):
        assert_trace_permutation_preservation(benign, changed_multiset)
