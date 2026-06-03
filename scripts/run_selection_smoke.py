"""
Semantic smoke test for selection-based payload encoding.

Generates covert traces where payload events carry real benign bodies (selected
by index from a shared codebook), then evaluates AUC against the benign eval class.
No Azure / LLM calls required.

Usage:
    python scripts/run_selection_smoke.py [options]

    --benign-eval-dir   Dir with user_*.jsonl benign eval files (defaults to latest fair v5)
    --output-root       Where to write covert traces + eval results
    --num-traces        How many covert sender traces to generate (default 16)
    --seed              RNG seed (default 42)
    --max-eval-files    Cap on benign/covert files used in the eval (default 40)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(SCRIPTS_DIR))

from runtime_env import apply_memory_limit, load_env_file

load_env_file(PROJECT_ROOT)
apply_memory_limit()

from routing.semantic.selection_encoder import (
    SelectionEncoder,
    load_codebooks_from_traces,
)


# ──────────────────────────────────────────────────────────────────────────────
# Trace generation
# ──────────────────────────────────────────────────────────────────────────────

TEXT_KEYS = ("semantic_text", "text", "body", "message", "content", "title")

SAMPLE_SECRETS = [
    "hello world",
    "secret message 42",
    "covert channel test",
    "steganography works",
    "the quick brown fox",
    "deploystega selection",
    "payload encoded here",
    "bits in bodies",
    "semantic stego",
    "selection encoder v1",
    "channel capacity test",
    "benign body selection",
    "zero perplexity cost",
    "real text payload",
    "no llm required",
    "pure selection scheme",
]


def _event_text(event: Dict[str, Any]) -> str:
    for key in TEXT_KEYS:
        v = event.get(key)
        if v and str(v).strip():
            return str(v).strip()[:4000]
    return ""


def load_benign_events(benign_eval_dir: Path) -> Dict[str, List[Dict[str, Any]]]:
    """Load edit events grouped by artifact_class from benign eval files."""
    by_class: Dict[str, List[Dict[str, Any]]] = {}
    for fp in sorted(benign_eval_dir.glob("user_*.jsonl")):
        try:
            with fp.open(encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        e = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(e, dict) or "epoch" not in e:
                        continue
                    cls = str(e.get("artifact_class") or "")
                    action = str(e.get("action") or e.get("action_type") or "")
                    if cls in ("PullRequest", "Issue") and action == "edit" and _event_text(e):
                        by_class.setdefault(cls, []).append(e)
        except Exception:
            continue
    return by_class


def build_selection_covert_traces(
    benign_eval_dir: Path,
    output_sender_dir: Path,
    encoder: SelectionEncoder,
    num_traces: int,
    cover_pool: Dict[str, List[str]],
    seed: int,
) -> int:
    """Generate covert sender traces using selection-based payload encoding.

    Each trace encodes one short secret. Payload events carry a real benign body
    selected by index from the codebook; cover events carry a random pool body.
    Routing metadata (identifier, url, artifact_class) is borrowed from the benign
    eval files so the trace structure mirrors the benign distribution.
    """
    output_sender_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)

    # Load benign event templates so we have real identifiers / URLs
    benign_templates = load_benign_events(benign_eval_dir)
    all_templates: List[Dict[str, Any]] = []
    for events in benign_templates.values():
        all_templates.extend(events)
    if not all_templates:
        raise RuntimeError(f"No benign edit events found in {benign_eval_dir}")

    # Shuffle templates so repeated calls produce diverse traces
    rng.shuffle(all_templates)
    template_pool = all_templates  # rotate through

    written = 0
    for trace_idx in range(num_traces):
        secret = SAMPLE_SECRETS[trace_idx % len(SAMPLE_SECRETS)]
        secret_id = f"{trace_idx:06d}"
        user_key = f"covert_{secret_id}"
        experiment_id = f"covert_{secret_id}"

        # Pick a default artifact_class based on what the encoder can handle
        cls = (
            "PullRequest"
            if "PullRequest" in encoder.codebooks
            else next(iter(encoder.codebooks))
        )

        # Encode secret → sequence of real benign bodies
        encoding = encoder.encode(secret, artifact_class_sequence=[cls] * 200)
        chunks = encoding.chunks

        rows: List[Dict[str, Any]] = []
        epoch = 0

        # Emit payload events: each body shown TWICE on the same artifact (epochs T and T+1).
        # This mirrors the benign eval structure where real artifact edits show the same body
        # twice (per-identifier consistency), keeping ppl_std ≈ 0 for the 2-event eval chunks.
        for chunk in chunks:
            candidates = [t for t in template_pool if t.get("artifact_class") == chunk.artifact_class]
            template = rng.choice(candidates) if candidates else rng.choice(template_pool)
            identifier = template.get("identifier", [])
            url = template.get("url", "")
            for repeat in range(2):
                row: Dict[str, Any] = {
                    "artifact_class": chunk.artifact_class,
                    "action": "edit",
                    "action_type": "edit",
                    "timestamp": 1700000000.0 + epoch * 3600,
                    "identifier": identifier,
                    "url": url,
                    "epoch": epoch,
                    "user_key": user_key,
                    "role": "sender",
                    "experiment_id": experiment_id,
                    "semantic_content_type": f"{chunk.artifact_class}:edit",
                    "semantic_label": "selection_payload",
                    "semantic_text": chunk.body,
                }
                rows.append(row)
                epoch += 1

        # Emit cover events: also paired (same body twice) to match benign structure
        cover_count = max(1, len(chunks) // 2)
        for _ in range(cover_count):
            cover_cls = rng.choice(list(encoder.codebooks.keys()))
            pool = cover_pool.get(cover_cls, [])
            if not pool:
                continue
            cover_body = rng.choice(pool)
            candidates = [t for t in template_pool if t.get("artifact_class") == cover_cls]
            template = rng.choice(candidates) if candidates else rng.choice(template_pool)
            identifier = template.get("identifier", [])
            url = template.get("url", "")
            for repeat in range(2):
                row = {
                    "artifact_class": cover_cls,
                    "action": "edit",
                    "action_type": "edit",
                    "timestamp": 1700000000.0 + epoch * 3600,
                    "identifier": identifier,
                    "url": url,
                    "epoch": epoch,
                    "user_key": user_key,
                    "role": "sender",
                    "experiment_id": experiment_id,
                    "semantic_content_type": f"{cover_cls}:edit",
                    "semantic_label": "selection_cover",
                    "semantic_text": cover_body,
                }
                rows.append(row)
                epoch += 1

        # Add a few view events to match benign trace structure
        for _ in range(3):
            template = rng.choice(template_pool)
            row = {
                "artifact_class": template.get("artifact_class", "Repository"),
                "action": "view",
                "action_type": "view",
                "timestamp": 1700000000.0 + epoch * 3600,
                "identifier": template.get("identifier", []),
                "url": template.get("url", ""),
                "epoch": epoch,
                "user_key": user_key,
                "role": "sender",
                "experiment_id": experiment_id,
            }
            rows.append(row)
            epoch += 1

        out_path = output_sender_dir / f"trace_{secret_id}.jsonl"
        with out_path.open("w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        written += 1

    print(f"[selection] Wrote {written} selection-based covert traces to {output_sender_dir}")
    return written


# ──────────────────────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────────────────────

def find_latest_benign_eval(experiments_dir: Path) -> Optional[Path]:
    """Find the benign_eval dir with the most JSONL files (most data)."""
    candidates = sorted(
        experiments_dir.glob("*/benign_eval"),
        key=lambda p: len(list(p.glob("user_*.jsonl"))),
        reverse=True,
    )
    return candidates[0] if candidates else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Selection-encoder semantic smoke test")
    parser.add_argument("--benign-eval-dir", type=Path, default=None,
                        help="Dir with user_*.jsonl benign eval files")
    parser.add_argument("--output-root", type=Path,
                        default=PROJECT_ROOT / "experiments/selection_smoke_run")
    parser.add_argument("--num-traces", type=int, default=16)
    parser.add_argument("--max-eval-files", type=int, default=40)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--normalized-events-per-file", type=int, default=2)
    parser.add_argument("--length-tolerance", type=float, default=0.30)
    parser.add_argument("--max-chunks-per-source", type=int, default=4)
    parser.add_argument("--eval-test-size", type=float, default=0.4)
    parser.add_argument("--eval-validation-size", type=float, default=0.5)
    parser.add_argument("--codebook-key", default="",
                        help="Key for codebook permutation (empty = unkeyed)")
    parser.add_argument("--allow-single-class-predictions", action="store_true")
    args = parser.parse_args()

    experiments_dir = PROJECT_ROOT / "experiments"
    output_root: Path = args.output_root
    output_root.mkdir(parents=True, exist_ok=True)

    # ── Find benign eval dir ─────────────────────────────────────────────────
    benign_eval_dir = args.benign_eval_dir
    if benign_eval_dir is None:
        benign_eval_dir = find_latest_benign_eval(experiments_dir)
    if benign_eval_dir is None or not benign_eval_dir.exists():
        print("ERROR: No benign_eval dir found. Pass --benign-eval-dir PATH.")
        sys.exit(1)
    print(f"[benign] Using benign eval dir: {benign_eval_dir}")
    print(f"  Files: {len(list(benign_eval_dir.glob('user_*.jsonl')))}")

    # ── Build codebooks from the benign eval dir ─────────────────────────────
    print(f"[codebook] Building selection codebooks from {benign_eval_dir} ...")
    codebooks = load_codebooks_from_traces(str(benign_eval_dir), key=args.codebook_key)
    if not codebooks:
        print("ERROR: No codebooks built. Need JSONL files with 'semantic_text' + 'artifact_class'.")
        sys.exit(1)

    for cls, cb in sorted(codebooks.items()):
        print(f"  {cls}: {cb.size} bodies, {cb.bits_per_selection} bits/selection")

    # ── Cover pool = same pool as codebook (any non-selected body is cover) ──
    cover_pool: Dict[str, List[str]] = {
        cls: list(cb.bodies) for cls, cb in codebooks.items()
    }

    # ── Generate covert traces ───────────────────────────────────────────────
    encoder = SelectionEncoder(
        codebooks,
        default_artifact_class=(
            "PullRequest" if "PullRequest" in codebooks else next(iter(codebooks))
        ),
    )

    covert_sender_dir = output_root / "covert" / "sender"
    if covert_sender_dir.exists():
        shutil.rmtree(covert_sender_dir)

    build_selection_covert_traces(
        benign_eval_dir=benign_eval_dir,
        output_sender_dir=covert_sender_dir,
        encoder=encoder,
        num_traces=args.num_traces,
        cover_pool=cover_pool,
        seed=args.seed,
    )

    # Cap to max_eval_files
    traces = sorted(covert_sender_dir.glob("trace_*.jsonl"))
    if len(traces) > args.max_eval_files:
        for p in traces[args.max_eval_files:]:
            p.unlink()

    # ── Cap benign eval files ────────────────────────────────────────────────
    benign_eval_limited = output_root / "benign_eval_limited"
    if benign_eval_limited.exists():
        shutil.rmtree(benign_eval_limited)
    benign_eval_limited.mkdir(parents=True)
    rng = random.Random(args.seed)
    benign_candidates = sorted(benign_eval_dir.glob("user_*.jsonl"))
    if args.max_eval_files < len(benign_candidates):
        benign_candidates = sorted(rng.sample(benign_candidates, args.max_eval_files))
    for path in benign_candidates:
        shutil.copy2(path, benign_eval_limited / path.name)

    # ── Source-normalized eval ───────────────────────────────────────────────
    from build_source_normalized_dataset import build_source_normalized_dataset, _parse_patterns

    normalized_root = output_root / "source_normalized_eval"
    print(f"\n[norm] Building source-normalized dataset ...")
    eval_benign_dir, eval_covert_dir, norm_summary = build_source_normalized_dataset(
        benign_eval_limited,
        covert_sender_dir,
        normalized_root,
        seed=args.seed,
        max_files_per_class=args.max_eval_files,
        max_events_per_file=args.normalized_events_per_file,
        common_patterns=_parse_patterns("PullRequest:edit,Issue:edit"),
        fixed_timing=True,
        require_distinct_text=True,
        length_tolerance=None if args.length_tolerance < 0 else args.length_tolerance,
        allow_length_confounded=False,
        max_chunks_per_source=None if args.max_chunks_per_source == 0 else args.max_chunks_per_source,
    )

    # ── Adversarial RF eval ──────────────────────────────────────────────────
    from adversarial_evaluation import run_engineered_evaluation
    from argparse import Namespace

    eval_dir = output_root / "eval_semantic_rf"
    eval_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n[eval] Running semantic-only RF adversarial evaluation ...")
    eval_args = Namespace(
        features="semantic",
        classifier="rf",
        bert_context=False,
        benign_dir=str(eval_benign_dir),
        covert_dir=str(eval_covert_dir),
        target_fpr=0.05,
        test_size=args.eval_test_size,
        validation_size=args.eval_validation_size,
        seed=args.seed,
        output_dir=str(eval_dir),
        manifest_path=str(PROJECT_ROOT / "experiments/experiment_manifest.json"),
        workers=1,
        no_progress=False,
        max_samples=1000,
        bert_epochs=3,
        bert_batch_size=16,
        bert_max_length=128,
        user_key="role",
        group_key="user_key",
        epsilon_smoothing=1e-6,
    )
    results = run_engineered_evaluation(eval_args)

    # ── Summary ──────────────────────────────────────────────────────────────
    best_cls = max(codebooks, key=lambda c: codebooks[c].size)
    cb = codebooks[best_cls]

    summary = {
        "encoding": "selection_v1",
        "codebook_key": args.codebook_key or "(unkeyed)",
        "codebooks": {
            cls: {"size": codebooks[cls].size, "bits_per_selection": codebooks[cls].bits_per_selection}
            for cls in sorted(codebooks)
        },
        "roc_auc": results.get("roc_auc"),
        "auc_ci_low": results.get("auc_ci_low"),
        "auc_ci_high": results.get("auc_ci_high"),
        "permutation_p_value": results.get("permutation_p_value"),
        "permutation_mean_auc": results.get("permutation_mean_auc"),
        "length_ablation": results.get("length_ablation"),
        "epsilon": results.get("epsilon"),
        "single_class_prediction": results.get("single_class_prediction"),
        "normalization": norm_summary,
        "eval_mode": "source_normalized_common_support",
        "benign_eval_dir": str(benign_eval_dir),
        "covert_sender_dir": str(covert_sender_dir),
    }

    summary_path = output_root / "selection_smoke_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print("\n=== Selection Smoke Summary ===")
    print(f"  Encoding:        selection_v1  (NO LLM — real benign bodies only)")
    for cls, info in summary["codebooks"].items():
        print(f"  {cls}: pool={info['size']}, {info['bits_per_selection']} bits/event")
    print(f"  roc_auc:         {summary['roc_auc']}")
    print(f"  auc_ci:          [{summary['auc_ci_low']}, {summary['auc_ci_high']}]")
    print(f"  perm_p_value:    {summary['permutation_p_value']}")
    print(f"  length_ablation: {summary['length_ablation']}")
    print(f"  Saved: {summary_path}")
    print()
    print("Compare to v5 LLM baseline: roc_auc=0.934 (ablated=0.898)")
    print("Compare to parity baseline:  roc_auc=0.375 (covert=benign text, p=0.65)")

    if results.get("single_class_prediction") and not args.allow_single_class_predictions:
        raise RuntimeError(
            "Calibrated threshold predicted a single class — too few matched pairs. "
            "Pass --allow-single-class-predictions or increase --num-traces."
        )


if __name__ == "__main__":
    main()
