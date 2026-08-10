#!/usr/bin/env python3
"""
Ablation experiments for DeployStega.

This script is intentionally a thin wrapper around adversarial_evaluation.py.
It runs multiple adversarial evaluation configurations and writes one summary
CSV for comparison.

Canonical logic lives in adversarial_evaluation.py:
- grouped train/validation/test splits
- feature extraction and vector schema
- validation-calibrated target-FPR threshold
- held-out test AUC / TPR / FPR / empirical epsilon
- behavioral, semantic, and cross-layer evaluation modes

Usage:
    python run_ablation.py --benign-dir /path/to/benign_datasets \
                           --covert-dir /path/to/covert_datasets \
                           [--manifest experiments/experiment_manifest.json] \
                           [--output-root ablation_results] \
                           [--target-fpr 0.05] \
                           [--test-size 0.3] \
                           [--validation-size 0.2] \
                           [--seed 42] \
                           [--include-bert]
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import time
from argparse import Namespace
from pathlib import Path
from typing import Any, Dict, List


SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent

# Make both project imports and same-directory script imports work whether this
# file is launched from project root or from scripts/.
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(SCRIPT_DIR))

from adversarial_evaluation import run_bert_evaluation, run_engineered_evaluation
from build_structural_parity_dataset import build_structural_parity_dataset


DEFAULT_PARITY_MAX_PAIRS = 500


# ----------------------------------------------------------------------
# Argument parsing
# ----------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Ablation experiments for DeployStega")
    parser.add_argument(
        "--benign-dir",
        required=True,
        help="Directory containing benign dataset files (JSONL)",
    )
    parser.add_argument(
        "--covert-dir",
        required=True,
        help="Directory containing covert dataset files (JSONL)",
    )
    parser.add_argument(
        "--manifest",
        default="experiments/experiment_manifest.json",
        help="Path to experiment manifest. Used only for epoch timing metadata.",
    )
    parser.add_argument(
        "--output-root",
        default="ablation_results",
        help="Root directory to save ablation results",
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
        "--user-key",
        type=str,
        default="role",
        help="How to group records into traces for behavioral features (supported: role, role_epoch, none)",
    )
    parser.add_argument(
        "--group-key",
        type=str,
        default="user_key",
        help="JSONL field used for grouped train/validation/test splitting",
    )
    parser.add_argument(
        "--epsilon-smoothing",
        type=float,
        default=1e-6,
        help="Smoothing used in log((TPR+s)/(FPR+s))",
    )
    parser.add_argument(
        "--preclassifier-normalization",
        choices=["raw", "drop_lm", "drop_lm_length"],
        default="raw",
        help="Prespecified observer view applied identically to every ablation",
    )
    parser.add_argument(
        "--allow-schema-mismatch",
        action="store_true",
        help="Legacy diagnostic only; primary experiments must leave this disabled",
    )
    parser.add_argument(
        "--semantic-lm-revision",
        help="Immutable 40-character LM commit required by raw semantic/cross views",
    )
    parser.add_argument(
        "--semantic-embedding-revision",
        help="Immutable 40-character embedding-model commit required by raw/drop_lm views",
    )
    parser.add_argument(
        "--include-bert",
        action="store_true",
        help="Also run BERT semantic detector ablations",
    )
    parser.add_argument(
        "--include-bert-context",
        action="store_true",
        help="When --include-bert is set, also run BERT with artifact/context text",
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
        help="Required immutable Hugging Face commit hash with --include-bert",
    )
    parser.add_argument(
        "--no-structural-parity",
        dest="no_structural_parity",
        action="store_true",
        default=True,
        help=(
            "Run directly on the supplied benign/covert traces. This is the default "
            "because structural-parity inputs are diagnostic and can mask semantic "
            "differences if misused."
        ),
    )
    parser.add_argument(
        "--structural-parity",
        dest="no_structural_parity",
        action="store_false",
        help=(
            "Build exact pairs from the final held-out carrier, generated trace, and "
            "protocol-v2 session manifest."
        ),
    )
    parser.add_argument(
        "--generation-summary",
        help="Protocol-v2 generation_summary.json; required with --structural-parity",
    )
    parser.add_argument(
        "--session-manifest-dir",
        help="Protocol-v2 receiver_session_manifests directory; required with --structural-parity",
    )
    parser.add_argument(
        "--parity-max-pairs",
        type=int,
        default=DEFAULT_PARITY_MAX_PAIRS,
        help=(
            "Cap on structurally paired files. Default keeps parity ablations tractable; "
            "set to 0 for the full uncapped paired dataset."
        ),
    )
    parser.add_argument(
        "--configs",
        type=str,
        default="",
        help="Optional comma-separated ablation config names to run.",
    )
    parser.add_argument(
        "--parity-role",
        type=str,
        default="sender",
        help="Role label assigned to both benign and covert paired carrier events.",
    )
    parser.add_argument(
        "--overwrite-parity",
        action="store_true",
        help="Replace an existing structural_parity_inputs directory",
    )
    return parser.parse_args()


# ----------------------------------------------------------------------
# Configs
# ----------------------------------------------------------------------
def build_ablation_configs(args: argparse.Namespace) -> List[Dict[str, Any]]:
    configs: List[Dict[str, Any]] = [
        {
            "name": "behavioral_only_rf",
            "features": "behavioral",
            "classifier": "rf",
            "bert_context": False,
        },
        {
            "name": "semantic_only_rf",
            "features": "semantic",
            "classifier": "rf",
            "bert_context": False,
        },
        {
            "name": "baseline_cross_rf",
            "features": "cross",
            "classifier": "rf",
            "bert_context": False,
        },
        {
            "name": "baseline_cross_lr",
            "features": "cross",
            "classifier": "logistic",
            "bert_context": False,
        },
        {
            "name": "baseline_cross_svm",
            "features": "cross",
            "classifier": "svm",
            "bert_context": False,
        },
    ]

    if args.include_bert:
        configs.append(
            {
                "name": "semantic_bert",
                "features": "semantic",
                "classifier": "bert",
                "bert_context": False,
            }
        )

        if args.include_bert_context:
            configs.append(
                {
                    "name": "semantic_bert_with_context",
                    "features": "semantic",
                    "classifier": "bert",
                    "bert_context": True,
                }
            )

    if args.configs:
        requested = [name.strip() for name in args.configs.split(",") if name.strip()]
        known = {cfg["name"] for cfg in configs}
        unknown = sorted(set(requested) - known)
        if unknown:
            raise ValueError(f"Unknown --configs entries: {', '.join(unknown)}")
        requested_set = set(requested)
        configs = [cfg for cfg in configs if cfg["name"] in requested_set]

    return configs


def make_eval_args(
    args: argparse.Namespace,
    cfg: Dict[str, Any],
    output_dir: Path,
) -> argparse.Namespace:
    return Namespace(
        features=cfg["features"],
        classifier=cfg["classifier"],
        bert_context=bool(cfg.get("bert_context", False)),
        benign_dir=args.benign_dir,
        covert_dir=args.covert_dir,
        target_fpr=args.target_fpr,
        test_size=args.test_size,
        validation_size=args.validation_size,
        seed=args.seed,
        output_dir=str(output_dir),
        manifest_path=args.manifest,
        workers=args.workers,
        no_progress=args.no_progress,
        max_samples=args.max_samples,
        bert_epochs=args.bert_epochs,
        bert_batch_size=args.bert_batch_size,
        bert_max_length=args.bert_max_length,
        bert_model_name=args.bert_model_name,
        bert_model_revision=args.bert_model_revision,
        user_key=args.user_key,
        group_key=args.group_key,
        epsilon_smoothing=args.epsilon_smoothing,
        preclassifier_normalization=args.preclassifier_normalization,
        allow_schema_mismatch=args.allow_schema_mismatch,
        semantic_lm_revision=args.semantic_lm_revision,
        semantic_embedding_revision=args.semantic_embedding_revision,
    )


# ----------------------------------------------------------------------
# Summary helpers
# ----------------------------------------------------------------------
def get_result_value(results: Dict[str, Any], key: str, default: Any = math.nan) -> Any:
    value = results.get(key, default)
    if value is None:
        return default
    return value


def make_success_row(cfg: Dict[str, Any], results: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "name": cfg["name"],
        "features": cfg["features"],
        "classifier": cfg["classifier"],
        "bert_context": bool(cfg.get("bert_context", False)),
        "epsilon": get_result_value(results, "epsilon"),
        "roc_auc": get_result_value(results, "roc_auc"),
        "target_fpr": get_result_value(results, "target_fpr"),
        "validation_threshold": get_result_value(results, "validation_threshold"),
        "validation_fpr": get_result_value(results, "validation_fpr"),
        "validation_tpr": get_result_value(results, "validation_tpr"),
        "actual_fpr": get_result_value(results, "actual_fpr"),
        "tpr": get_result_value(results, "tpr"),
        "tp": get_result_value(results, "tp"),
        "fp": get_result_value(results, "fp"),
        "tn": get_result_value(results, "tn"),
        "fn": get_result_value(results, "fn"),
        "feature_dim": get_result_value(results, "feature_dim", ""),
        "n_fit": get_result_value(results, "n_fit"),
        "n_validation": get_result_value(results, "n_validation"),
        "n_test": get_result_value(results, "n_test"),
        "error": "",
    }


def make_error_row(cfg: Dict[str, Any], err: Exception) -> Dict[str, Any]:
    return {
        "name": cfg["name"],
        "features": cfg["features"],
        "classifier": cfg["classifier"],
        "bert_context": bool(cfg.get("bert_context", False)),
        "epsilon": math.nan,
        "roc_auc": math.nan,
        "target_fpr": math.nan,
        "validation_threshold": math.nan,
        "validation_fpr": math.nan,
        "validation_tpr": math.nan,
        "actual_fpr": math.nan,
        "tpr": math.nan,
        "tp": math.nan,
        "fp": math.nan,
        "tn": math.nan,
        "fn": math.nan,
        "feature_dim": "",
        "n_fit": 0,
        "n_validation": 0,
        "n_test": 0,
        "error": str(err),
    }


SUMMARY_FIELDNAMES = [
    "name",
    "features",
    "classifier",
    "bert_context",
    "epsilon",
    "roc_auc",
    "target_fpr",
    "validation_threshold",
    "validation_fpr",
    "validation_tpr",
    "actual_fpr",
    "tpr",
    "tp",
    "fp",
    "tn",
    "fn",
    "feature_dim",
    "n_fit",
    "n_validation",
    "n_test",
    "error",
]


def write_summary_files(output_root: Path, summary: List[Dict[str, Any]]) -> None:
    csv_path = output_root / "ablation_summary.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SUMMARY_FIELDNAMES)
        writer.writeheader()
        writer.writerows(summary)

    with open(output_root / "ablation_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)


def write_status(path: Path, payload: Dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------
def main() -> None:
    args = parse_args()

    output_root = Path(args.output_root)
    output_root.mkdir(parents=True, exist_ok=True)

    original_inputs = {"benign_dir": args.benign_dir, "covert_dir": args.covert_dir}
    structural_parity_summary = None
    if not args.no_structural_parity:
        if not args.generation_summary or not args.session_manifest_dir:
            raise ValueError(
                "--structural-parity requires --generation-summary and --session-manifest-dir"
            )
        parity_root = output_root / "structural_parity_inputs"
        parity_pair_cap = None if args.parity_max_pairs == 0 else args.parity_max_pairs
        parity_benign, parity_covert, structural_parity_summary = build_structural_parity_dataset(
            args.benign_dir,
            args.covert_dir,
            parity_root,
            generation_summary_path=args.generation_summary,
            session_manifest_dir=args.session_manifest_dir,
            max_pairs=parity_pair_cap,
            role=args.parity_role,
            overwrite=args.overwrite_parity,
        )
        args.benign_dir = str(parity_benign)
        args.covert_dir = str(parity_covert)
        print("\nStructural parity inputs enabled.")
        print(f"Original benign dir: {original_inputs['benign_dir']}")
        print(f"Original covert dir: {original_inputs['covert_dir']}")
        print(f"Parity benign dir  : {args.benign_dir}")
        print(f"Parity covert dir  : {args.covert_dir}")
        print(f"Paired files       : {structural_parity_summary['pair_count']}")
        print(f"Construction      : {structural_parity_summary.get('construction')}")
        print(f"Post-hoc overlay  : {structural_parity_summary.get('post_hoc_payload_overlay')}")

    run_args = vars(args).copy()
    run_args["original_inputs"] = original_inputs
    run_args["structural_parity_enabled"] = not args.no_structural_parity
    run_args["structural_parity_summary"] = structural_parity_summary
    with open(output_root / "ablation_args.json", "w", encoding="utf-8") as f:
        json.dump(run_args, f, indent=2)

    configs = build_ablation_configs(args)

    summary: List[Dict[str, Any]] = []

    for cfg in configs:
        print("\n" + "=" * 72)
        print(f"Running ablation: {cfg['name']}")
        print(f"Features        : {cfg['features']}")
        print(f"Classifier      : {cfg['classifier']}")
        if cfg["classifier"] == "bert":
            print(f"BERT context    : {'enabled' if cfg.get('bert_context') else 'disabled'}")
        print("=" * 72)

        out_dir = output_root / cfg["name"]
        out_dir.mkdir(parents=True, exist_ok=True)
        eval_args = make_eval_args(args, cfg, out_dir)
        status_path = out_dir / "status.json"
        started_at = time.time()
        write_status(
            status_path,
            {
                "state": "running",
                "name": cfg["name"],
                "features": cfg["features"],
                "classifier": cfg["classifier"],
                "started_unix": started_at,
            },
        )

        try:
            if cfg["classifier"] == "bert":
                results = run_bert_evaluation(eval_args)
            else:
                results = run_engineered_evaluation(eval_args)

            row = make_success_row(cfg, results)
            summary.append(row)
            write_status(
                status_path,
                {
                    "state": "complete",
                    "name": cfg["name"],
                    "features": cfg["features"],
                    "classifier": cfg["classifier"],
                    "started_unix": started_at,
                    "finished_unix": time.time(),
                    "elapsed_seconds": time.time() - started_at,
                    "results": row,
                },
            )
            write_summary_files(output_root, summary)

        except Exception as err:
            print(f"Error in {cfg['name']}: {err}")
            out_dir.mkdir(parents=True, exist_ok=True)
            error_payload = {
                "name": cfg["name"],
                "features": cfg["features"],
                "classifier": cfg["classifier"],
                "bert_context": bool(cfg.get("bert_context", False)),
                "error": str(err),
            }
            with open(out_dir / "error.json", "w", encoding="utf-8") as f:
                json.dump(error_payload, f, indent=2)
            write_status(
                status_path,
                {
                    "state": "failed",
                    "name": cfg["name"],
                    "features": cfg["features"],
                    "classifier": cfg["classifier"],
                    "started_unix": started_at,
                    "finished_unix": time.time(),
                    "elapsed_seconds": time.time() - started_at,
                    "error": str(err),
                },
            )
            summary.append(make_error_row(cfg, err))
            write_summary_files(output_root, summary)

    csv_path = output_root / "ablation_summary.csv"
    fieldnames = [
        "name",
        "features",
        "classifier",
        "bert_context",
        "epsilon",
        "roc_auc",
        "target_fpr",
        "validation_threshold",
        "validation_fpr",
        "validation_tpr",
        "actual_fpr",
        "tpr",
        "tp",
        "fp",
        "tn",
        "fn",
        "feature_dim",
        "n_fit",
        "n_validation",
        "n_test",
        "error",
    ]

    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(summary)

    with open(output_root / "ablation_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)

    print(f"\nAblation summary saved to {csv_path}")


if __name__ == "__main__":
    main()
