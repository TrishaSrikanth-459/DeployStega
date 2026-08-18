#!/usr/bin/env python3
"""Run prospective matched experiments for every declared payload capacity.

Each capacity point references a complete matched-baseline matrix. Detectors are
retrained at every point; frozen scores are never filtered post hoc.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(SCRIPTS_DIR))

from run_matched_baselines import MatchedMatrixError, run_matrix  # noqa: E402


def _result_evidence_labels(
    manifest: Dict[str, Any],
    *,
    allow_development_incomplete: bool,
    technical_smoke: bool,
) -> Dict[str, Any]:
    """Return fail-closed evidence labels for the selected execution mode."""
    if technical_smoke:
        return {
            "analysis_type": "technical_all_arm_execution_smoke",
            "evidence_stage": "technical_smoke_spent_partition",
            "paper_claim_eligible": False,
        }
    return {
        "analysis_type": "prospective_retrained_capacity_sweep",
        "evidence_stage": manifest.get("evidence_stage", "final"),
        "paper_claim_eligible": not allow_development_incomplete,
    }


def _write_capacity_checkpoint(
    *,
    output_root: Path,
    settings: List[Dict[str, Any]],
    expected_setting_count: int,
    status: str,
) -> None:
    value = {
        "schema_version": 1,
        "status": status,
        "expected_setting_count": expected_setting_count,
        "completed_setting_count": len(settings),
        "settings": settings,
    }
    destination = output_root / "capacity_checkpoint.json"
    temporary = destination.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capacity-manifest", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--observer-views", default="raw,drop_lm_length")
    parser.add_argument("--seeds", default="42,43,44,45,46")
    parser.add_argument("--features", choices=["behavioral", "semantic", "cross"], default="cross")
    parser.add_argument("--classifier", choices=["logistic", "rf", "svm"], default="rf")
    parser.add_argument("--target-fpr", type=float, default=0.05)
    parser.add_argument("--test-size", type=float, default=0.3)
    parser.add_argument("--validation-size", type=float, default=0.2)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--experiment-manifest", default="experiments/experiment_manifest.json")
    parser.add_argument("--semantic-lm-revision", default="")
    parser.add_argument("--semantic-embedding-revision", default="")
    parser.add_argument("--semantic-cache-path", default="")
    parser.add_argument("--equivalence-margin", type=float, default=0.05)
    parser.add_argument("--minimum-test-groups", type=int, default=100)
    parser.add_argument(
        "--only-capacity-bits",
        type=int,
        help="Run exactly one declared capacity without changing its frozen analysis.",
    )
    execution_mode = parser.add_mutually_exclusive_group()
    execution_mode.add_argument(
        "--allow-development-incomplete",
        action="store_true",
        help="Allow only the explicitly labeled v3 development two-arm matrix.",
    )
    execution_mode.add_argument(
        "--technical-smoke",
        action="store_true",
        help=(
            "Run a complete matrix only to validate execution. Results are forcibly "
            "labeled non-paper technical evidence from a spent partition."
        ),
    )
    args = parser.parse_args()

    manifest = json.loads(args.capacity_manifest.read_text(encoding="utf-8"))
    if int(manifest.get("schema_version") or 0) != 1:
        raise MatchedMatrixError("capacity manifest schema_version must be 1")
    if args.allow_development_incomplete:
        if (
            manifest.get("analysis_type")
            != "trace_permutation_v3_development_capacity_sweep"
            or manifest.get("evidence_stage") != "development_only"
            or manifest.get("paper_claim_eligible") is not False
            or manifest.get("final_partition_acquired") is not False
        ):
            raise MatchedMatrixError(
                "incomplete matrices are allowed only for the explicit v3 development sweep"
            )
    settings = manifest.get("settings")
    if not isinstance(settings, list) or not settings:
        raise MatchedMatrixError("capacity manifest must contain non-empty settings")
    if args.only_capacity_bits is not None:
        settings = [
            setting
            for setting in settings
            if int(setting["useful_payload_bits"]) == args.only_capacity_bits
        ]
        if len(settings) != 1:
            raise MatchedMatrixError(
                f"capacity {args.only_capacity_bits} must appear exactly once in the manifest"
            )
    views = [value.strip() for value in args.observer_views.split(",") if value.strip()]
    seeds = [int(value.strip()) for value in args.seeds.split(",") if value.strip()]
    results: List[Dict[str, Any]] = []
    args.output_root.mkdir(parents=True, exist_ok=True)
    _write_capacity_checkpoint(
        output_root=args.output_root,
        settings=results,
        expected_setting_count=len(settings),
        status="in_progress",
    )

    for setting in settings:
        useful_bits = int(setting["useful_payload_bits"])
        print(
            "LIVE_CAPACITY "
            + json.dumps(
                {
                    "schema_version": 1,
                    "status": "started",
                    "useful_payload_bits": useful_bits,
                    "completed_setting_count": len(results),
                    "expected_setting_count": len(settings),
                },
                sort_keys=True,
            ),
            flush=True,
        )
        matrix_path = Path(setting["matrix"])
        if not matrix_path.is_absolute():
            matrix_path = (args.capacity_manifest.parent / matrix_path).resolve()
        setting_output = args.output_root / f"capacity_{useful_bits:06d}_bits"
        result = run_matrix(
            matrix_path=matrix_path,
            output_root=setting_output,
            observer_views=views,
            seeds=seeds,
            features=args.features,
            classifier=args.classifier,
            target_fpr=args.target_fpr,
            test_size=args.test_size,
            validation_size=args.validation_size,
            workers=args.workers,
            manifest_path=args.experiment_manifest,
            allow_incomplete=args.allow_development_incomplete,
            semantic_lm_revision=args.semantic_lm_revision,
            semantic_embedding_revision=args.semantic_embedding_revision,
            semantic_cache_path=args.semantic_cache_path,
            equivalence_margin=args.equivalence_margin,
            minimum_test_groups=args.minimum_test_groups,
        )
        observed_bits = result["validation"]["useful_payload_bit_values"]
        if observed_bits != [useful_bits]:
            raise MatchedMatrixError(
                f"setting declares {useful_bits} useful bits but payload manifests contain {observed_bits}"
            )
        results.append(
            {
                "useful_payload_bits": useful_bits,
                "matrix": str(matrix_path),
                "output": str(setting_output),
                "runs": result["runs"],
                "paired_auc_differences": result["paired_auc_differences"],
            }
        )
        _write_capacity_checkpoint(
            output_root=args.output_root,
            settings=results,
            expected_setting_count=len(settings),
            status="in_progress",
        )
        print(
            "LIVE_CAPACITY "
            + json.dumps(
                {
                    "schema_version": 1,
                    "status": "completed",
                    "useful_payload_bits": useful_bits,
                    "completed_setting_count": len(results),
                    "expected_setting_count": len(settings),
                },
                sort_keys=True,
            ),
            flush=True,
        )

    evidence_labels = _result_evidence_labels(
        manifest,
        allow_development_incomplete=args.allow_development_incomplete,
        technical_smoke=args.technical_smoke,
    )
    summary = {
        "schema_version": 1,
        "analysis_type": evidence_labels["analysis_type"],
        "post_hoc_score_filtering": False,
        "evidence_stage": evidence_labels["evidence_stage"],
        "paper_claim_eligible": evidence_labels["paper_claim_eligible"],
        "settings": results,
    }
    (args.output_root / "capacity_results.json").write_text(
        json.dumps(summary, indent=2) + "\n",
        encoding="utf-8",
    )
    _write_capacity_checkpoint(
        output_root=args.output_root,
        settings=results,
        expected_setting_count=len(settings),
        status="complete",
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
