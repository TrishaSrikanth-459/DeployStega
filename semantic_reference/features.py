import json
import math
import random
from dataclasses import dataclass
from typing import List, Dict, Tuple

import numpy as np
import pandas as pd
import torch
from tqdm import tqdm
from transformers import AutoTokenizer, AutoModelForCausalLM
from sentence_transformers import SentenceTransformer

class Config:
    input_path: str = "data/benign.jsonl"
    out_features: str = "out/features.parquet"
    out_pairs: str = "out/pairs.parquet"
    lm_name: str = "gpt2"
    emb_name: str = "sentence-transformers/all-MiniLM-L6-v2"
    lm_revision: str | None = None
    emb_revision: str | None = None
    # I got the following constants from chat
    max_chars: int = 8000           
    ppl_max_tokens: int = 512
    kl_prefix_tokens: int = 32      
    batch_size_lm: int = 8
    max_tokens_per_lm_batch: int = 1024
    batch_size_emb: int = 64
    pair_samples_per_type: int = 100000
    seed: int = 42
    device: str = (
        "cuda"
        if torch.cuda.is_available()
        else "mps"
        if torch.backends.mps.is_available()
        else "cpu"
    )


_LM_COMPONENT_CACHE = {}
_EMBEDDING_MODEL_CACHE = {}


def _get_lm_components(cfg: Config):
    if not cfg.lm_revision:
        raise ValueError("Config.lm_revision must be an immutable model commit")
    key = (cfg.lm_name, cfg.lm_revision, cfg.device)
    cached = _LM_COMPONENT_CACHE.get(key)
    if cached is None:
        tok = AutoTokenizer.from_pretrained(cfg.lm_name, revision=cfg.lm_revision)
        if tok.pad_token is None:
            tok.pad_token = tok.eos_token
        lm = AutoModelForCausalLM.from_pretrained(
            cfg.lm_name,
            revision=cfg.lm_revision,
        ).to(cfg.device)
        lm.eval()
        cached = (tok, lm)
        _LM_COMPONENT_CACHE[key] = cached
    return cached


def _get_embedding_model(cfg: Config):
    if not cfg.emb_revision:
        raise ValueError("Config.emb_revision must be an immutable model commit")
    key = (cfg.emb_name, cfg.emb_revision, cfg.device)
    model = _EMBEDDING_MODEL_CACHE.get(key)
    if model is None:
        model = SentenceTransformer(
            cfg.emb_name,
            revision=cfg.emb_revision,
            device=cfg.device,
        )
        _EMBEDDING_MODEL_CACHE[key] = model
    return model


def load_jsonl(path: str, max_chars: int) -> pd.DataFrame:
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            obj = json.loads(line)
            text = (obj["text"] or "").replace("\x00", "").strip()
            if not text:
                continue
            if len(text) > max_chars:
                text = text[:max_chars]
            rows.append({"id": obj["id"], "type": obj["type"], "text": text})
    df = pd.DataFrame(rows).drop_duplicates(subset=["id"])
    df["type"] = df["type"].astype(str)
    return df


def masked_causal_nll(
    logits: torch.Tensor,
    input_ids: torch.Tensor,
    attention_mask: torch.Tensor,
) -> Tuple[torch.Tensor, torch.Tensor]:
    """Return per-sequence causal NLL without materializing full log-probabilities."""
    shift_logits = logits[:, :-1, :]
    shift_labels = input_ids[:, 1:]
    shift_attn = attention_mask[:, 1:]
    token_nll = torch.nn.functional.cross_entropy(
        shift_logits.reshape(-1, shift_logits.size(-1)),
        shift_labels.reshape(-1),
        reduction="none",
    ).reshape_as(shift_labels)
    token_counts = shift_attn.sum(dim=1).clamp(min=1)
    nll = (token_nll * shift_attn).sum(dim=1) / token_counts
    return nll, token_counts


def bounded_batch_ranges(
    token_lengths: List[int],
    max_batch_size: int,
    max_tokens_per_batch: int,
) -> List[Tuple[int, int]]:
    """Greedily bound padded-token volume while preserving row order."""
    ranges: List[Tuple[int, int]] = []
    start = 0
    while start < len(token_lengths):
        end = start
        max_length = 0
        while end < len(token_lengths) and end - start < max_batch_size:
            candidate_max = max(max_length, int(token_lengths[end]))
            candidate_size = end - start + 1
            if (
                end > start
                and candidate_max * candidate_size > max_tokens_per_batch
            ):
                break
            max_length = candidate_max
            end += 1
        ranges.append((start, end))
        start = end
    return ranges


