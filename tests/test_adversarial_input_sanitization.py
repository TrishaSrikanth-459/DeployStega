from __future__ import annotations

from pathlib import Path

import numpy as np
import torch

from scripts import adversarial_evaluation as evaluation


normalize_routing_record = evaluation.normalize_routing_record


def test_normalizer_discards_encoder_identity_and_private_metadata(tmp_path):
    value = {
        "role": "sender",
        "epoch": 1,
        "artifact_class": "PullRequest",
        "identifier": ["owner", "repo", 1],
        "url": "https://github.com/owner/repo/pull/1",
        "timestamp": 100.0,
        "action_type": "edit",
        "semantic_text": "candidate body",
        "semantic_content_type": "NLS_HuffmanGPT2",
        "semantic_label": "nls_baseline_payload",
        "semantic_ref": "private-reference",
        "semantic_meaning": "private-meaning",
        "experiment_id": "source-specific-experiment",
        "metadata": [["encoder", "huffman"]],
    }

    record = normalize_routing_record(value, tmp_path / "trace.jsonl", 1)

    assert record is not None
    assert record.semantic_content_type == "PullRequest:edit"
    assert record.semantic_label is None
    assert record.semantic_ref is None
    assert record.semantic_meaning is None
    assert record.experiment_id is None
    assert record.metadata == ()


def test_semantic_prewarm_batches_unique_texts_and_reuses_cache(monkeypatch):
    calls = {"ppl": [], "kl": [], "embeddings": []}
    fast_hash_calls = []

    def fake_ppl(df, _cfg):
        calls["ppl"].append(df["text"].tolist())
        return np.ones(len(df)), np.ones(len(df), dtype=np.int32)

    def fake_kl(df, _cfg):
        calls["kl"].append(df["text"].tolist())
        return np.zeros(len(df))

    def fake_embeddings(df, _cfg):
        calls["embeddings"].append(df["text"].tolist())
        return np.ones((len(df), 3), dtype=np.float32)

    monkeypatch.setattr(evaluation.SEMANTIC_MODULE, "compute_ppl", fake_ppl)
    monkeypatch.setattr(evaluation.SEMANTIC_MODULE, "compute_kl", fake_kl)
    monkeypatch.setattr(evaluation.SEMANTIC_MODULE, "compute_embeddings", fake_embeddings)
    original_fast_hash = evaluation.SemanticFeatureExtractor._fast_hash_embedding

    def tracked_fast_hash(self, text, dim=128):
        fast_hash_calls.append(text)
        return original_fast_hash(self, text, dim)

    monkeypatch.setattr(
        evaluation.SemanticFeatureExtractor,
        "_fast_hash_embedding",
        tracked_fast_hash,
    )

    evaluation._SEMANTIC_PPL_CACHE.clear()
    evaluation._SEMANTIC_NTOK_CACHE.clear()
    evaluation._SEMANTIC_KL_CACHE.clear()
    evaluation._SEMANTIC_EMB_CACHE.clear()
    try:
        extractor = evaluation.SemanticFeatureExtractor(
            normalization_mode="raw",
            lm_revision="a" * 40,
            embedding_revision="b" * 40,
        )
        assert extractor.prewarm_texts(["longer text", "beta", "longer text"]) == 2
        assert calls == {
            "ppl": [["beta", "longer text"]],
            "kl": [["beta", "longer text"]],
            "embeddings": [["beta", "longer text"]],
        }

        assert extractor.prewarm_texts(["beta", "longer text"]) == 2
        assert len(calls["ppl"]) == 1
        assert len(calls["kl"]) == 1
        assert len(calls["embeddings"]) == 1

        controlled = evaluation.SemanticFeatureExtractor(
            normalization_mode="drop_lm_length",
        )
        assert controlled.prewarm_texts(["beta", "longer text"]) == 2
        assert fast_hash_calls == ["beta", "longer text"]
        assert len(calls["embeddings"]) == 1
    finally:
        evaluation._SEMANTIC_PPL_CACHE.clear()
        evaluation._SEMANTIC_NTOK_CACHE.clear()
        evaluation._SEMANTIC_KL_CACHE.clear()
        evaluation._SEMANTIC_EMB_CACHE.clear()


def test_masked_causal_nll_matches_reference_log_softmax():
    generator = torch.Generator().manual_seed(7)
    logits = torch.randn(2, 5, 11, generator=generator)
    input_ids = torch.tensor([[1, 2, 3, 4, 5], [5, 4, 3, 0, 0]])
    attention_mask = torch.tensor([[1, 1, 1, 1, 1], [1, 1, 1, 0, 0]])

    actual_nll, actual_counts = evaluation.SEMANTIC_MODULE.masked_causal_nll(
        logits,
        input_ids,
        attention_mask,
    )
    shift_logits = logits[:, :-1, :]
    shift_labels = input_ids[:, 1:]
    shift_attn = attention_mask[:, 1:]
    target_logp = torch.log_softmax(shift_logits, dim=-1).gather(
        -1,
        shift_labels.unsqueeze(-1),
    ).squeeze(-1)
    expected_counts = shift_attn.sum(dim=1).clamp(min=1)
    expected_nll = -(target_logp * shift_attn).sum(dim=1) / expected_counts

    assert torch.equal(actual_counts, expected_counts)
    assert torch.allclose(actual_nll, expected_nll, atol=1e-6, rtol=1e-6)


def test_lm_batch_ranges_limit_padded_token_volume():
    ranges = evaluation.SEMANTIC_MODULE.bounded_batch_ranges(
        [8, 12, 100, 510, 512],
        max_batch_size=8,
        max_tokens_per_batch=1024,
    )

    assert ranges == [(0, 3), (3, 5)]
    for start, end in ranges:
        padded_tokens = max([8, 12, 100, 510, 512][start:end]) * (end - start)
        assert padded_tokens <= 1024
