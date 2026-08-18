#!/usr/bin/env python3
"""
Adversarial evaluation pipeline for DeployStega.

This script evaluates whether adversarial classifiers can distinguish benign
routing traces from covert routing traces under three capability classes:

    behavioral : timing/session/frequency/routing/topology features
    semantic   : semantic engineered features from semantic_reference/features.py,
                 or BERT when --classifier bert is used
    cross      : behavioral/routing + semantic engineered features

The reported empirical epsilon is computed as:

    epsilon = log((TPR + smoothing) / (FPR + smoothing))

The detection threshold is selected on a validation split at the target FPR,
then evaluated on a held-out test split. Splits are grouped by user/source key
to reduce leakage.
"""

from __future__ import annotations

import argparse
import csv
import functools
import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import unicodedata
import warnings
from datetime import datetime, timezone
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(SCRIPTS_DIR))

from runtime_env import apply_memory_limit, load_env_file  # noqa: E402

load_env_file(PROJECT_ROOT)
apply_memory_limit()

import joblib
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, auc, roc_curve
from sklearn.model_selection import train_test_split
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC

try:
    from tqdm import tqdm

    HAS_TQDM = True
except Exception:
    tqdm = None
    HAS_TQDM = False

try:
    import torch
    from torch.utils.data import Dataset, DataLoader
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    HAS_BERT = True
except Exception:
    torch = None
    Dataset = object
    DataLoader = None
    AutoTokenizer = None
    AutoModelForSequenceClassification = None
    HAS_BERT = False

from dataset.routing_trace_record import RoutingTraceRecord
from dataset.routing_trace_to_interaction import TimingPolicy, build_interaction_traces
from dataset.benign_dataset import BenignDataset

from features.behavioral.timing import TimingFeatureExtractor
from features.behavioral.session import SessionFeatureExtractor
from features.behavioral.transition import TransitionFeatureExtractor
from features.behavioral.frequency import FrequencyFeatureExtractor
from features.behavioral.revisit import RevisitFeatureExtractor

from features.routing.identifier_concentration import IdentifierConcentrationFeatureExtractor
from features.routing.role_asymmetry import RoleAsymmetryFeatureExtractor
from features.routing.shared_access import SharedAccessFeatureExtractor
from features.routing.shared_access_topology import SharedAccessTopologyFeatureExtractor

from features.extractor import FeatureExtractor
from features.pipeline import FeatureExtractionPipeline
from scripts.experiment_context import load_experiment_context
from scripts.semantic_disk_cache import SemanticCacheRecord, SemanticDiskCache


NUMERIC_STAT_COUNT = 12
# Names matching the order produced by numeric_stats().
NUMERIC_STAT_NAMES = ("count", "mean", "std", "min", "max", "p1", "p5", "p25", "p50", "p75", "p95", "p99")
# Substrings identifying pure text-length / count features. These are the trivial
# "source tells": a covert message that is shorter than benign cover is separable on
# these alone, regardless of semantics. The ablation re-runs without them to report
# the residual (genuinely semantic) detectability.
LENGTH_FEATURE_PATTERNS = ("mean_chars", "std_chars", "ntoks", "num_texts", "num_types", "pair_count")

# Only these raw fields can affect engineered features. Group identifiers are
# read separately for split assignment and are never copied into feature
# records. Everything else is reported as discarded input metadata.
FEATURE_INPUT_ALLOWED_FIELDS = {
    "role",
    "epoch",
    "artifact_class",
    "artifactClass",
    "identifier",
    "url",
    "timestamp",
    "action",
    "action_type",
    "actionType",
    "semantic_text",
}
BERT_FEATURE_INPUT_ALLOWED_FIELDS = {
    "semantic_text",
    "text",
    "body",
    "message",
    "content",
    "title",
    "artifact_class",
    "artifactClass",
    "action",
    "action_type",
    "event_type",
    "type",
}