def compute_ppl(df: pd.DataFrame, cfg: Config) -> Tuple[np.ndarray, np.ndarray]:
    tok, lm = _get_lm_components(cfg)

    ppls = np.zeros(len(df), dtype=np.float64)
    ntoks = np.zeros(len(df), dtype=np.int32)
    texts = df["text"].tolist()
    tokenized = tok(
        texts,
        truncation=True,
        max_length=cfg.ppl_max_tokens,
        add_special_tokens=True,
    )["input_ids"]
    batch_ranges = bounded_batch_ranges(
        [len(value) for value in tokenized],
        cfg.batch_size_lm,
        cfg.max_tokens_per_lm_batch,
    )

    with torch.no_grad():
        for start, end in tqdm(batch_ranges, desc="PPL"):
            batch = texts[start:end]
            enc = tok(
                batch,
                return_tensors="pt",
                padding=True,
                truncation=True,
                max_length=cfg.ppl_max_tokens,
            )
            input_ids = enc["input_ids"].to(cfg.device)
            attn = enc["attention_mask"].to(cfg.device)
            out = lm(input_ids=input_ids, attention_mask=attn)
            nll, token_counts = masked_causal_nll(out.logits, input_ids, attn)
            ppl = torch.exp(nll)
            ppls[start:end] = ppl.detach().cpu().numpy()
            ntoks[start:end] = token_counts.detach().cpu().numpy().astype(np.int32)
    return ppls, ntoks


def next_token_dist(lm, tok, texts: List[str], prefix_tokens: int, context: str, device: str) -> torch.Tensor:
    combined = []
    for t in texts:
        combined.append(context + t)
    enc = tok(combined, return_tensors="pt", padding=True, truncation=True,max_length=prefix_tokens + 64)
    input_ids = enc["input_ids"].to(device)
    attn = enc["attention_mask"].to(device)
    with torch.no_grad():
        out = lm(input_ids=input_ids, attention_mask=attn)
        logits = out.logits
    last_idx = attn.sum(dim=1) - 1 
    batch_indices = torch.arange(input_ids.size(0), device=device)
    last_logits = logits[batch_indices, last_idx, :]
    probs = torch.softmax(last_logits, dim=-1)
    return probs


def compute_kl(df: pd.DataFrame, cfg: Config) -> np.ndarray:
    tok, lm = _get_lm_components(cfg)
    C0 = ""
    C1 = "Text" # Text from github artifact
    kls = np.zeros(len(df), dtype=np.float64)
    eps = 1e-12
    with torch.no_grad():
        for start in tqdm(range(0, len(df), cfg.batch_size_lm), desc="KL"):
            batch = df.iloc[start:start + cfg.batch_size_lm]["text"].tolist()
            p0 = next_token_dist(lm, tok, batch, cfg.kl_prefix_tokens, C0, cfg.device)
            p1 = next_token_dist(lm, tok, batch, cfg.kl_prefix_tokens, C1, cfg.device)
            p0 = torch.clamp(p0, min=eps)
            p1 = torch.clamp(p1, min=eps)
            kl = (p0 * (p0.log() - p1.log())).sum(dim=1) 
            kls[start:start + len(batch)] = kl.detach().cpu().numpy()
    return kls


def compute_embeddings(df: pd.DataFrame, cfg: Config) -> np.ndarray:
    model = _get_embedding_model(cfg)
    texts = df["text"].tolist()
    embs = model.encode(texts, batch_size=cfg.batch_size_emb, show_progress_bar=True,normalize_embeddings=True, )
    return np.asarray(embs, dtype=np.float32)


def sample_pair_distances(df: pd.DataFrame, embs: np.ndarray, cfg: Config) -> pd.DataFrame:
    rng = random.Random(cfg.seed)
    out_rows = []
    for t, sub in df.groupby("type"):
        idxs = sub.index.to_list()
        n = len(idxs)
        if n < 2:
            continue
        m = min(cfg.pair_samples_per_type, n * (n - 1) // 2)
        for _ in tqdm(range(m), desc=f"Pairs {t}"):
            i, j = rng.sample(idxs, 2)
            d = 1.0 - float(np.dot(embs[i], embs[j]))
            out_rows.append({"type": t, "id1": df.at[i, "id"],"id2": df.at[j, "id"],"cos_dist": d})
    return pd.DataFrame(out_rows)
