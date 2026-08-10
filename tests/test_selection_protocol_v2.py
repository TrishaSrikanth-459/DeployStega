from __future__ import annotations

import inspect
import json
import random

import pytest

from routing.semantic.selection_encoder import (
    PublicSlotContext,
    SelectionCodebook,
    SelectionDecodeError,
    SelectionDecoder,
    SelectionEncoder,
    SelectionSession,
    codebook_manifest_id,
    read_session_manifest,
    write_session_manifest,
)
from scripts.materialize_receiver_event_logs import ordered_receiver_timestamps


CHANNEL_KEY = "test-channel-key-with-at-least-16-bytes"


def _codebooks():
    bodies = [
        f"Candidate body {index:04d} describing a realistic pull request maintenance change."
        for index in range(256)
    ]
    return {
        "PullRequest": SelectionCodebook.build(
            bodies,
            "PullRequest",
            min_pool_size=256,
            source_digest="test-source",
        )
    }


def _contexts(count: int = 64):
    return [
        PublicSlotContext(
            sequence=index,
            artifact_class="PullRequest",
            action_type="edit",
            artifact_id=json.dumps(["owner", "repository", index]),
            public_anchor=f"maintenance update for component {index % 7}",
            anchor_source="artifact_title",
            revision=f"revision-{index}",
        )
        for index in range(count)
    ]


def _session(codebooks):
    return SelectionSession(
        channel_id="test-channel",
        message_id="message-0001",
        codebook_id=codebook_manifest_id(codebooks),
        retrieval_mode="hard-negative",
        candidate_count=256,
    )


def test_decoder_round_trip_uses_only_receiver_allowed_inputs():
    codebooks = _codebooks()
    contexts = _contexts()
    session = _session(codebooks)
    encoding = SelectionEncoder(codebooks, channel_key=CHANNEL_KEY).encode(
        "receiver-visible round trip",
        contexts=contexts,
        session=session,
    )
    used_contexts = contexts[: len(encoding.chunks)]

    decoded = SelectionDecoder(codebooks, channel_key=CHANNEL_KEY).decode_text(
        encoding.bodies(),
        contexts=used_contexts,
        session=session,
    )

    assert decoded == "receiver-visible round trip"
    decoder_parameters = set(inspect.signature(SelectionDecoder.decode_bytes).parameters)
    assert decoder_parameters == {"self", "received_bodies", "contexts", "session"}
    assert not decoder_parameters & {
        "slot_queries",
        "metadata",
        "nonce",
        "message_bytes",
        "selected_values",
    }


def test_wrong_channel_key_fails_authentication():
    codebooks = _codebooks()
    contexts = _contexts()
    session = _session(codebooks)
    encoding = SelectionEncoder(codebooks, channel_key=CHANNEL_KEY).encode(
        "authenticated message",
        contexts=contexts,
        session=session,
    )

    with pytest.raises(SelectionDecodeError):
        SelectionDecoder(
            codebooks,
            channel_key="different-channel-key-at-least-16-bytes",
        ).decode_bytes(
            encoding.bodies(),
            contexts=contexts[: len(encoding.chunks)],
            session=session,
        )


def test_reordered_observations_fail_authentication():
    codebooks = _codebooks()
    contexts = _contexts()
    session = _session(codebooks)
    encoding = SelectionEncoder(codebooks, channel_key=CHANNEL_KEY).encode(
        "ordering is authenticated",
        contexts=contexts,
        session=session,
    )
    bodies = encoding.bodies()
    bodies[0], bodies[1] = bodies[1], bodies[0]

    with pytest.raises(SelectionDecodeError):
        SelectionDecoder(codebooks, channel_key=CHANNEL_KEY).decode_bytes(
            bodies,
            contexts=contexts[: len(encoding.chunks)],
            session=session,
        )


def test_session_manifest_contains_only_receiver_allowed_state(tmp_path):
    codebooks = _codebooks()
    contexts = _contexts(4)
    session = _session(codebooks)
    path = tmp_path / "session.json"

    write_session_manifest(path, session=session, contexts=contexts)
    raw = json.loads(path.read_text(encoding="utf-8"))
    restored_session, restored_contexts = read_session_manifest(path)

    assert set(raw) == {"session", "slots"}
    forbidden = {
        "plaintext",
        "message_bytes",
        "nonce",
        "selected_values",
        "slot_queries",
        "body_hashes",
    }
    serialized = json.dumps(raw)
    assert all(name not in serialized for name in forbidden)
    assert restored_session == session
    assert restored_contexts == contexts


def test_simulated_receiver_lags_preserve_slot_order_and_bounds():
    sender_events = [
        {"timestamp": 1000.0},
        {"timestamp": 1001.0},
        {"timestamp": 1002.0},
        {"timestamp": 1500.0},
    ]

    receiver_times = ordered_receiver_timestamps(
        sender_events,
        rng=random.Random(42),
        lag_min_seconds=10,
        lag_max_seconds=100,
    )

    assert receiver_times == sorted(receiver_times)
    assert len(receiver_times) == len(set(receiver_times))
    for sender_event, receiver_time in zip(sender_events, receiver_times):
        lag = receiver_time - sender_event["timestamp"]
        assert 10 <= lag <= 100
