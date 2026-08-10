#!/usr/bin/env python3
"""Re-evaluate the historical public benchmark under the repaired detector.

This runner deliberately labels its output as historical reanalysis.  The
public benchmark is not a capacity-matched baseline matrix, permission-matched
dyad study, observed receiver deployment, or leakage-resistant new corpus.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from adversarial_evaluation import require_immutable_model_revision, run_engineered_evaluation
from equivalence import auc_equivalence_decision


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benign-dir", type=Path, required=True)
    parser.add_argument("--covert-dir", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--observer-views", default="raw,drop_lm_length")
    parser.add_argument("--seeds", default="42,43,44,45,46")
    parser.add_argument("--semantic-lm-revision", required=True)
    parser.add_argument("--semantic-embedding-revision", required=True)
    parser.add_argument("--semantic-cache-path", default="")
    parser.add_argument("--max-files-per-class", type=int)
    parser.add_argument("--equivalence-margin", type=float, default=0.05)
    parser.add_argument("--minimum-test-groups", type=int, default=100)
    parser.add_argument(
        "--legacy-schema-mismatch-diagnostic",
        action="store_true",
        help=(
            "Permit class-specific feature vocabularies only for the explicitly "
            "non-headline historical sensitivity reanalysis"
        ),
    )
    args = parser.parse_args()

    views = [value.strip() for value in args.observer_views.split(",") if value.strip()]
    invalid = set(views) - {"raw", "drop_lm", "drop_lm_length"}
    if invalid:
        parser.error(f"invalid observer views: {sorted(invalid)}")
    seeds = [int(value.strip()) for value in args.seeds.split(",") if value.strip()]
    if not seeds:
        parser.error("at least one seed is required")
    if "raw" in views:
        require_immutable_model_revision(args.semantic_lm_revision, "semantic LM revision")
    if set(views) & {"raw", "drop_lm"}:
        require_immutable_model_revision(
            args.semantic_embedding_revision,
            "semantic embedding revision",
        )
    if args.output_root.exists() and any(args.output_root.iterdir()):
        raise FileExistsError(f"refusing non-empty output root: {args.output_root}")
    args.output_root.mkdir(parents=True, exist_ok=True)

    runs: list[dict[str, Any]] = []
    for view in views:
        for seed in seeds:
            output_dir = args.output_root / view / f"seed_{seed}"
            evaluation_args = argparse.Namespace(
                features="cross",
                classifier="rf",
                bert_context=False,
                benign_dir=str(args.benign_dir.resolve()),
                covert_dir=str(args.covert_dir.resolve()),
                target_fpr=0.05,
                test_size=0.3,
                validation_size=0.2,
                seed=seed,
                output_dir=str(output_dir),
                manifest_path="",
                workers=1,
                no_progress=False,
                max_samples=10000,
                bert_epochs=3,
                bert_batch_size=16,
                bert_max_length=128,
                user_key="role",
                group_key="user_key",
                epsilon_smoothing=1e-6,
                preclassifier_normalization=view,
                allow_schema_mismatch=args.legacy_schema_mismatch_diagnostic,
                semantic_lm_revision=args.semantic_lm_revision,
                semantic_embedding_revision=args.semantic_embedding_revision,
                semantic_cache_path=args.semantic_cache_path,
                max_files_per_class=args.max_files_per_class,
            )
            result = run_engineered_evaluation(evaluation_args)
            # The released benchmark has one group per file (falling back to
            # each filename stem because no source identity field is present).
            observed_groups = int(result["n_test"])
            runs.append(
                {
                    "observer_view": view,
                    "seed": seed,
                    "roc_auc": result["roc_auc"],
                    "auc_ci_low": result["auc_ci_low"],
                    "auc_ci_high": result["auc_ci_high"],
                    "pr_auc": result["pr_auc"],
                    "tpr": result["tpr"],
                    "actual_fpr": result["actual_fpr"],
                    "equivalence": auc_equivalence_decision(
                        estimate=float(result["roc_auc"]),
                        ci_low=float(result["auc_ci_low"]),
                        ci_high=float(result["auc_ci_high"]),
                        margin=args.equivalence_margin,
                        confidence=0.95,
                        observed_groups=observed_groups,
                        minimum_groups=args.minimum_test_groups,
                    ),
                    "output_dir": str(output_dir),
                }
            )

    summary = {
        "schema_version": 1,
        "analysis_type": "historical_public_benchmark_reanalysis",
        "evidence_label": "historical_reanalysis_not_corrected_matched_evidence",
        "paper_claim_eligible": False,
        "limitations": [
            "not a five-arm capacity-matched baseline matrix",
            "not a chronological identity-disjoint and text-overlap-resistant new corpus",
            "not permission-matched legitimate collaborator dyads",
            "not observed receiver telemetry",
            *(
                ["legacy benchmark has class-specific feature vocabularies; schema mismatch was retained as diagnostic signal"]
                if args.legacy_schema_mismatch_diagnostic
                else []
            ),
        ],
        "benign_dir": str(args.benign_dir.resolve()),
        "covert_dir": str(args.covert_dir.resolve()),
        "observer_views": views,
        "seeds": seeds,
        "max_files_per_class": args.max_files_per_class,
        "legacy_schema_mismatch_diagnostic": args.legacy_schema_mismatch_diagnostic,
        "semantic_model_revisions": {
            "lm": args.semantic_lm_revision,
            "embedding": args.semantic_embedding_revision,
        },
        "equivalence_policy": {
            "confidence": 0.95,
            "auc_margin_around_chance": args.equivalence_margin,
            "minimum_test_groups": args.minimum_test_groups,
            "criterion": "95% group-bootstrap AUC CI wholly inside the closed equivalence region",
        },
        "runs": runs,
    }
    (args.output_root / "historical_benchmark_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