def normalize_semantic_text_for_detection(text: Any) -> str:
    """Apply symmetric surface normalization before semantic diagnostics.

    This removes transport/source artifacts such as links, mentions, numeric IDs,
    hashes, and markdown scaffolding without using evaluation text or lexical
    allow/deny lists. The same transform is applied to benign and covert text.
    """
    if text is None:
        return ""
    value = str(text).replace("\x00", " ")
    value = re.sub(r"```.*?```", " ", value, flags=re.S)
    value = re.sub(r"`([^`]*)`", r"\1", value)
    value = re.sub(r"<!--.*?-->", " ", value, flags=re.S)
    value = re.sub(r"\[[^\]]{0,200}\]\((?:https?://|mailto:)[^)]+\)", " ", value, flags=re.I)
    value = re.sub(r"(?:https?://|mailto:|www\.)\S+", " ", value, flags=re.I)
    value = re.sub(r"@[A-Za-z0-9_.-]+", " ", value)
    value = re.sub(r"#[0-9]+", " ", value)
    value = re.sub(r"\b[0-9a-f]{7,40}\b", " ", value, flags=re.I)
    value = re.sub(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", " ", value, flags=re.I)
    value = re.sub(r"\bv?\d+(?:[._-]\d+)+(?:[A-Za-z0-9._-]*)?\b", " ", value)
    value = re.sub(r"\b\d+\b", " ", value)
    value = re.sub(r"[\*_~>|]+", " ", value)
    value = re.sub(r"[^A-Za-z\s'/-]", " ", value)
    value = re.sub(r"[-/]{2,}", " ", value)
    value = re.sub(r"\s+", " ", value).strip().lower()
    return value


# ----------------------------------------------------------------------
# Load semantic module from semantic_reference/features.py
# ----------------------------------------------------------------------
def load_semantic_module():
    semantic_path = PROJECT_ROOT / "semantic_reference" / "features.py"
    if not semantic_path.exists():
        raise FileNotFoundError(
            f"Could not find semantic feature code at {semantic_path}"
        )

    spec = importlib.util.spec_from_file_location("deploystega_semantic_code", semantic_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load module spec from {semantic_path}")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SEMANTIC_MODULE = load_semantic_module()


# ----------------------------------------------------------------------
# Semantic extractor wrapper around semantic_reference/features.py
# ----------------------------------------------------------------------
_SEMANTIC_PPL_CACHE: Dict[Tuple[str, str], float] = {}
_SEMANTIC_NTOK_CACHE: Dict[Tuple[str, str], int] = {}
_SEMANTIC_KL_CACHE: Dict[Tuple[str, str], float] = {}
_SEMANTIC_EMB_CACHE: Dict[Tuple[str, str], np.ndarray] = {}


def require_immutable_model_revision(value: str, label: str) -> str:
    revision = str(value or "").strip()
    if len(revision) != 40 or any(
        character not in "0123456789abcdef" for character in revision.casefold()
    ):
        raise ValueError(f"{label} must be an exact 40-character model commit")
    return revision


class SemanticFeatureExtractor(FeatureExtractor):
    """
    Adapter that computes semantic features from InteractionEvent.semantic_content
    using the functions in semantic_reference/features.py.
    """

    __slots__ = (
        "_cfg",
        "_ppl_cache",
        "_ntok_cache",
        "_kl_cache",
        "_emb_cache",
        "_cache_namespace",
        "_normalization_mode",
        "_disk_cache",
    )

    def __init__(
        self,
        normalization_mode: str = "raw",
        *,
        lm_revision: str = "",
        embedding_revision: str = "",
        semantic_cache_path: str = "",
    ):
        cfg = SEMANTIC_MODULE.Config()
        # Keep runtime somewhat sane for dataset-level extraction.
        cfg.pair_samples_per_type = min(getattr(cfg, "pair_samples_per_type", 100000), 2000)
        cfg.lm_revision = (
            require_immutable_model_revision(lm_revision, "semantic LM revision")
            if normalization_mode == "raw"
            else None
        )
        cfg.emb_revision = (
            require_immutable_model_revision(
                embedding_revision,
                "semantic embedding revision",
            )
            if normalization_mode in {"raw", "drop_lm"}
            else None
        )
        self._cfg = cfg
        self._ppl_cache = _SEMANTIC_PPL_CACHE
        self._ntok_cache = _SEMANTIC_NTOK_CACHE
        self._kl_cache = _SEMANTIC_KL_CACHE
        self._emb_cache = _SEMANTIC_EMB_CACHE
        self._cache_namespace = "|".join(
            (
                normalization_mode,
                cfg.lm_name,
                str(cfg.lm_revision or "none"),
                cfg.emb_name,
                str(cfg.emb_revision or "none"),
            )
        )
        self._normalization_mode = normalization_mode
        self._disk_cache = (
            SemanticDiskCache(Path(semantic_cache_path))
            if semantic_cache_path
            else None
        )

    @property
    def name(self) -> str:
        return "semantic"

    def _dataset_to_dataframe(self, dataset: BenignDataset) -> pd.DataFrame:
        rows: List[Dict[str, Any]] = []

        for trace_idx, trace in enumerate(dataset.traces()):
            for event_idx, event in enumerate(trace.events()):
                text = (event.semantic_content or "").replace("\x00", "").strip()
                if not text:
                    continue

                if len(text) > self._cfg.max_chars:
                    text = text[: self._cfg.max_chars]

                # Never trust source-supplied semantic type tags.  Earlier NLS
                # traces used the literal value ``NLS_HuffmanGPT2`` here, which
                # made encoder identity a direct feature.  Artifact class is the
                # first stable artifact ID inserted by routing conversion.
                artifact_class = (
                    str(event.artifact_ids[0])
                    if event.artifact_ids
                    else "unknown"
                )
                semantic_type = f"{artifact_class}:{event.action_type or 'unknown'}"
                rows.append(
                    {
                        "id": f"{trace_idx}:{event_idx}",
                        "type": str(semantic_type),
                        "text": text,
                    }
                )

        if not rows:
            return pd.DataFrame(columns=["id", "type", "text"])

        df = pd.DataFrame(rows).drop_duplicates(subset=["id"])
        df["type"] = df["type"].astype(str)
        return df

    def _zero_features(self) -> Dict[str, Any]:
        return {
            "num_texts": 0.0,
            "num_types": 0.0,
            "mean_chars": 0.0,
            "std_chars": 0.0,
            "ppl_mean": 0.0,
            "ppl_std": 0.0,
            "ppl_min": 0.0,
            "ppl_max": 0.0,
            "ntoks_mean": 0.0,
            "ntoks_std": 0.0,
            "kl_mean": 0.0,
            "kl_std": 0.0,
            "kl_min": 0.0,
            "kl_max": 0.0,
            "pair_count": 0.0,
            "pair_cos_mean": 0.0,
            "pair_cos_std": 0.0,
            "pair_cos_min": 0.0,
            "pair_cos_max": 0.0,
            "pair_by_type": {},
            "adjacent_cos_mean": 0.0,
            "adjacent_cos_std": 0.0,
            "adjacent_cos_min": 0.0,
            "adjacent_cos_max": 0.0,
            "adjacent_token_jaccard_mean": 0.0,
            "adjacent_token_jaccard_std": 0.0,
            "adjacent_mean_chars_delta": 0.0,
            "adjacent_ppl_delta_mean": 0.0,
            "adjacent_ppl_delta_std": 0.0,
        }

    def _fast_hash_embedding(self, text: str, dim: int = 128) -> np.ndarray:
        vec = np.zeros(dim, dtype=np.float32)
        tokens = normalize_semantic_text_for_detection(text).split()
        if not tokens:
            return vec
        for token in tokens:
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            raw = int.from_bytes(digest, "little")
            idx = raw % dim
            sign = 1.0 if ((raw >> 8) & 1) else -1.0
            vec[idx] += sign
        norm = float(np.linalg.norm(vec))
        if norm > 0.0:
            vec /= norm
        return vec

    def _cache_key(self, text: str) -> Tuple[str, str]:
        return self._cache_namespace, text

    def close(self) -> None:
        if self._disk_cache is not None:
            self._disk_cache.close()
            self._disk_cache = None

    def _cached_semantic_arrays(self, df: pd.DataFrame) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        texts = df["text"].tolist()
        unique_texts = list(dict.fromkeys(texts))

        if self._disk_cache is not None:
            for text, record in self._disk_cache.load_many(
                self._cache_namespace,
                unique_texts,
            ).items():
                key = self._cache_key(text)
                if record.ppl is not None:
                    self._ppl_cache[key] = record.ppl
                if record.ntok is not None:
                    self._ntok_cache[key] = record.ntok
                if record.kl is not None:
                    self._kl_cache[key] = record.kl
                if record.embedding is not None:
                    self._emb_cache[key] = record.embedding

        skip_lm = self._normalization_mode in {"drop_lm", "drop_lm_length"}
        if skip_lm:
            for text in unique_texts:
                key = self._cache_key(text)
                self._ppl_cache.setdefault(key, 0.0)
                self._ntok_cache.setdefault(key, 0)
                self._kl_cache.setdefault(key, 0.0)
        else:
            missing_lm = sorted(
                (
                    text
                    for text in unique_texts
                    if self._cache_key(text) not in self._ppl_cache
                    or self._cache_key(text) not in self._ntok_cache
                ),
                key=len,
            )
            if missing_lm:
                missing_df = pd.DataFrame({"id": [f"cache:{i}" for i in range(len(missing_lm))], "type": "cached", "text": missing_lm})
                ppls, ntoks = SEMANTIC_MODULE.compute_ppl(missing_df, self._cfg)
                for text, ppl, ntok in zip(missing_lm, ppls, ntoks):
                    key = self._cache_key(text)
                    self._ppl_cache[key] = float(ppl)
                    self._ntok_cache[key] = int(ntok)
                if self._disk_cache is not None:
                    self._disk_cache.upsert_many(
                        self._cache_namespace,
                        {
                            text: SemanticCacheRecord(ppl=float(ppl), ntok=int(ntok))
                            for text, ppl, ntok in zip(missing_lm, ppls, ntoks)
                        },
                    )

            missing_kl = sorted(
                (
                    text
                    for text in unique_texts
                    if self._cache_key(text) not in self._kl_cache
                ),
                key=len,
            )
            if missing_kl:
                missing_df = pd.DataFrame({"id": [f"cache:{i}" for i in range(len(missing_kl))], "type": "cached", "text": missing_kl})
                kls = SEMANTIC_MODULE.compute_kl(missing_df, self._cfg)
                for text, kl in zip(missing_kl, kls):
                    self._kl_cache[self._cache_key(text)] = float(kl)
                if self._disk_cache is not None:
                    self._disk_cache.upsert_many(
                        self._cache_namespace,
                        {
                            text: SemanticCacheRecord(kl=float(kl))
                            for text, kl in zip(missing_kl, kls)
                        },
                    )

        missing_emb = sorted(
            (
                text
                for text in unique_texts
                if self._cache_key(text) not in self._emb_cache
            ),
            key=len,
        )
        if missing_emb:
            if self._normalization_mode == "drop_lm_length":
                # In normalized mode, raw LM/length features are dropped before
                # training. Use a fast lexical semantic sketch for retained pair
                # distance features instead of spending hours on per-file encodes.
                for text in missing_emb:
                    self._emb_cache[self._cache_key(text)] = self._fast_hash_embedding(text)
            else:
                missing_df = pd.DataFrame({"id": [f"cache:{i}" for i in range(len(missing_emb))], "type": "cached", "text": missing_emb})
                embs = SEMANTIC_MODULE.compute_embeddings(missing_df, self._cfg)
                for text, emb in zip(missing_emb, embs):
                    self._emb_cache[self._cache_key(text)] = np.asarray(emb, dtype=np.float32)
                if self._disk_cache is not None:
                    self._disk_cache.upsert_many(
                        self._cache_namespace,
                        {
                            text: SemanticCacheRecord(
                                embedding=np.asarray(emb, dtype=np.float32)
                            )
                            for text, emb in zip(missing_emb, embs)
                        },
                    )

        keys = [self._cache_key(text) for text in texts]
        ppls = np.array([self._ppl_cache[key] for key in keys], dtype=np.float64)
        ntoks = np.array([self._ntok_cache[key] for key in keys], dtype=np.int32)
        kls = np.array([self._kl_cache[key] for key in keys], dtype=np.float64)
        embs = np.vstack([self._emb_cache[key] for key in keys]).astype(np.float32)
        return ppls, ntoks, kls, embs

    def prewarm_texts(self, texts: Iterable[str]) -> int:
        """Populate model-backed caches in one batch before per-trace extraction."""
        canonical_texts: List[str] = []
        for value in texts:
            text = str(value or "").replace("\x00", "").strip()
            if not text:
                continue
            if len(text) > self._cfg.max_chars:
                text = text[: self._cfg.max_chars]
            canonical_texts.append(text)

        unique_texts = list(dict.fromkeys(canonical_texts))
        if not unique_texts:
            return 0

        prewarm_df = pd.DataFrame(
            {
                "id": [f"prewarm:{i}" for i in range(len(unique_texts))],
                "type": "prewarm",
                "text": unique_texts,
            }
        )
        self._cached_semantic_arrays(prewarm_df)
        return len(unique_texts)

    def extract(self, dataset: BenignDataset) -> Tuple[Any, ...]:
        df = self._dataset_to_dataframe(dataset)
        if df.empty:
            return (self._zero_features(),)

        char_lengths = df["text"].str.len().to_numpy(dtype=float)

        ppls, ntoks, kls, embs = self._cached_semantic_arrays(df)
        pair_df = SEMANTIC_MODULE.sample_pair_distances(df, embs, self._cfg)

        features: Dict[str, Any] = {
            "num_texts": float(len(df)),
            "num_types": float(df["type"].nunique()),
            "mean_chars": float(np.mean(char_lengths)) if len(char_lengths) else 0.0,
            "std_chars": float(np.std(char_lengths)) if len(char_lengths) else 0.0,
            "ppl_mean": float(np.mean(ppls)) if len(ppls) else 0.0,
            "ppl_std": float(np.std(ppls)) if len(ppls) else 0.0,
            "ppl_min": float(np.min(ppls)) if len(ppls) else 0.0,
            "ppl_max": float(np.max(ppls)) if len(ppls) else 0.0,
            "ntoks_mean": float(np.mean(ntoks)) if len(ntoks) else 0.0,
            "ntoks_std": float(np.std(ntoks)) if len(ntoks) else 0.0,
            "kl_mean": float(np.mean(kls)) if len(kls) else 0.0,
            "kl_std": float(np.std(kls)) if len(kls) else 0.0,
            "kl_min": float(np.min(kls)) if len(kls) else 0.0,
            "kl_max": float(np.max(kls)) if len(kls) else 0.0,
            "pair_count": float(len(pair_df)),
            "pair_cos_mean": 0.0,
            "pair_cos_std": 0.0,
            "pair_cos_min": 0.0,
            "pair_cos_max": 0.0,
            "pair_by_type": {},
            "adjacent_cos_mean": 0.0,
            "adjacent_cos_std": 0.0,
            "adjacent_cos_min": 0.0,
            "adjacent_cos_max": 0.0,
            "adjacent_token_jaccard_mean": 0.0,
            "adjacent_token_jaccard_std": 0.0,
            "adjacent_mean_chars_delta": 0.0,
            "adjacent_ppl_delta_mean": 0.0,
            "adjacent_ppl_delta_std": 0.0,
        }

        if len(df) > 1:
            adjacent_cos = 1.0 - np.sum(embs[:-1] * embs[1:], axis=1)
            adjacent_cos = np.clip(adjacent_cos, 0.0, 2.0)
            features.update(
                {
                    "adjacent_cos_mean": float(np.mean(adjacent_cos)),
                    "adjacent_cos_std": float(np.std(adjacent_cos)),
                    "adjacent_cos_min": float(np.min(adjacent_cos)),
                    "adjacent_cos_max": float(np.max(adjacent_cos)),
                    "adjacent_mean_chars_delta": float(
                        np.mean(np.abs(np.diff(char_lengths)))
                    ),
                    "adjacent_ppl_delta_mean": float(
                        np.mean(np.abs(np.diff(ppls)))
                    ),
                    "adjacent_ppl_delta_std": float(
                        np.std(np.abs(np.diff(ppls)))
                    ),
                }
            )
            normalized_tokens = [
                set(normalize_semantic_text_for_detection(text).split())
                for text in df["text"].tolist()
            ]
            adjacent_jaccard = []
            for left, right in zip(normalized_tokens[:-1], normalized_tokens[1:]):
                union = left | right
                adjacent_jaccard.append(
                    len(left & right) / len(union) if union else 1.0
                )
            features["adjacent_token_jaccard_mean"] = float(
                np.mean(adjacent_jaccard)
            )
            features["adjacent_token_jaccard_std"] = float(
                np.std(adjacent_jaccard)
            )

        if len(pair_df) > 0:
            cos = pair_df["cos_dist"].to_numpy(dtype=float)
            features["pair_cos_mean"] = float(np.mean(cos))
            features["pair_cos_std"] = float(np.std(cos))
            features["pair_cos_min"] = float(np.min(cos))
            features["pair_cos_max"] = float(np.max(cos))

            by_type: Dict[str, Dict[str, float]] = {}
            for t, sub in pair_df.groupby("type"):
                vals = sub["cos_dist"].to_numpy(dtype=float)
                by_type[str(t)] = {
                    "count": float(len(vals)),
                    "mean": float(np.mean(vals)) if len(vals) else 0.0,
                    "std": float(np.std(vals)) if len(vals) else 0.0,
                }
            features["pair_by_type"] = by_type

        return (features,)


@dataclass(frozen=True)
class FileEntry:
    path: Path
    label: int
    group: str
    actor_ids: frozenset[str]
    repository_ids: frozenset[str]
    source_event_ids: frozenset[str]
    normalized_text_hashes: frozenset[str]
    carrier_id: str


@dataclass(frozen=True)
class TextSample:
    text: str
    context: str
    label: int
    group: str
    source_file: str


# ----------------------------------------------------------------------
# Argument parsing
# ----------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Adversarial evaluation for DeployStega")
    parser.add_argument(
        "--features",
        choices=["behavioral", "semantic", "cross"],
        required=True,
        help="Adversarial capability class to evaluate",
    )
    parser.add_argument(
        "--classifier",
        choices=["logistic", "rf", "svm", "bert"],
        required=True,
        help="Classifier type. Use bert only with --features semantic.",
    )
    parser.add_argument(
        "--bert-context",
        action="store_true",
        help="Use artifact/context text with BERT",
    )
    parser.add_argument(
        "--benign-dir",
        required=True,
        help="Directory containing benign JSONL datasets",
    )
    parser.add_argument(
        "--covert-dir",
        required=True,
        help="Directory containing covert JSONL datasets",
    )
    parser.add_argument(
        "--target-fpr",
        type=float,
        default=0.05,
        help="Target validation false-positive rate",
    )
    parser.add_argument(
        "--test-size",
        type=float,
        default=0.3,
        help="Fraction of grouped files reserved for held-out test",
    )
    parser.add_argument(
        "--validation-size",
        type=float,
        default=0.2,
        help="Fraction of train files reserved for threshold calibration",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Random seed",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default="results",
        help="Directory to save results",
    )
    parser.add_argument(
        "--manifest-path",
        type=str,
        default="experiments/experiment_manifest.json",
        help="Path to experiment manifest JSON",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=max(1, os.cpu_count() or 1),
        help="Parallel workers for engineered feature extraction",
    )
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="Disable progress bars",
    )
    parser.add_argument(
        "--max-samples",
        type=int,
        default=10000,
        help="Maximum text samples for BERT evaluation",
    )
    parser.add_argument(
        "--bert-epochs",
        type=int,
        default=3,
        help="BERT training epochs",
    )
    parser.add_argument(
        "--bert-batch-size",
        type=int,
        default=16,
        help="BERT training batch size",
    )
    parser.add_argument(
        "--bert-max-length",
        type=int,
        default=128,
        help="Maximum BERT token length",
    )
    parser.add_argument(
        "--bert-model-name",
        default="google-bert/bert-base-uncased",
        help="Exact Hugging Face model identifier for BERT evaluations",
    )
    parser.add_argument(
        "--bert-model-revision",
        help="Required immutable Hugging Face commit hash when --classifier bert is used",
    )
    parser.add_argument(
        "--user-key",
        type=str,
        default="role",
        help="How to group records into traces for behavioral features (supported: role, role_epoch)",
    )
    parser.add_argument(
        "--group-key",
        type=str,
        default="user_key",
        help="JSONL field used for grouped splitting",
    )
    parser.add_argument(
        "--strict-split-audit",
        action="store_true",
        help=(
            "Build actor-repository connected-component groups and fail if actor, "
            "repository, source event, or paired carrier identity crosses fit, "
            "validation, and test. Required for matched/capacity evidence."
        ),
    )
    parser.add_argument(
        "--epsilon-smoothing",
        type=float,
        default=1e-6,
        help="Smoothing for finite epsilon estimates",
    )
    parser.add_argument(
        "--preclassifier-normalization",
        choices=["raw", "drop_lm", "drop_lm_length"],
        default="raw",
        help=(
            "Prespecified observer view. 'raw' retains platform-visible length/LM "
            "features; controlled views drop the named feature families."
        ),
    )
    parser.add_argument(
        "--semantic-lm-revision",
        help="Immutable Hugging Face commit for the semantic LM (required by raw semantic views)",
    )
    parser.add_argument(
        "--semantic-embedding-revision",
        help="Immutable Hugging Face commit for the sentence embedding model",
    )
    parser.add_argument(
        "--semantic-cache-path",
        default="",
        help="Optional SQLite cache for deterministic semantic transforms",
    )
    parser.add_argument(
        "--max-files-per-class",
        type=int,
        help="Diagnostic/smoke limit applied deterministically within each class",
    )
    parser.add_argument(
        "--allow-schema-mismatch",
        action="store_true",
        help="Legacy diagnostic only: allow class-specific feature schemas",
    )
    return parser.parse_args()


# ----------------------------------------------------------------------
# File and split helpers
# ----------------------------------------------------------------------
def read_first_json_object(filepath: Path) -> Dict[str, Any]:
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                return json.loads(line)
    return {}


def file_has_routing_events(filepath: Path) -> bool:
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            if "epoch" in obj and ("identifier" in obj or "url" in obj):
                return True
    return False


def get_group_key_from_file(filepath: Path, group_key: str) -> str:
    if group_key:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                value = obj.get(group_key)
                if value is not None and str(value).strip():
                    return str(value)

    first = read_first_json_object(filepath)
    for key in ("experiment_id", "user_key", "source_user_key", "source_trace_id", "trace_id", "repo"):
        value = first.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return filepath.stem


_SPLIT_ENTITY_CACHE: Dict[Tuple[str, str, int, int], Dict[str, Any]] = {}


def _iter_file_events(filepath: Path) -> Iterable[Mapping[str, Any]]:
    with filepath.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                continue
            events = value.get("events") if isinstance(value.get("events"), list) else [value]
            for event in events:
                if isinstance(event, dict):
                    yield event


def _normalized_split_text_hash(value: Any) -> str:
    canonical = unicodedata.normalize(
        "NFKC",
        " ".join(str(value).replace("\x00", "").split()),
    ).casefold()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _github_repository_from_url(value: Any) -> Optional[str]:
    match = re.match(r"https?://github\.com/([^/]+/[^/#?]+)", str(value or ""), flags=re.I)
    if not match:
        return None
    repository = match.group(1)
    if repository.casefold().endswith(".git"):
        repository = repository[:-4]
    return repository.casefold()


def _split_entities_from_file(filepath: Path, group_key: str) -> Dict[str, Any]:
    stat = filepath.stat()
    cache_key = (str(filepath.resolve()), group_key, int(stat.st_size), int(stat.st_mtime_ns))
    cached = _SPLIT_ENTITY_CACHE.get(cache_key)
    if cached is not None:
        return cached

    primary_group = ""
    actors: set[str] = set()
    repositories: set[str] = set()
    source_events: set[str] = set()
    text_hashes: set[str] = set()
    for event in _iter_file_events(filepath):
        group_value = event.get(group_key) if group_key else None
        if group_value is not None and str(group_value).strip():
            primary_group = primary_group or str(group_value)
            actors.add(f"{group_key}:{group_value}")
        for key in ("actor_id", "user_key", "source_user_key"):
            value = event.get(key)
            if value is not None and str(value).strip():
                actors.add(f"{key}:{value}")
        repository_id = event.get("repository_id")
        if repository_id is not None and str(repository_id).strip():
            repositories.add(f"repository_id:{repository_id}")
        identifier = event.get("identifier")
        if isinstance(identifier, (list, tuple)) and identifier and str(identifier[0]).strip():
            repositories.add(f"identifier_root:{identifier[0]}")
        url_repository = _github_repository_from_url(event.get("url"))
        if url_repository:
            repositories.add(f"github_repository:{url_repository}")
        source_event = event.get("source_event_id_sha256")
        if source_event is not None and str(source_event).strip():
            source_events.add(str(source_event))
        for key in ("semantic_text", "text", "body", "message", "content", "title"):
            value = event.get(key)
            if value is not None and str(value).strip():
                text_hashes.add(_normalized_split_text_hash(value))
                break

    if not primary_group:
        primary_group = get_group_key_from_file(filepath, group_key)
    actors.add(f"primary_group:{primary_group}")
    result = {
        "group": primary_group,
        "actor_ids": frozenset(actors),
        "repository_ids": frozenset(repositories),
        "source_event_ids": frozenset(source_events),
        "normalized_text_hashes": frozenset(text_hashes),
        "carrier_id": filepath.name,
    }
    _SPLIT_ENTITY_CACHE[cache_key] = result
    return result


def _apply_actor_repository_components(entries: Sequence[FileEntry]) -> List[FileEntry]:
    """Join actors that share a repository or paired carrier into one split group."""

    groups = sorted({entry.group for entry in entries})
    parent = {group: group for group in groups}

    def find(value: str) -> str:
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(left: str, right: str) -> None:
        left_root, right_root = find(left), find(right)
        if left_root == right_root:
            return
        first, second = sorted((left_root, right_root))
        parent[second] = first

    for attribute in ("actor_ids", "repository_ids"):
        owners: Dict[str, List[str]] = defaultdict(list)
        for entry in entries:
            for value in getattr(entry, attribute):
                owners[value].append(entry.group)
        for values in owners.values():
            unique = sorted(set(values))
            for value in unique[1:]:
                union(unique[0], value)

    # Matched matrices use the same carrier filename in both classes. Connecting
    # those rows makes pair separation impossible even if one input omits metadata.
    carrier_owners: Dict[str, List[str]] = defaultdict(list)
    for entry in entries:
        carrier_owners[entry.carrier_id].append(entry.group)
    for values in carrier_owners.values():
        unique = sorted(set(values))
        for value in unique[1:]:
            union(unique[0], value)

    members: Dict[str, List[str]] = defaultdict(list)
    for group in groups:
        members[find(group)].append(group)
    component_name = {
        root: "actor_repository_component:"
        + hashlib.sha256("\x1f".join(sorted(values)).encode("utf-8")).hexdigest()
        for root, values in members.items()
    }
    return [replace(entry, group=component_name[find(entry.group)]) for entry in entries]


def build_file_entries(
    benign_dir: str,
    covert_dir: str,
    group_key: str,
    *,
    connect_repositories: bool = False,
) -> List[FileEntry]:
    benign_files = sorted(Path(benign_dir).glob("*.jsonl"))
    covert_files = sorted(Path(covert_dir).glob("*.jsonl"))

    if not benign_files:
        raise ValueError(f"No benign JSONL files found in {benign_dir}")
    if not covert_files:
        raise ValueError(f"No covert JSONL files found in {covert_dir}")

    filtered_benign_files = [path for path in benign_files if file_has_routing_events(path)]
    filtered_covert_files = [path for path in covert_files if file_has_routing_events(path)]

    skipped_benign = len(benign_files) - len(filtered_benign_files)
    skipped_covert = len(covert_files) - len(filtered_covert_files)
    if skipped_benign:
        print(f"Skipping {skipped_benign} benign files with no event rows")
    if skipped_covert:
        print(f"Skipping {skipped_covert} covert files with no event rows")

    if not filtered_benign_files:
        raise ValueError(f"No usable benign JSONL files found in {benign_dir}")
    if not filtered_covert_files:
        raise ValueError(f"No usable covert JSONL files found in {covert_dir}")

    entries: List[FileEntry] = []
    for label, paths in ((0, filtered_benign_files), (1, filtered_covert_files)):
        for path in paths:
            metadata = _split_entities_from_file(path, group_key)
            entries.append(FileEntry(path=path, label=label, **metadata))

    return _apply_actor_repository_components(entries) if connect_repositories else entries


def audit_split_boundaries(
    fit_entries: Sequence[FileEntry],
    validation_entries: Sequence[FileEntry],
    test_entries: Sequence[FileEntry],
    *,
    enforce: bool,
    recurrent_text_policy: str = "fatal",
) -> Dict[str, Any]:
    if recurrent_text_policy not in {"fatal", "diagnostic"}:
        raise ValueError(
            "recurrent_text_policy must be one of {'fatal', 'diagnostic'}"
        )
    partitions = {
        "fit": list(fit_entries),
        "validation": list(validation_entries),
        "test": list(test_entries),
    }
    entity_attributes = {
        "actor": "actor_ids",
        "repository": "repository_ids",
        "source_event": "source_event_ids",
        "normalized_text": "normalized_text_hashes",
        "carrier": "carrier_id",
    }
    entities: Dict[str, Dict[str, set[str]]] = {}
    missing = {"actor": 0, "repository": 0, "source_event": 0}
    for entity, attribute in entity_attributes.items():
        entities[entity] = {}
        for partition, entries in partitions.items():
            values: set[str] = set()
            for entry in entries:
                raw = getattr(entry, attribute)
                if isinstance(raw, str):
                    values.add(raw)
                else:
                    values.update(raw)
            entities[entity][partition] = values
    for entry in [value for entries in partitions.values() for value in entries]:
        if not entry.actor_ids:
            missing["actor"] += 1
        if not entry.repository_ids:
            missing["repository"] += 1
        if not entry.source_event_ids:
            missing["source_event"] += 1

    pairs = (("fit", "validation"), ("fit", "test"), ("validation", "test"))
    intersections = {
        entity: {
            f"{left}_vs_{right}": len(values[left] & values[right])
            for left, right in pairs
        }
        for entity, values in entities.items()
    }
    # Partition-unique text is an observable property of an arm, not leakage.
    # Apply the paired-text rule only to exact normalized text that actually
    # recurs across detector partitions; otherwise generative baselines are
    # rejected merely for generating new text.
    cross_partition_text_hashes = set().union(
        *(
            entities["normalized_text"][left]
            & entities["normalized_text"][right]
            for left, right in pairs
        )
    )
    normalized_text_label_balance: Dict[str, Dict[str, Any]] = {}
    for partition, entries in partitions.items():
        counts: Dict[str, Dict[int, int]] = defaultdict(lambda: {0: 0, 1: 0})
        for entry in entries:
            for text_hash in entry.normalized_text_hashes:
                counts[text_hash][entry.label] += 1
        imbalanced = {
            text_hash: {"benign_files": values[0], "covert_files": values[1]}
            for text_hash, values in counts.items()
            if text_hash in cross_partition_text_hashes and values[0] != values[1]
        }
        normalized_text_label_balance[partition] = {
            "unique_hashes": len(counts),
            "cross_partition_hashes": len(set(counts) & cross_partition_text_hashes),
            "imbalanced_hashes": len(imbalanced),
            "sample": dict(sorted(imbalanced.items())[:10]),
        }
    fatal_entities = ("actor", "repository", "source_event", "carrier")
    violations = [
        f"{entity}:{pair}:{count}"
        for entity in fatal_entities
        for pair, count in intersections[entity].items()
        if count
    ]
    if enforce:
        violations.extend(
            f"missing_{entity}_metadata:{count}"
            for entity, count in missing.items()
            if count
        )
        if recurrent_text_policy == "fatal":
            violations.extend(
                f"normalized_text_label_imbalance:{partition}:{value['imbalanced_hashes']}"
                for partition, value in normalized_text_label_balance.items()
                if value["imbalanced_hashes"]
            )
    report = {
        "schema_version": 1,
        "policy": (
            "actor_repository_connected_components_fail_closed"
            if enforce
            else "legacy_group_key_diagnostic"
        ),
        "enforced": bool(enforce),
        "partition_files": {name: len(values) for name, values in partitions.items()},
        "partition_groups": {
            name: len({entry.group for entry in values})
            for name, values in partitions.items()
        },
        "missing_metadata_files": missing,
        "cross_partition_intersections": intersections,
        "normalized_text_label_balance": normalized_text_label_balance,
        "normalized_text_overlap_is_fatal": False,
        "normalized_text_label_imbalance_policy": recurrent_text_policy,
        "normalized_text_label_imbalance_is_fatal": (
            bool(enforce) and recurrent_text_policy == "fatal"
        ),
        "normalized_text_balance_scope": "cross_partition_recurrence_only",
        "normalized_text_rationale": (
            "Exact normalized text recurrence is always measured. For a text-preserving "
            "arm, per-partition label imbalance is fatal because the paired benign and "
            "covert files must contain identical text sets. For a declared text-generating "
            "arm, recurrence is an observable property of the frozen channel distribution, "
            "not source-corpus or identity leakage; it is reported without suppressing the "
            "channel signal. Actor, repository, source-event, and carrier intersections "
            "remain fail-closed for every arm."
        ),
        "violations": violations,
        "status": "pass" if not violations else "fail",
    }
    if violations and enforce:
        raise ValueError("strict split leakage audit failed: " + ", ".join(violations))
    return report


def split_entries_by_group(
    entries: Sequence[FileEntry],
    test_size: float,
    seed: int,
    split_name: str,
) -> Tuple[List[FileEntry], List[FileEntry]]:
    groups: Dict[str, List[FileEntry]] = defaultdict(list)
    for entry in entries:
        groups[entry.group].append(entry)

    group_items = list(groups.items())
    if len(group_items) < 2:
        raise ValueError(f"{split_name}: need at least 2 groups for grouped split")

    rng = np.random.default_rng(seed)
    labels = sorted({entry.label for entry in entries})
    single_label_groups = all(len({entry.label for entry in group_entries}) == 1 for _, group_entries in group_items)

    if single_label_groups and len(labels) > 1:
        by_label: Dict[int, List[Tuple[str, List[FileEntry]]]] = defaultdict(list)
        for name, group_entries in group_items:
            by_label[group_entries[0].label].append((name, group_entries))

        train_entries = []
        test_entries = []
        for label in labels:
            label_groups = by_label[label]
            if len(label_groups) < 2:
                raise ValueError(
                    f"{split_name}: need at least 2 groups for label {label}; "
                    "use more files/groups or a different --group-key."
                )
            shuffled = label_groups[:]
            rng.shuffle(shuffled)
            n_test = int(round(len(shuffled) * test_size))
            n_test = min(len(shuffled) - 1, max(1, n_test))
            for _name, group_entries in shuffled[:n_test]:
                test_entries.extend(group_entries)
            for _name, group_entries in shuffled[n_test:]:
                train_entries.extend(group_entries)

        return sorted(train_entries, key=lambda e: str(e.path)), sorted(test_entries, key=lambda e: str(e.path))

    target_test_groups = max(1, int(round(len(group_items) * test_size)))
    label_totals = {label: sum(1 for e in entries if e.label == label) for label in labels}

    best_split: Optional[Tuple[List[FileEntry], List[FileEntry]]] = None
    best_score = float("inf")

    for _ in range(1000):
        shuffled = group_items[:]
        rng.shuffle(shuffled)

        test_group_names = {name for name, _ in shuffled[:target_test_groups]}
        train_entries: List[FileEntry] = []
        test_entries: List[FileEntry] = []

        for name, group_entries in shuffled:
            if name in test_group_names:
                test_entries.extend(group_entries)
            else:
                train_entries.extend(group_entries)

        train_labels = {e.label for e in train_entries}
        test_labels = {e.label for e in test_entries}

        if train_labels == {0, 1} and test_labels == {0, 1}:
            test_counts = {label: sum(1 for e in test_entries if e.label == label) for label in labels}
            score = abs(len(test_entries) - round(len(entries) * test_size))
            for label in labels:
                desired = round(label_totals[label] * test_size)
                score += 10 * abs(test_counts[label] - desired)
            if score < best_score:
                best_score = score
                best_split = (train_entries, test_entries)
            continue

        score = abs(len(test_entries) - round(len(entries) * test_size))
        score += 1000 if train_labels != {0, 1} else 0
        score += 1000 if test_labels != {0, 1} else 0
        if score < best_score:
            best_score = score
            best_split = (train_entries, test_entries)

    if best_split is None:
        raise ValueError(f"{split_name}: could not construct grouped split")

    train_entries, test_entries = best_split
    if {e.label for e in train_entries} == {0, 1} and {e.label for e in test_entries} == {0, 1}:
        return sorted(train_entries, key=lambda e: str(e.path)), sorted(test_entries, key=lambda e: str(e.path))

    raise ValueError(
        f"{split_name}: grouped split could not preserve both classes in train and test. "
        f"train_labels={sorted({e.label for e in train_entries})}, "
        f"test_labels={sorted({e.label for e in test_entries})}. "
        "Use more files/groups or a different --group-key."
    )


def labels_from_entries(entries: Sequence[FileEntry]) -> np.ndarray:
    return np.array([e.label for e in entries], dtype=int)


def input_sanitization_report(
    entries: Sequence[FileEntry],
    *,
    allowed_fields: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    allowed = set(allowed_fields or FEATURE_INPUT_ALLOWED_FIELDS)
    observed: Dict[str, int] = defaultdict(int)
    discarded: Dict[str, int] = defaultdict(int)
    for entry in entries:
        with entry.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                value = json.loads(line)
                if not isinstance(value, dict):
                    continue
                events = value.get("events") if isinstance(value.get("events"), list) else [value]
                for event in events:
                    if not isinstance(event, dict):
                        continue
                    for key in event:
                        observed[key] += 1
                        if key not in allowed:
                            discarded[key] += 1
    return {
        "policy": "explicit_allowlist",
        "allowed_fields": sorted(allowed),
        "observed_field_counts": dict(sorted(observed.items())),
        "discarded_field_counts": dict(sorted(discarded.items())),
    }


# ----------------------------------------------------------------------
# Engineered feature extraction
# ----------------------------------------------------------------------
def get_extractors(
    feature_set: str,
    normalization_mode: str = "raw",
    *,
    semantic_lm_revision: str = "",
    semantic_embedding_revision: str = "",
    semantic_cache_path: str = "",
) -> list:
    behavioral = [
        TimingFeatureExtractor(),
        SessionFeatureExtractor(),
        TransitionFeatureExtractor(),
        FrequencyFeatureExtractor(),
        RevisitFeatureExtractor(),
        IdentifierConcentrationFeatureExtractor(),
        RoleAsymmetryFeatureExtractor(),
        SharedAccessFeatureExtractor(),
        SharedAccessTopologyFeatureExtractor(),
    ]

    if feature_set == "behavioral":
        return behavioral

    semantic = [
        SemanticFeatureExtractor(
            normalization_mode=normalization_mode,
            lm_revision=semantic_lm_revision,
            embedding_revision=semantic_embedding_revision,
            semantic_cache_path=semantic_cache_path,
        )
    ]

    if feature_set == "semantic":
        return semantic
    if feature_set == "cross":
        return behavioral + semantic

    raise ValueError(f"Unknown feature set: {feature_set}")


def parse_timestamp_value(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return float(raw)
        except Exception:
            pass

        iso_value = raw.replace(" UTC", "+00:00")
        if iso_value.endswith("Z"):
            iso_value = iso_value[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(iso_value).timestamp()
        except Exception:
            pass

        for fmt in ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
            try:
                dt = datetime.strptime(raw, fmt)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                continue
    return None


def normalize_routing_record(obj: Dict[str, Any], filepath: Path, lineno: int) -> Optional[RoutingTraceRecord]:
    if not isinstance(obj, dict):
        raise TypeError(f"JSONL line {lineno} in {filepath} must be an object")

    # Traces can start with lightweight metadata/header rows that carry run
    # metadata (repo, role, experiment_id, epoch) but are not routing events.
    # Keep strict validation for event-like rows, but skip headers so one
    # metadata line does not drop the whole file from engineered ablations.
    event_markers = ("url", "identifier", "artifact_class", "artifactClass", "action", "action_type", "actionType", "text", "semantic_text")
    if not any(key in obj for key in event_markers):
        return None

    role = str(obj.get("role") or "user").strip().lower()
    if role not in {"sender", "receiver", "user"}:
        role = "user"

    epoch_raw = obj.get("epoch")
    if epoch_raw is None:
        raise ValueError(f"Missing epoch on line {lineno} in {filepath}")
    try:
        epoch = int(epoch_raw)
    except Exception as exc:
        raise ValueError(f"Invalid epoch on line {lineno} in {filepath}: {epoch_raw}") from exc
    if epoch < 0:
        raise ValueError(f"Invalid epoch on line {lineno} in {filepath}: {epoch_raw}")

    artifact_class = obj.get("artifact_class") or obj.get("artifactClass") or "Repository"
    artifact_class = str(artifact_class).strip() or "Repository"

    identifier_raw = obj.get("identifier", obj.get("repo"))
    if isinstance(identifier_raw, tuple):
        identifier = identifier_raw
    elif isinstance(identifier_raw, list):
        identifier = tuple(identifier_raw)
    elif identifier_raw is not None:
        identifier = (identifier_raw,)
    else:
        raise ValueError(f"Missing identifier on line {lineno} in {filepath}")

    url = obj.get("url")
    if url is None:
        raise ValueError(f"Missing url on line {lineno} in {filepath}")
    url = str(url).strip()
    if not url:
        raise ValueError(f"Empty url on line {lineno} in {filepath}")

    # Arbitrary source metadata is not part of the declared observer contract.
    # Structural fields are reconstructed by routing_trace_to_interaction.py.
    metadata: Tuple[Any, ...] = ()

    action_type = str(
        obj.get("action_type") or obj.get("actionType") or obj.get("action") or "route_access"
    ).strip() or "route_access"

    return RoutingTraceRecord(
        role=role,
        epoch=epoch,
        artifact_class=artifact_class,
        identifier=identifier,
        url=url,
        experiment_id=None,
        timestamp=parse_timestamp_value(obj.get("timestamp")),
        action_type=action_type,
        metadata=metadata,
        semantic_text=obj.get("semantic_text"),
        semantic_meaning=None,
        semantic_ref=None,
        semantic_label=None,
        semantic_content_type=f"{artifact_class}:{action_type}",
    )


def load_normalized_routing_records(filepath: Path) -> Tuple[RoutingTraceRecord, ...]:
    records: List[RoutingTraceRecord] = []
    with open(filepath, "r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception as exc:
                raise ValueError(f"Invalid JSON on line {lineno} in {filepath}") from exc
            record = normalize_routing_record(obj, filepath, lineno)
            if record is not None:
                records.append(record)

    if not records:
        raise ValueError(f"No routing trace records found in {filepath}")
    return tuple(records)


def prewarm_semantic_feature_cache(
    entries: Sequence[FileEntry],
    extractors: Sequence[Any],
) -> Dict[str, Any]:
    """Batch fixed semantic transforms without fitting on split membership."""
    semantic_extractors = [
        extractor
        for extractor in extractors
        if isinstance(extractor, SemanticFeatureExtractor)
    ]
    if not semantic_extractors:
        return {
            "enabled": False,
            "unique_texts": 0,
            "files_scanned": 0,
            "errors": [],
        }

    texts: List[str] = []
    errors: List[str] = []
    files_scanned = 0
    for entry in entries:
        try:
            records = load_normalized_routing_records(entry.path)
        except Exception as exc:
            errors.append(f"Error prewarming {entry.path}: {exc}")
            continue
        files_scanned += 1
        texts.extend(
            str(record.semantic_text)
            for record in records
            if record.semantic_text is not None
        )

    unique_texts = 0
    for extractor in semantic_extractors:
        unique_texts = max(unique_texts, extractor.prewarm_texts(texts))

    report = {
        "enabled": True,
        "unique_texts": unique_texts,
        "files_scanned": files_scanned,
        "errors": errors,
        "scope": "fixed feature transform only; no fitted corpus statistics",
    }
    print(
        "Semantic cache prewarm: "
        f"{unique_texts} unique texts from {files_scanned} files"
    )
    return report


def load_feature_set_from_file(
    filepath: Path,
    extractors: Sequence[Any],
    timing_policy: Optional[TimingPolicy],
    user_key: str,
):
    records = load_normalized_routing_records(filepath)

    effective_user_key = user_key
    traces_by_user = build_interaction_traces(
        records=records,
        user_key=effective_user_key,
        timing_policy=timing_policy,
    )
    traces = list(traces_by_user.values())
    if not traces:
        raise ValueError(f"No traces found in {filepath}")

    dataset = BenignDataset(traces)
    pipeline = FeatureExtractionPipeline(extractors)
    return pipeline.run(dataset)

def process_feature_entries(
    entries: Sequence[FileEntry],
    extractors: Sequence[Any],
    timing_policy: Optional[TimingPolicy],
    user_key: str,
    workers: int,
    use_progress: bool,
    desc: str,
) -> Tuple[List[FileEntry], List[Any], List[str]]:
    worker_func = functools.partial(
        load_feature_set_from_file,
        extractors=extractors,
        timing_policy=timing_policy,
        user_key=user_key,
    )

    ok_entries: List[FileEntry] = []
    feature_sets: List[Any] = []
    errors: List[str] = []

    if workers <= 1:
        iterator = entries
        if use_progress and HAS_TQDM:
            iterator = tqdm(entries, desc=desc)
        for entry in iterator:
            try:
                feature_sets.append(worker_func(entry.path))
                ok_entries.append(entry)
            except Exception as e:
                msg = f"Error processing {entry.path}: {e}"
                print(msg)
                errors.append(msg)
        return ok_entries, feature_sets, errors

    import concurrent.futures

    with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as executor:
        future_to_entry = {executor.submit(worker_func, entry.path): entry for entry in entries}
        futures = list(future_to_entry.keys())

        iterator = concurrent.futures.as_completed(futures)
        if use_progress and HAS_TQDM:
            iterator = tqdm(iterator, total=len(futures), desc=desc)

        for future in iterator:
            entry = future_to_entry[future]
            try:
                feature_sets.append(future.result())
                ok_entries.append(entry)
            except Exception as e:
                msg = f"Error processing {entry.path}: {e}"
                print(msg)
                errors.append(msg)

    return ok_entries, feature_sets, errors


def safe_float(value: Any) -> Optional[float]:
    try:
        parsed = float(value)
        if math.isnan(parsed) or math.isinf(parsed):
            return None
        return parsed
    except Exception:
        return None


def numeric_stats(values: Iterable[Any]) -> List[float]:
    cleaned = [safe_float(v) for v in values]
    arr = np.array([v for v in cleaned if v is not None], dtype=float)

    if arr.size == 0:
        return [0.0] * NUMERIC_STAT_COUNT

    return [
        float(arr.size),
        float(np.mean(arr)),
        float(np.std(arr)),
        float(np.min(arr)),
        float(np.max(arr)),
        float(np.percentile(arr, 1)),
        float(np.percentile(arr, 5)),
        float(np.percentile(arr, 25)),
        float(np.percentile(arr, 50)),
        float(np.percentile(arr, 75)),
        float(np.percentile(arr, 95)),
        float(np.percentile(arr, 99)),
    ]


def flatten_dict_keys(d: Dict[str, Any], prefix: Tuple[str, ...] = ()) -> List[Tuple[str, ...]]:
    keys: List[Tuple[str, ...]] = []
    for key in sorted(d.keys()):
        value = d[key]
        next_prefix = prefix + (str(key),)
        if isinstance(value, dict):
            keys.extend(flatten_dict_keys(value, next_prefix))
        else:
            keys.append(next_prefix)
    return keys


def get_nested_value(d: Dict[str, Any], path: Tuple[str, ...]) -> Any:
    cur: Any = d
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return 0.0
        cur = cur[key]
    return cur


def infer_feature_type(vals: Sequence[Any]) -> Optional[str]:
    if not vals:
        return None
    first = vals[0]
    if isinstance(first, (int, float, np.integer, np.floating)):
        return "numeric"
    if isinstance(first, tuple):
        return "tuple"
    if isinstance(first, dict):
        return "dict"
    return None


def update_schema(schema: Dict[str, Dict[str, Any]], feature_set: Any) -> None:
    for name in sorted(feature_set.names()):
        vals = feature_set.get(name)
        if not vals:
            continue

        kind = infer_feature_type(vals)
        if kind is None:
            warnings.warn(f"Skipping unsupported feature {name} of type {type(vals[0])}")
            continue

        if name not in schema:
            schema[name] = {"kind": kind}

        if schema[name]["kind"] != kind:
            warnings.warn(
                f"Feature {name} changed type from {schema[name]['kind']} to {kind}; keeping first type."
            )
            continue

        if kind == "tuple":
            current_len = int(schema[name].get("tuple_len", 0))
            observed_len = max((len(v) for v in vals if isinstance(v, tuple)), default=0)
            schema[name]["tuple_len"] = max(current_len, observed_len)

        elif kind == "dict":
            keys = set(tuple(k) for k in schema[name].get("keys", []))
            for item in vals:
                if isinstance(item, dict):
                    keys.update(flatten_dict_keys(item))
            schema[name]["keys"] = sorted(keys)


def build_schema(feature_sets: Sequence[Any]) -> Dict[str, Dict[str, Any]]:
    schema: Dict[str, Dict[str, Any]] = {}
    for feature_set in feature_sets:
        update_schema(schema, feature_set)
    if not schema:
        raise ValueError("No usable features extracted")
    return schema


def assert_class_schema_parity(
    feature_sets: Sequence[Any],
    labels: Sequence[int],
) -> Dict[str, Any]:
    by_class: Dict[int, List[Any]] = defaultdict(list)
    for feature_set, label in zip(feature_sets, labels):
        by_class[int(label)].append(feature_set)
    if set(by_class) != {0, 1}:
        raise ValueError("schema parity requires both benign and covert feature sets")
    benign_schema = build_schema(by_class[0])
    covert_schema = build_schema(by_class[1])
    benign_names = feature_vector_names(benign_schema)
    covert_names = feature_vector_names(covert_schema)
    benign_only = sorted(set(benign_names) - set(covert_names))
    covert_only = sorted(set(covert_names) - set(benign_names))
    return {
        "matched": not benign_only and not covert_only,
        "benign_feature_count": len(benign_names),
        "covert_feature_count": len(covert_names),
        "benign_only": benign_only,
        "covert_only": covert_only,
    }


def build_fit_only_schema(
    fit_sets: Sequence[Any],
    fit_labels: Sequence[int],
    *,
    allow_schema_mismatch: bool = False,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Learn all data-dependent feature coordinates from the fit partition only."""

    parity = assert_class_schema_parity(fit_sets, fit_labels)
    if not parity["matched"] and not allow_schema_mismatch:
        raise ValueError(
            "benign/covert fit feature schemas differ; source or construction leakage is present: "
            + json.dumps(parity, sort_keys=True)
        )
    return build_schema(fit_sets), parity


def feature_set_to_vector(feature_set: Any, schema: Dict[str, Dict[str, Any]]) -> np.ndarray:
    feature_names = set(feature_set.names())
    vector_parts: List[float] = []

    for name in sorted(schema.keys()):
        spec = schema[name]
        vals = feature_set.get(name) if name in feature_names else []
        kind = spec["kind"]

        if kind == "numeric":
            vector_parts.extend(numeric_stats(vals))

        elif kind == "tuple":
            tuple_len = int(spec.get("tuple_len", 0))
            for i in range(tuple_len):
                component_values = []
                for v in vals:
                    if isinstance(v, tuple) and len(v) > i:
                        component_values.append(v[i])
                vector_parts.extend(numeric_stats(component_values))

        elif kind == "dict":
            keys = [tuple(k) for k in spec.get("keys", [])]
            for key_path in keys:
                key_values = []
                for item in vals:
                    if isinstance(item, dict):
                        key_values.append(get_nested_value(item, key_path))
                parsed = [safe_float(v) for v in key_values]
                parsed = [v for v in parsed if v is not None]
                vector_parts.append(float(np.mean(parsed)) if parsed else 0.0)

        else:
            raise ValueError(f"Unsupported schema kind: {kind}")

    arr = np.array(vector_parts, dtype=float)
    return np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)


def vectorize_feature_sets(feature_sets: Sequence[Any], schema: Dict[str, Dict[str, Any]]) -> np.ndarray:
    vectors = [feature_set_to_vector(fs, schema) for fs in feature_sets]
    if not vectors:
        raise ValueError("No feature vectors produced")
    return np.vstack(vectors)


# ----------------------------------------------------------------------
# Classifiers and metrics
# ----------------------------------------------------------------------
def get_classifier(name: str, random_state: int):
    if name == "logistic":
        return make_pipeline(
            StandardScaler(),
            LogisticRegression(max_iter=5000, random_state=random_state, class_weight="balanced"),
        )
    if name == "rf":
        return RandomForestClassifier(
            n_estimators=300,
            random_state=random_state,
            class_weight="balanced",
            n_jobs=-1,
        )
    if name == "svm":
        return make_pipeline(
            StandardScaler(),
            SVC(probability=True, random_state=random_state, class_weight="balanced"),
        )
    raise ValueError(f"Unknown classifier: {name}")


def choose_threshold_at_target_fpr(
    y_true: np.ndarray,
    y_scores: np.ndarray,
    target_fpr: float,
) -> Tuple[float, float, float]:
    fpr, tpr, thresholds = roc_curve(y_true, y_scores)
    n_neg = int(np.sum(np.asarray(y_true) == 0))
    effective_target_fpr = max(float(target_fpr), 1.0 / n_neg) if n_neg else float(target_fpr)

    candidates = np.where(fpr <= effective_target_fpr)[0]
    if len(candidates) == 0:
        idx = int(np.argmin(np.abs(fpr - effective_target_fpr)))
    else:
        idx = int(candidates[np.argmax(tpr[candidates])])

    threshold = float(thresholds[idx])
    # sklearn appends +inf; picking the (FPR=0, TPR=0) point yields a threshold
    # no finite score can reach, so test FPR/TPR are always 0 and epsilon collapses.
    if not np.isfinite(threshold):
        finite_scores = y_scores[np.isfinite(y_scores)]
        threshold = float(np.max(finite_scores) + 1e-6) if len(finite_scores) else 1.0

    return threshold, float(fpr[idx]), float(tpr[idx])


def choose_non_degenerate_threshold(y_true: np.ndarray, y_scores: np.ndarray) -> Tuple[float, float, float, bool]:
    y_true = np.asarray(y_true, dtype=int)
    y_scores = np.asarray(y_scores, dtype=float)
    finite_scores = np.sort(np.unique(y_scores[np.isfinite(y_scores)]))
    if len(finite_scores) < 2:
        threshold = float(np.nextafter(finite_scores[0], -np.inf)) if len(finite_scores) else 0.5
        metrics = evaluate_threshold(y_true, y_scores, threshold, 1e-6)
        return threshold, metrics["actual_fpr"], metrics["tpr"], False

    candidates = []
    candidates.append(float(np.nextafter(finite_scores[-1], -np.inf)))
    for low, high in zip(finite_scores[:-1], finite_scores[1:]):
        candidates.append(float((low + high) / 2.0))
    candidates.append(float(np.nextafter(finite_scores[0], np.inf)))

    prevalence = float(np.mean(y_true == 1)) if len(y_true) else 0.5
    best = None
    for threshold in candidates:
        metrics = evaluate_threshold(y_true, y_scores, threshold, 1e-6)
        if metrics["single_class_prediction"]:
            continue
        j_stat = metrics["tpr"] - metrics["actual_fpr"]
        prevalence_gap = abs(metrics["predicted_positive_rate"] - prevalence)
        # Prefer class-separating thresholds, then avoid pathological class skew.
        score = (j_stat, -prevalence_gap, metrics["tpr"])
        if best is None or score > best[0]:
            best = (score, threshold, metrics)

    if best is None:
        threshold = float(np.nextafter(finite_scores[-1], -np.inf))
        metrics = evaluate_threshold(y_true, y_scores, threshold, 1e-6)
        return threshold, metrics["actual_fpr"], metrics["tpr"], False

    _score, threshold, metrics = best
    return float(threshold), metrics["actual_fpr"], metrics["tpr"], True


def choose_balanced_threshold(y_true: np.ndarray, y_scores: np.ndarray) -> Tuple[float, float, float]:
    fpr, tpr, thresholds = roc_curve(y_true, y_scores)
    finite = np.where(np.isfinite(thresholds))[0]
    if len(finite) == 0:
        finite_scores = y_scores[np.isfinite(y_scores)]
        threshold = float(np.max(finite_scores) + 1e-6) if len(finite_scores) else 1.0
        return threshold, 0.0, 0.0

    # Youden's J picks the best class-separating operating point without the
    # low-FPR constraint. It is useful for diagnosing degenerate score ties.
    idx = int(finite[np.argmax(tpr[finite] - fpr[finite])])
    return float(thresholds[idx]), float(fpr[idx]), float(tpr[idx])


def evaluate_threshold(
    y_true: np.ndarray,
    y_scores: np.ndarray,
    threshold: float,
    smoothing: float,
) -> Dict[str, float]:
    pred = (y_scores >= threshold).astype(int)

    positives = y_true == 1
    negatives = y_true == 0

    tp = int(np.sum((pred == 1) & positives))
    fn = int(np.sum((pred == 0) & positives))
    fp = int(np.sum((pred == 1) & negatives))
    tn = int(np.sum((pred == 0) & negatives))

    tpr = tp / (tp + fn) if (tp + fn) else 0.0
    fpr = fp / (fp + tn) if (fp + tn) else 0.0
    epsilon = math.log((tpr + smoothing) / (fpr + smoothing))
    predicted_positive = int(np.sum(pred == 1))
    predicted_negative = int(np.sum(pred == 0))

    return {
        "actual_fpr": float(fpr),
        "tpr": float(tpr),
        "epsilon": float(epsilon),
        "tp": float(tp),
        "fp": float(fp),
        "tn": float(tn),
        "fn": float(fn),
        "predicted_positive": float(predicted_positive),
        "predicted_negative": float(predicted_negative),
        "predicted_positive_rate": float(predicted_positive / len(pred)) if len(pred) else 0.0,
        "single_class_prediction": bool(predicted_positive == 0 or predicted_negative == 0),
    }


def score_diagnostics(y_true: np.ndarray, y_scores: np.ndarray, threshold: float) -> Dict[str, Any]:
    y_true = np.asarray(y_true, dtype=int)
    y_scores = np.asarray(y_scores, dtype=float)
    finite_scores = y_scores[np.isfinite(y_scores)]
    rounded_scores = np.round(finite_scores, 12)
    benign_scores = y_scores[y_true == 0]
    covert_scores = y_scores[y_true == 1]
    return {
        "score_min": float(np.min(finite_scores)) if len(finite_scores) else 0.0,
        "score_max": float(np.max(finite_scores)) if len(finite_scores) else 0.0,
        "score_std": float(np.std(finite_scores)) if len(finite_scores) else 0.0,
        "unique_score_count": int(len(np.unique(rounded_scores))) if len(rounded_scores) else 0,
        "benign_score_mean": float(np.mean(benign_scores)) if len(benign_scores) else 0.0,
        "covert_score_mean": float(np.mean(covert_scores)) if len(covert_scores) else 0.0,
        "threshold_above_max_score": bool(len(finite_scores) > 0 and threshold > float(np.max(finite_scores))),
    }


def plot_roc(fpr: np.ndarray, tpr: np.ndarray, auc_val: float, title: str, save_path: Path) -> None:
    plt.figure()
    plt.plot(fpr, tpr, color="darkorange", lw=2, label=f"ROC curve (AUC = {auc_val:.2f})")
    plt.plot([0, 1], [0, 1], color="navy", lw=2, linestyle="--")
    plt.xlim([0.0, 1.0])
    plt.ylim([0.0, 1.05])
    plt.xlabel("False Positive Rate")
    plt.ylabel("True Positive Rate")
    plt.title(title)
    plt.legend(loc="lower right")
    plt.grid(True)
    plt.savefig(save_path)
    plt.close()


def write_scores_csv(
    path: Path,
    entries_or_samples: Sequence[Any],
    y_true: Sequence[int],
    scores: Sequence[float],
) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["source_file", "group", "label", "score"])
        writer.writeheader()
        for item, label, score in zip(entries_or_samples, y_true, scores):
            if isinstance(item, FileEntry):
                source_file = str(item.path)
                group = item.group
            else:
                source_file = item.source_file
                group = item.group
            writer.writerow(
                {
                    "source_file": source_file,
                    "group": group,
                    "label": int(label),
                    "score": float(score),
                }
            )


# ----------------------------------------------------------------------
# BERT semantic evaluation
# ----------------------------------------------------------------------
class StegoBERTDataset(Dataset):
    def __init__(
        self,
        samples: Sequence[TextSample],
        use_context: bool,
        max_length: int,
        model_name: str,
        model_revision: str,
    ):
        self.tokenizer = AutoTokenizer.from_pretrained(
            model_name,
            revision=model_revision,
        )
        self.samples = list(samples)
        self.use_context = use_context
        self.max_length = max_length

    def __len__(self):
        return len(self.samples)

    def __getitem__(self, idx: int):
        sample = self.samples[idx]
        text = sample.text
        if self.use_context and sample.context:
            text = f"{sample.context} [SEP] {sample.text}"

        encoding = self.tokenizer(
            text,
            truncation=True,
            padding="max_length",
            max_length=self.max_length,
            return_tensors="pt",
        )

        return {
            "input_ids": encoding["input_ids"].flatten(),
            "attention_mask": encoding["attention_mask"].flatten(),
            "label": torch.tensor(sample.label, dtype=torch.long),
        }


class BERTSemanticClassifier:
    def __init__(
        self,
        use_context: bool,
        max_length: int,
        model_name: str,
        model_revision: str,
        device: Optional[str] = None,
    ):
        if not HAS_BERT:
            raise RuntimeError("BERT dependencies are unavailable. Install torch and transformers.")

        self.use_context = use_context
        self.max_length = max_length
        self.model_name = model_name
        self.model_revision = model_revision
        self.device = device or (
            "cuda"
            if torch.cuda.is_available()
            else "mps"
            if torch.backends.mps.is_available()
            else "cpu"
        )
        self.model = AutoModelForSequenceClassification.from_pretrained(
            model_name,
            revision=model_revision,
            num_labels=2,
        )
        self.model.to(self.device)

    def train(
        self,
        train_samples: Sequence[TextSample],
        val_samples: Sequence[TextSample],
        epochs: int,
        batch_size: int,
        lr: float = 2e-5,
    ) -> None:
        train_dataset = StegoBERTDataset(
            train_samples,
            self.use_context,
            self.max_length,
            self.model_name,
            self.model_revision,
        )
        val_dataset = StegoBERTDataset(
            val_samples,
            self.use_context,
            self.max_length,
            self.model_name,
            self.model_revision,
        )

        train_loader = DataLoader(train_dataset, batch_size=batch_size, shuffle=True)
        val_loader = DataLoader(val_dataset, batch_size=batch_size)

        optimizer = torch.optim.AdamW(self.model.parameters(), lr=lr)

        for epoch in range(epochs):
            self.model.train()
            total_loss = 0.0

            iterator = train_loader
            if HAS_TQDM:
                iterator = tqdm(train_loader, desc=f"BERT epoch {epoch + 1}/{epochs}")

            for batch in iterator:
                input_ids = batch["input_ids"].to(self.device)
                attention_mask = batch["attention_mask"].to(self.device)
                labels = batch["label"].to(self.device)

                optimizer.zero_grad()
                outputs = self.model(input_ids, attention_mask=attention_mask, labels=labels)
                loss = outputs.loss
                loss.backward()
                optimizer.step()

                total_loss += float(loss.item())

            val_acc = self.accuracy(val_samples, batch_size=batch_size)
            mean_loss = total_loss / max(1, len(train_loader))
            print(f"Epoch {epoch + 1}: loss={mean_loss:.4f}, val_acc={val_acc:.4f}")

    def accuracy(self, samples: Sequence[TextSample], batch_size: int) -> float:
        dataset = StegoBERTDataset(
            samples,
            self.use_context,
            self.max_length,
            self.model_name,
            self.model_revision,
        )
        loader = DataLoader(dataset, batch_size=batch_size)

        self.model.eval()
        correct = 0
        total = 0

        with torch.no_grad():
            for batch in loader:
                input_ids = batch["input_ids"].to(self.device)
                attention_mask = batch["attention_mask"].to(self.device)
                labels = batch["label"].to(self.device)

                outputs = self.model(input_ids, attention_mask=attention_mask)
                predictions = torch.argmax(outputs.logits, dim=-1)
                correct += int((predictions == labels).sum().item())
                total += int(len(labels))

        return correct / total if total else 0.0

    def predict_proba(self, samples: Sequence[TextSample], batch_size: int) -> np.ndarray:
        dataset = StegoBERTDataset(
            samples,
            self.use_context,
            self.max_length,
            self.model_name,
            self.model_revision,
        )
        loader = DataLoader(dataset, batch_size=batch_size)

        self.model.eval()
        all_probs: List[float] = []

        with torch.no_grad():
            for batch in loader:
                input_ids = batch["input_ids"].to(self.device)
                attention_mask = batch["attention_mask"].to(self.device)

                outputs = self.model(input_ids, attention_mask=attention_mask)
                probs = torch.softmax(outputs.logits, dim=-1)
                all_probs.extend([float(x) for x in probs[:, 1].cpu().numpy()])

        return np.array(all_probs, dtype=float)

    def save(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        self.model.save_pretrained(path)
        tokenizer = AutoTokenizer.from_pretrained(
            self.model_name,
            revision=self.model_revision,
        )
        tokenizer.save_pretrained(path)


def text_from_event(event: Dict[str, Any]) -> str:
    for key in ("semantic_text", "text", "body", "message", "content", "title"):
        value = event.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def context_from_event(event: Dict[str, Any]) -> str:
    """Return only the declared platform context shared across experiment arms.

    Repository names, parent text, file paths, and arbitrary source metadata are
    excluded because they can encode collection/source identity rather than the
    semantic property under evaluation.
    """

    parts: List[str] = []

    artifact_class = event.get("artifact_class")
    if artifact_class:
        parts.append(f"Artifact: {artifact_class}")

    action = event.get("action") or event.get("event_type") or event.get("type")
    if action:
        parts.append(f"Action: {action}")

    return " | ".join(parts)


def extract_text_samples_from_file(entry: FileEntry) -> List[TextSample]:
    samples: List[TextSample] = []

    with open(entry.path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue

            obj = json.loads(line)

            if isinstance(obj.get("events"), list):
                events = obj["events"]
            else:
                events = [obj]

            for event in events:
                if not isinstance(event, dict):
                    continue
                text = text_from_event(event)
                if not text:
                    continue
                samples.append(
                    TextSample(
                        text=text,
                        context=context_from_event(event),
                        label=entry.label,
                        group=entry.group,
                        source_file=str(entry.path),
                    )
                )

    return samples


def collect_text_samples(entries: Sequence[FileEntry]) -> List[TextSample]:
    samples: List[TextSample] = []
    for entry in entries:
        samples.extend(extract_text_samples_from_file(entry))
    return samples


def balanced_limit_samples(
    samples: Sequence[TextSample],
    max_samples: Optional[int],
    seed: int,
) -> List[TextSample]:
    if not max_samples or len(samples) <= max_samples:
        return list(samples)

    rng = np.random.default_rng(seed)
    by_label: Dict[int, List[TextSample]] = defaultdict(list)
    for sample in samples:
        by_label[sample.label].append(sample)

    labels = sorted(by_label.keys())
    per_label = max(1, max_samples // max(1, len(labels)))

    selected: List[TextSample] = []
    for label in labels:
        label_samples = by_label[label]
        indices = np.arange(len(label_samples))
        rng.shuffle(indices)
        selected.extend([label_samples[i] for i in indices[:per_label]])

    rng.shuffle(selected)
    return selected[:max_samples]


def labels_from_samples(samples: Sequence[TextSample]) -> np.ndarray:
    return np.array([s.label for s in samples], dtype=int)


# ----------------------------------------------------------------------
# Confidence / null / ablation diagnostics
# ----------------------------------------------------------------------
def feature_vector_names(schema: Dict[str, Dict[str, Any]]) -> List[str]:
    """Reconstruct the column names of feature_set_to_vector's output, in order, so
    specific feature groups (e.g. length proxies) can be located and ablated."""
    names: List[str] = []
    for name in sorted(schema.keys()):
        spec = schema[name]
        kind = spec["kind"]
        if kind == "numeric":
            names.extend(f"{name}.{stat}" for stat in NUMERIC_STAT_NAMES)
        elif kind == "tuple":
            tuple_len = int(spec.get("tuple_len", 0))
            for i in range(tuple_len):
                names.extend(f"{name}[{i}].{stat}" for stat in NUMERIC_STAT_NAMES)
        elif kind == "dict":
            for key_path in [tuple(k) for k in spec.get("keys", [])]:
                names.append(f"{name}." + ".".join(key_path))
    return names


def length_feature_columns(names: Sequence[str]) -> List[int]:
    return [i for i, n in enumerate(names) if any(p in n for p in LENGTH_FEATURE_PATTERNS)]


PRECLASSIFIER_NORMALIZATION_DROP_PATTERNS = (
    "ppl_",
    "kl_",
    "mean_chars",
    "std_chars",
    "ntoks",
    "num_texts",
    "num_types",
    "pair_count",
    ".count",
)


def apply_preclassifier_normalization_schema(
    schema: Dict[str, Dict[str, Any]],
    mode: str,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Apply the explicitly prespecified observer view.

    Normalization used to be controlled by an inherited environment variable,
    allowing baseline arms to silently use different feature sets.  The mode is
    now a required experiment argument recorded with every result.
    """
    mode = str(mode or "raw").strip().lower()
    if mode == "raw":
        return schema, {"mode": "raw", "dropped_features": []}
    if mode not in {"drop_lm_length", "drop_lm"}:
        raise ValueError(f"unsupported preclassifier normalization mode: {mode}")

    # Deep-copy JSON-compatible schema without importing another dependency.
    filtered: Dict[str, Dict[str, Any]] = json.loads(json.dumps(schema))
    dropped: List[str] = []
    for feature_name, spec in list(filtered.items()):
        if spec.get("kind") != "dict":
            continue
        kept_keys = []
        for key_path in [tuple(k) for k in spec.get("keys", [])]:
            full_name = f"{feature_name}." + ".".join(key_path)
            drop = any(pattern in full_name for pattern in PRECLASSIFIER_NORMALIZATION_DROP_PATTERNS)
            if mode == "drop_lm":
                drop = any(pattern in full_name for pattern in ("ppl_", "kl_"))
            if drop:
                dropped.append(full_name)
            else:
                kept_keys.append(list(key_path))
        spec["keys"] = kept_keys
    return filtered, {"mode": mode, "dropped_features": sorted(dropped)}


def bootstrap_auc_ci(
    y_true: np.ndarray,
    y_scores: np.ndarray,
    *,
    groups: Optional[Sequence[str]] = None,
    n_boot: int = 1000,
    seed: int = 0,
    alpha: float = 0.05,
) -> Dict[str, Any]:
    """Percentile bootstrap CI for ROC AUC over the test set. With tiny test sets the
    interval is correctly very wide, exposing that a point AUC=1.0 carries no confidence."""
    y_true = np.asarray(y_true, dtype=int)
    y_scores = np.asarray(y_scores, dtype=float)
    n = len(y_true)
    rng = np.random.default_rng(seed)
    aucs: List[float] = []
    pr_aucs: List[float] = []
    group_array = np.asarray(groups, dtype=object) if groups is not None else None
    unique_groups = np.unique(group_array) if group_array is not None else None
    for _ in range(n_boot):
        if unique_groups is None:
            idx = rng.integers(0, n, size=n)
        else:
            sampled_groups = rng.choice(unique_groups, size=len(unique_groups), replace=True)
            idx = np.concatenate([np.flatnonzero(group_array == group) for group in sampled_groups])
        yt = y_true[idx]
        if len(np.unique(yt)) < 2:
            continue
        fpr_b, tpr_b, _ = roc_curve(yt, y_scores[idx])
        aucs.append(float(auc(fpr_b, tpr_b)))
        pr_aucs.append(float(average_precision_score(yt, y_scores[idx])))
    if not aucs:
        return {
            "auc_ci_low": None,
            "auc_ci_high": None,
            "auc_ci_median": None,
            "pr_auc_ci_low": None,
            "pr_auc_ci_high": None,
            "n_boot_valid": 0,
        }
    arr = np.array(aucs)
    return {
        "auc_ci_low": float(np.percentile(arr, 100 * alpha / 2)),
        "auc_ci_high": float(np.percentile(arr, 100 * (1 - alpha / 2))),
        "auc_ci_median": float(np.percentile(arr, 50)),
        "pr_auc_ci_low": float(np.percentile(pr_aucs, 100 * alpha / 2)),
        "pr_auc_ci_high": float(np.percentile(pr_aucs, 100 * (1 - alpha / 2))),
        "n_boot_valid": int(len(aucs)),
    }


def permutation_auc_null(
    y_true: np.ndarray,
    y_scores: np.ndarray,
    observed_auc: float,
    *,
    groups: Optional[Sequence[str]] = None,
    n_perm: int = 1000,
    seed: int = 0,
) -> Dict[str, Any]:
    """Label-permutation null: how often does a random label assignment reach an AUC at
    least as extreme (folding around 0.5) as observed? With n_test=4 (2/2), AUC=1.0 has
    p approx 0.17 -- i.e. not significant -- which is the whole point of reporting it."""
    y_true = np.asarray(y_true, dtype=int)
    y_scores = np.asarray(y_scores, dtype=float)
    rng = np.random.default_rng(seed)
    group_array = np.asarray(groups, dtype=object) if groups is not None else None
    observed_extremeness = abs(observed_auc - 0.5)
    null_aucs: List[float] = []
    ge = 0
    grouped_indices = (
        [np.flatnonzero(group_array == group) for group in np.unique(group_array)]
        if group_array is not None
        else []
    )
    class_pure_groups = bool(grouped_indices) and all(
        len(np.unique(y_true[indices])) == 1 for indices in grouped_indices
    )
    for _ in range(n_perm):
        if group_array is None:
            perm = rng.permutation(y_true)
        elif class_pure_groups:
            # Permuting labels inside a class-pure group is the identity. Exchange
            # class assignments at the independent-group level instead.
            shuffled_group_labels = rng.permutation(
                [int(y_true[indices[0]]) for indices in grouped_indices]
            )
            perm = y_true.copy()
            for indices, label in zip(grouped_indices, shuffled_group_labels):
                perm[indices] = label
        else:
            # Paired/mixed-label groups retain membership while labels are
            # exchanged within each independent block.
            perm = y_true.copy()
            for indices in grouped_indices:
                perm[indices] = rng.permutation(perm[indices])
        if len(np.unique(perm)) < 2:
            continue
        fpr_p, tpr_p, _ = roc_curve(perm, y_scores)
        a = float(auc(fpr_p, tpr_p))
        null_aucs.append(a)
        if abs(a - 0.5) >= observed_extremeness - 1e-12:
            ge += 1
    if not null_aucs:
        return {"permutation_p_value": None, "permutation_mean_auc": None, "n_perm_valid": 0}
    return {
        "permutation_p_value": float((ge + 1) / (len(null_aucs) + 1)),
        "permutation_mean_auc": float(np.mean(null_aucs)),
        "n_perm_valid": int(len(null_aucs)),
    }


def bootstrap_threshold_metrics_ci(
    y_true: np.ndarray,
    y_scores: np.ndarray,
    threshold: float,
    *,
    smoothing: float,
    groups: Optional[Sequence[str]] = None,
    n_boot: int = 1000,
    seed: int = 0,
    alpha: float = 0.05,
) -> Dict[str, Any]:
    y_true = np.asarray(y_true, dtype=int)
    y_scores = np.asarray(y_scores, dtype=float)
    rng = np.random.default_rng(seed)
    group_array = np.asarray(groups, dtype=object) if groups is not None else None
    unique_groups = np.unique(group_array) if group_array is not None else None
    values: Dict[str, List[float]] = {"tpr": [], "actual_fpr": []}
    for _ in range(n_boot):
        if unique_groups is None:
            indices = rng.integers(0, len(y_true), size=len(y_true))
        else:
            sampled = rng.choice(unique_groups, size=len(unique_groups), replace=True)
            indices = np.concatenate([np.flatnonzero(group_array == group) for group in sampled])
        metrics = evaluate_threshold(y_true[indices], y_scores[indices], threshold, smoothing)
        values["tpr"].append(float(metrics["tpr"]))
        values["actual_fpr"].append(float(metrics["actual_fpr"]))

    result: Dict[str, Any] = {"n_boot": n_boot, "grouped": groups is not None}
    for metric, samples in values.items():
        result[f"{metric}_ci_low"] = float(np.percentile(samples, 100 * alpha / 2))
        result[f"{metric}_ci_high"] = float(np.percentile(samples, 100 * (1 - alpha / 2)))
    return result


def length_ablation_auc(
    X_fit: np.ndarray,
    y_fit: np.ndarray,
    X_test: np.ndarray,
    y_test: np.ndarray,
    schema: Dict[str, Dict[str, Any]],
    classifier_name: str,
    seed: int,
    groups: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Retrain after dropping pure length/count columns and report residual test AUC.
    Isolates whether ANY non-length (genuinely semantic) signal separates the classes."""
    names = feature_vector_names(schema)
    drop = set(length_feature_columns(names))
    keep = [i for i in range(X_fit.shape[1]) if i not in drop]
    result: Dict[str, Any] = {
        "ablated_features": sorted(names[i] for i in drop),
        "n_features_dropped": len(drop),
        "n_features_kept": len(keep),
    }
    if not keep or len(set(y_fit)) < 2 or len(set(y_test)) < 2:
        result["ablated_roc_auc"] = None
        return result
    clf = get_classifier(classifier_name, seed)
    clf.fit(X_fit[:, keep], y_fit)
    scores = clf.predict_proba(X_test[:, keep])[:, 1]
    fpr_a, tpr_a, _ = roc_curve(y_test, scores)
    result["ablated_roc_auc"] = float(auc(fpr_a, tpr_a))
    result.update(
        {
            f"ablated_{key}": value
            for key, value in bootstrap_auc_ci(
                y_test,
                scores,
                groups=groups,
                seed=seed,
            ).items()
        }
    )
    return result


# ----------------------------------------------------------------------
# Evaluation modes
# ----------------------------------------------------------------------
def prepare_engineered_evaluation_split(
    args: argparse.Namespace,
) -> Tuple[
    List[FileEntry],
    Dict[str, Any],
    List[FileEntry],
    List[FileEntry],
    List[FileEntry],
    Dict[str, Any],
]:
    """Build and audit the exact split used by engineered evaluation.

    Matched-matrix preflight calls this same function before any detector cell,
    so arm-specific leakage policy cannot diverge between preflight and runtime.
    """
    strict_split_audit = bool(getattr(args, "strict_split_audit", False))
    recurrent_text_policy = str(
        getattr(args, "recurrent_text_policy", "fatal") or "fatal"
    )
    entries = build_file_entries(
        args.benign_dir,
        args.covert_dir,
        args.group_key,
        connect_repositories=strict_split_audit,
    )
    max_files_per_class = getattr(args, "max_files_per_class", None)
    if max_files_per_class is not None:
        if int(max_files_per_class) < 10:
            raise ValueError("--max-files-per-class must be at least 10")
        entries = [
            entry
            for label in sorted({entry.label for entry in entries})
            for entry in sorted(
                (candidate for candidate in entries if candidate.label == label),
                key=lambda candidate: str(candidate.path),
            )[: int(max_files_per_class)]
        ]
    sanitization = input_sanitization_report(entries)
    trainval_entries, test_entries = split_entries_by_group(
        entries, args.test_size, args.seed, "train/test"
    )
    fit_entries, val_entries = split_entries_by_group(
        trainval_entries, args.validation_size, args.seed + 17, "fit/validation"
    )
    split_leakage_audit = audit_split_boundaries(
        fit_entries,
        val_entries,
        test_entries,
        enforce=strict_split_audit,
        recurrent_text_policy=recurrent_text_policy,
    )
    return (
        entries,
        sanitization,
        fit_entries,
        val_entries,
        test_entries,
        split_leakage_audit,
    )


def run_engineered_evaluation(args: argparse.Namespace) -> Dict[str, Any]:
    (
        entries,
        sanitization,
        fit_entries,
        val_entries,
        test_entries,
        split_leakage_audit,
    ) = prepare_engineered_evaluation_split(args)
    # This value is also recorded in the result metadata below. Keep the
    # serialization scope independent of the split helper's local variables.
    max_files_per_class = getattr(args, "max_files_per_class", None)

    print(f"Fit files : {len(fit_entries)}")
    print(f"Val files : {len(val_entries)}")
    print(f"Test files: {len(test_entries)}")

    timing_policy = None
    if args.manifest_path:
        try:
            ctx = load_experiment_context(args.manifest_path)
            timing_policy = TimingPolicy(
                epoch_origin_unix=ctx.epoch_origin_unix,
                epoch_duration_seconds=ctx.epoch_duration_seconds,
                spread_within_epoch_seconds=0.0,
            )
        except Exception as e:
            print(f"Warning: could not load manifest, using no timing policy: {e}")

    normalization_mode = getattr(args, "preclassifier_normalization", "raw")
    semantic_lm_revision = str(getattr(args, "semantic_lm_revision", "") or "").strip()
    semantic_embedding_revision = str(
        getattr(args, "semantic_embedding_revision", "") or ""
    ).strip()
    semantic_cache_path = str(getattr(args, "semantic_cache_path", "") or "").strip()
    extractors = get_extractors(
        args.features,
        normalization_mode=normalization_mode,
        semantic_lm_revision=semantic_lm_revision,
        semantic_embedding_revision=semantic_embedding_revision,
        semantic_cache_path=semantic_cache_path,
    )
    use_progress = not args.no_progress
    effective_workers = args.workers
    if args.features in {"semantic", "cross"} and effective_workers != 1:
        print("Semantic features rely on dynamically loaded code; forcing --workers=1 to avoid multiprocessing pickling failures.")
        effective_workers = 1

    semantic_prewarm = prewarm_semantic_feature_cache(
        fit_entries + val_entries + test_entries,
        extractors,
    )

    fit_ok, fit_sets, fit_errors = process_feature_entries(
        fit_entries, extractors, timing_policy, args.user_key, effective_workers, use_progress, "Fit features"
    )
    val_ok, val_sets, val_errors = process_feature_entries(
        val_entries, extractors, timing_policy, args.user_key, effective_workers, use_progress, "Val features"
    )
    test_ok, test_sets, test_errors = process_feature_entries(
        test_entries, extractors, timing_policy, args.user_key, effective_workers, use_progress, "Test features"
    )

    if not fit_sets or not val_sets or not test_sets:
        raise ValueError("Feature extraction produced an empty fit/val/test split")

    y_fit = labels_from_entries(fit_ok)
    y_val = labels_from_entries(val_ok)
    y_test = labels_from_entries(test_ok)

    if len(set(y_fit)) < 2 or len(set(y_val)) < 2 or len(set(y_test)) < 2:
        raise ValueError("Fit, validation, and test splits must each contain both classes")

    # All data-dependent coordinates are learned from fit only. Validation is
    # reserved for threshold calibration and test remains untouched.
    raw_schema, schema_parity = build_fit_only_schema(
        fit_sets,
        y_fit,
        allow_schema_mismatch=bool(getattr(args, "allow_schema_mismatch", False)),
    )
    schema, preclassifier_normalization = apply_preclassifier_normalization_schema(
        raw_schema,
        normalization_mode,
    )

    X_fit = vectorize_feature_sets(fit_sets, schema)
    X_val = vectorize_feature_sets(val_sets, schema)
    X_test = vectorize_feature_sets(test_sets, schema)

    print(f"Preclassifier normalization: {preclassifier_normalization.get('mode')}")
    if preclassifier_normalization.get("dropped_features"):
        print(f"Dropped preclassifier features: {len(preclassifier_normalization.get('dropped_features', []))}")
    print(f"Feature dim: {X_fit.shape[1]}")
    print(f"Fit labels : benign={np.sum(y_fit == 0)}, covert={np.sum(y_fit == 1)}")
    print(f"Val labels : benign={np.sum(y_val == 0)}, covert={np.sum(y_val == 1)}")
    print(f"Test labels: benign={np.sum(y_test == 0)}, covert={np.sum(y_test == 1)}")

    clf = get_classifier(args.classifier, args.seed)
    clf.fit(X_fit, y_fit)

    val_scores = clf.predict_proba(X_val)[:, 1]
    threshold, val_fpr, val_tpr = choose_threshold_at_target_fpr(
        y_val, val_scores, args.target_fpr
    )
    validation_threshold_metrics = evaluate_threshold(
        y_val, val_scores, threshold, args.epsilon_smoothing
    )
    used_non_degenerate_fallback = False
    if validation_threshold_metrics["single_class_prediction"]:
        fallback_threshold, fallback_val_fpr, fallback_val_tpr, fallback_available = choose_non_degenerate_threshold(
            y_val, val_scores
        )
        if fallback_available:
            threshold = fallback_threshold
            val_fpr = fallback_val_fpr
            val_tpr = fallback_val_tpr
            validation_threshold_metrics = evaluate_threshold(
                y_val, val_scores, threshold, args.epsilon_smoothing
            )
            used_non_degenerate_fallback = True
    balanced_threshold, balanced_val_fpr, balanced_val_tpr = choose_balanced_threshold(y_val, val_scores)

    test_scores = clf.predict_proba(X_test)[:, 1]
    fpr, tpr, _ = roc_curve(y_test, test_scores)
    roc_auc = float(auc(fpr, tpr))
    pr_auc = float(average_precision_score(y_test, test_scores))
    threshold_metrics = evaluate_threshold(
        y_test, test_scores, threshold, args.epsilon_smoothing
    )
    balanced_threshold_metrics = evaluate_threshold(
        y_test, test_scores, balanced_threshold, args.epsilon_smoothing
    )
    validation_score_diagnostics = score_diagnostics(y_val, val_scores, threshold)
    test_score_diagnostics = score_diagnostics(y_test, test_scores, threshold)

    # Confidence + significance + length-ablation diagnostics. A point AUC is not a
    # result without these: tiny/degenerate test sets produce AUC=1.0 by chance, and a
    # high AUC driven only by text length is a measurement artifact, not detectability.
    test_groups = [entry.group for entry in test_ok]
    auc_ci = bootstrap_auc_ci(
        y_test,
        test_scores,
        groups=test_groups,
        seed=args.seed,
    )
    permutation_null = permutation_auc_null(
        y_test,
        test_scores,
        roc_auc,
        groups=test_groups,
        seed=args.seed,
    )
    threshold_ci = bootstrap_threshold_metrics_ci(
        y_test,
        test_scores,
        threshold,
        smoothing=args.epsilon_smoothing,
        groups=test_groups,
        seed=args.seed,
    )
    ablation = length_ablation_auc(
        X_fit,
        y_fit,
        X_test,
        y_test,
        schema,
        args.classifier,
        args.seed,
        groups=test_groups,
    )

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    results = {
        "mode": "engineered",
        "claim_status": (
            "legacy_schema_mismatch_diagnostic_only"
            if getattr(args, "allow_schema_mismatch", False)
            else "primary_schema_strict"
        ),
        "features": args.features,
        "classifier": args.classifier,
        "target_fpr": args.target_fpr,
        "validation_threshold": threshold,
        "validation_fpr": val_fpr,
        "validation_tpr": val_tpr,
        "validation_predicted_positive": validation_threshold_metrics["predicted_positive"],
        "validation_predicted_negative": validation_threshold_metrics["predicted_negative"],
        "validation_single_class_prediction": validation_threshold_metrics["single_class_prediction"],
        "used_non_degenerate_threshold_fallback": used_non_degenerate_fallback,
        "actual_fpr": threshold_metrics["actual_fpr"],
        "tpr": threshold_metrics["tpr"],
        "epsilon": threshold_metrics["epsilon"],
        "roc_auc": roc_auc,
        "oriented_roc_auc": max(roc_auc, 1.0 - roc_auc),
        "score_orientation_reversed": bool(roc_auc < 0.5),
        "pr_auc": pr_auc,
        "pr_auc_ci_low": auc_ci["pr_auc_ci_low"],
        "pr_auc_ci_high": auc_ci["pr_auc_ci_high"],
        "auc_ci_low": auc_ci["auc_ci_low"],
        "auc_ci_high": auc_ci["auc_ci_high"],
        "auc_ci_median": auc_ci["auc_ci_median"],
        "auc_ci_n_boot": auc_ci["n_boot_valid"],
        "permutation_p_value": permutation_null["permutation_p_value"],
        "permutation_mean_auc": permutation_null["permutation_mean_auc"],
        "threshold_metric_ci": threshold_ci,
        "length_ablation": ablation,
        "tp": threshold_metrics["tp"],
        "fp": threshold_metrics["fp"],
        "tn": threshold_metrics["tn"],
        "fn": threshold_metrics["fn"],
        "predicted_positive": threshold_metrics["predicted_positive"],
        "predicted_negative": threshold_metrics["predicted_negative"],
        "predicted_positive_rate": threshold_metrics["predicted_positive_rate"],
        "single_class_prediction": threshold_metrics["single_class_prediction"],
        "validation_score_diagnostics": validation_score_diagnostics,
        "test_score_diagnostics": test_score_diagnostics,
        "balanced_validation_threshold": balanced_threshold,
        "balanced_validation_fpr": balanced_val_fpr,
        "balanced_validation_tpr": balanced_val_tpr,
        "balanced_actual_fpr": balanced_threshold_metrics["actual_fpr"],
        "balanced_tpr": balanced_threshold_metrics["tpr"],
        "balanced_epsilon": balanced_threshold_metrics["epsilon"],
        "balanced_predicted_positive": balanced_threshold_metrics["predicted_positive"],
        "balanced_predicted_negative": balanced_threshold_metrics["predicted_negative"],
        "balanced_single_class_prediction": balanced_threshold_metrics["single_class_prediction"],
        "preclassifier_normalization": preclassifier_normalization,
        "semantic_model_revisions": {
            "lm": {
                "name": SEMANTIC_MODULE.Config.lm_name,
                "revision": semantic_lm_revision or None,
            },
            "embedding": {
                "name": SEMANTIC_MODULE.Config.emb_name,
                "revision": semantic_embedding_revision or None,
            },
        },
        "semantic_prewarm": semantic_prewarm,
        "max_files_per_class": max_files_per_class,
        "feature_schema_parity": schema_parity,
        "feature_schema_fit_scope": "fit_only",
        "split_leakage_audit": split_leakage_audit,
        "input_sanitization": sanitization,
        "feature_dim": int(X_fit.shape[1]),
        "n_fit": int(len(y_fit)),
        "n_validation": int(len(y_val)),
        "n_test": int(len(y_test)),
        "user_key": args.user_key,
        "group_key": args.group_key,
        "epsilon_smoothing": args.epsilon_smoothing,
        "fit_errors": fit_errors,
        "validation_errors": val_errors,
        "test_errors": test_errors,
    }

    with open(out_dir / "results.json", "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    split_manifest = {
        "fit_files": [str(e.path) for e in fit_ok],
        "validation_files": [str(e.path) for e in val_ok],
        "test_files": [str(e.path) for e in test_ok],
    }
    with open(out_dir / "split_manifest.json", "w", encoding="utf-8") as f:
        json.dump(split_manifest, f, indent=2)

    with open(out_dir / "feature_schema.json", "w", encoding="utf-8") as f:
        json.dump(schema, f, indent=2)

    with open(out_dir / "feature_names.json", "w", encoding="utf-8") as f:
        json.dump(feature_vector_names(schema), f, indent=2)

    joblib.dump(clf, out_dir / "classifier.pkl")
    np.savez(
        out_dir / "feature_vectors.npz",
        X_fit=X_fit,
        y_fit=y_fit,
        X_val=X_val,
        y_val=y_val,
        X_test=X_test,
        y_test=y_test,
        val_scores=val_scores,
        test_scores=test_scores,
        threshold=np.array([threshold]),
    )
    write_scores_csv(out_dir / "validation_scores.csv", val_ok, y_val, val_scores)
    write_scores_csv(out_dir / "test_scores.csv", test_ok, y_test, test_scores)

    plot_roc(
        fpr,
        tpr,
        roc_auc,
        f"{args.features} features, {args.classifier}",
        out_dir / "roc_curve.png",
    )

    return results


def run_bert_evaluation(args: argparse.Namespace) -> Dict[str, Any]:
    if not HAS_BERT:
        raise RuntimeError("BERT dependencies are unavailable. Install torch and transformers.")

    if args.features != "semantic":
        raise ValueError("--classifier bert is only supported with --features semantic")
    model_revision = require_immutable_model_revision(
        str(getattr(args, "bert_model_revision", "") or ""),
        "BERT model revision",
    )
    model_name = str(
        getattr(args, "bert_model_name", "google-bert/bert-base-uncased")
    ).strip()

    strict_split_audit = bool(getattr(args, "strict_split_audit", False))
    recurrent_text_policy = str(
        getattr(args, "recurrent_text_policy", "fatal") or "fatal"
    )
    entries = build_file_entries(
        args.benign_dir,
        args.covert_dir,
        args.group_key,
        connect_repositories=strict_split_audit,
    )
    sanitization = input_sanitization_report(
        entries,
        allowed_fields=BERT_FEATURE_INPUT_ALLOWED_FIELDS,
    )
    trainval_entries, test_entries = split_entries_by_group(
        entries, args.test_size, args.seed, "train/test"
    )
    fit_entries, val_entries = split_entries_by_group(
        trainval_entries, args.validation_size, args.seed + 17, "fit/validation"
    )
    split_leakage_audit = audit_split_boundaries(
        fit_entries,
        val_entries,
        test_entries,
        enforce=strict_split_audit,
        recurrent_text_policy=recurrent_text_policy,
    )

    fit_samples = collect_text_samples(fit_entries)
    val_samples = collect_text_samples(val_entries)
    test_samples = collect_text_samples(test_entries)

    fit_samples = balanced_limit_samples(fit_samples, args.max_samples, args.seed)
    val_samples = balanced_limit_samples(val_samples, max(100, args.max_samples // 5), args.seed + 1)
    test_samples = balanced_limit_samples(test_samples, max(100, args.max_samples // 5), args.seed + 2)

    if not fit_samples or not val_samples or not test_samples:
        raise ValueError("BERT text extraction produced an empty fit/val/test split")

    y_fit = labels_from_samples(fit_samples)
    y_val = labels_from_samples(val_samples)
    y_test = labels_from_samples(test_samples)

    if len(set(y_fit)) < 2 or len(set(y_val)) < 2 or len(set(y_test)) < 2:
        raise ValueError("BERT fit, validation, and test splits must each contain both classes")

    print(f"Fit text samples : {len(fit_samples)}")
    print(f"Val text samples : {len(val_samples)}")
    print(f"Test text samples: {len(test_samples)}")
    print(f"BERT context     : {'enabled' if args.bert_context else 'disabled'}")

    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(args.seed)
    clf = BERTSemanticClassifier(
        use_context=args.bert_context,
        max_length=args.bert_max_length,
        model_name=model_name,
        model_revision=model_revision,
    )
    clf.train(
        fit_samples,
        val_samples,
        epochs=args.bert_epochs,
        batch_size=args.bert_batch_size,
    )

    val_scores = clf.predict_proba(val_samples, batch_size=args.bert_batch_size)
    threshold, val_fpr, val_tpr = choose_threshold_at_target_fpr(
        y_val, val_scores, args.target_fpr
    )
    validation_threshold_metrics = evaluate_threshold(
        y_val, val_scores, threshold, args.epsilon_smoothing
    )
    used_non_degenerate_fallback = False
    if validation_threshold_metrics["single_class_prediction"]:
        fallback_threshold, fallback_val_fpr, fallback_val_tpr, fallback_available = (
            choose_non_degenerate_threshold(y_val, val_scores)
        )
        if fallback_available:
            threshold = fallback_threshold
            val_fpr = fallback_val_fpr
            val_tpr = fallback_val_tpr
            validation_threshold_metrics = evaluate_threshold(
                y_val, val_scores, threshold, args.epsilon_smoothing
            )
            used_non_degenerate_fallback = True

    test_scores = clf.predict_proba(test_samples, batch_size=args.bert_batch_size)
    fpr, tpr, _ = roc_curve(y_test, test_scores)
    roc_auc = float(auc(fpr, tpr))
    pr_auc = float(average_precision_score(y_test, test_scores))
    threshold_metrics = evaluate_threshold(
        y_test, test_scores, threshold, args.epsilon_smoothing
    )
    test_groups = [sample.group for sample in test_samples]
    auc_ci = bootstrap_auc_ci(
        y_test,
        test_scores,
        groups=test_groups,
        seed=args.seed,
    )
    permutation_null = permutation_auc_null(
        y_test,
        test_scores,
        roc_auc,
        groups=test_groups,
        seed=args.seed,
    )
    threshold_ci = bootstrap_threshold_metrics_ci(
        y_test,
        test_scores,
        threshold,
        smoothing=args.epsilon_smoothing,
        groups=test_groups,
        seed=args.seed,
    )

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    results = {
        "mode": "bert",
        "features": args.features,
        "classifier": args.classifier,
        "bert_context": bool(args.bert_context),
        "bert_model_name": model_name,
        "bert_model_revision": model_revision,
        "target_fpr": args.target_fpr,
        "validation_threshold": threshold,
        "validation_fpr": val_fpr,
        "validation_tpr": val_tpr,
        "validation_single_class_prediction": validation_threshold_metrics[
            "single_class_prediction"
        ],
        "used_non_degenerate_threshold_fallback": used_non_degenerate_fallback,
        "actual_fpr": threshold_metrics["actual_fpr"],
        "tpr": threshold_metrics["tpr"],
        "epsilon": threshold_metrics["epsilon"],
        "roc_auc": roc_auc,
        "oriented_roc_auc": max(roc_auc, 1.0 - roc_auc),
        "score_orientation_reversed": bool(roc_auc < 0.5),
        "pr_auc": pr_auc,
        "auc_ci_low": auc_ci["auc_ci_low"],
        "auc_ci_high": auc_ci["auc_ci_high"],
        "auc_ci_median": auc_ci["auc_ci_median"],
        "auc_ci_n_boot": auc_ci["n_boot_valid"],
        "pr_auc_ci_low": auc_ci["pr_auc_ci_low"],
        "pr_auc_ci_high": auc_ci["pr_auc_ci_high"],
        "permutation_p_value": permutation_null["permutation_p_value"],
        "permutation_mean_auc": permutation_null["permutation_mean_auc"],
        "threshold_metric_ci": threshold_ci,
        "validation_score_diagnostics": score_diagnostics(y_val, val_scores, threshold),
        "test_score_diagnostics": score_diagnostics(y_test, test_scores, threshold),
        "input_sanitization": sanitization,
        "split_leakage_audit": split_leakage_audit,
        "tp": threshold_metrics["tp"],
        "fp": threshold_metrics["fp"],
        "tn": threshold_metrics["tn"],
        "fn": threshold_metrics["fn"],
        "n_fit": int(len(y_fit)),
        "n_validation": int(len(y_val)),
        "n_test": int(len(y_test)),
        "group_key": args.group_key,
        "epsilon_smoothing": args.epsilon_smoothing,
    }

    with open(out_dir / "results.json", "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    split_manifest = {
        "fit_files": sorted({s.source_file for s in fit_samples}),
        "validation_files": sorted({s.source_file for s in val_samples}),
        "test_files": sorted({s.source_file for s in test_samples}),
    }
    with open(out_dir / "split_manifest.json", "w", encoding="utf-8") as f:
        json.dump(split_manifest, f, indent=2)

    clf.save(out_dir / "bert_model")
    np.savez(
        out_dir / "bert_scores.npz",
        y_val=y_val,
        val_scores=val_scores,
        y_test=y_test,
        test_scores=test_scores,
        threshold=np.array([threshold]),
    )
    write_scores_csv(out_dir / "validation_scores.csv", val_samples, y_val, val_scores)
    write_scores_csv(out_dir / "test_scores.csv", test_samples, y_test, test_scores)

    plot_roc(
        fpr,
        tpr,
        roc_auc,
        f"BERT semantic {'with context' if args.bert_context else 'without context'}",
        out_dir / "roc_curve.png",
    )

    return results


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------
def main() -> None:
    args = parse_args()

    if args.classifier == "bert" and args.features != "semantic":
        raise ValueError("Use --classifier bert only with --features semantic")

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    with open(out_dir / "args.json", "w", encoding="utf-8") as f:
        json.dump(vars(args), f, indent=2)

    print("\n=== DeployStega Adversarial Evaluation ===")
    print(f"Features      : {args.features}")
    print(f"Classifier    : {args.classifier}")
    print(f"Benign dir    : {args.benign_dir}")
    print(f"Covert dir    : {args.covert_dir}")
    print(f"Target FPR    : {args.target_fpr}")
    print(f"Test size     : {args.test_size}")
    print(f"Validation    : {args.validation_size}")
    print(f"Seed          : {args.seed}")
    print(f"User key      : {args.user_key}")
    print(f"Group key     : {args.group_key}")
    print(f"Output dir    : {out_dir}\n")

    if args.classifier == "bert":
        results = run_bert_evaluation(args)
    else:
        results = run_engineered_evaluation(args)

    print("\n=== Results ===")
    print(f"Validation FPR       : {results['validation_fpr']:.4f}")
    print(f"Validation TPR       : {results['validation_tpr']:.4f}")
    print(f"Test actual FPR      : {results['actual_fpr']:.4f}")
    print(f"Test TPR             : {results['tpr']:.4f}")
    print(f"Empirical epsilon    : {results['epsilon']:.4f}")
    print(f"ROC AUC              : {results['roc_auc']:.4f}")
    print(f"\nResults saved to {out_dir}")


if __name__ == "__main__":
    main()
