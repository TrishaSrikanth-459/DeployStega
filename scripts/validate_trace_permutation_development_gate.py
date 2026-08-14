#!/usr/bin/env python3
"""Fail closed unless the complete v3 development evidence clears every gate."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


EXPECTED_CAPACITIES = {32, 64, 128, 256}
EXPECTED_VIEWS = {"raw", "drop_lm_length"}
EXPECTED_SEEDS = {42, 43, 44, 45, 46}
EXPECTED_ARMS = {"no_payload", "deploystega"}
REQUIRED_ORDER_FEATURES = {
    "semantic.adjacent_cos_mean",
    "semantic.adjacent_cos_std",
    "semantic.adjacent_token_jaccard_mean",
    "semantic.adjacent_token_jaccard_std",
}


def _resolve(base: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (base / path).resolve()


def _decode_gate(capacity_manifest: Path) -> list[str]:
    failures = []
    manifest = json.loads(capacity_manifest.read_text(encoding="utf-8"))
    if (
        manifest.get("analysis_type")
        != "trace_permutation_v3_development_capacity_sweep"
        or manifest.get("evidence_stage") != "development_only"
        or manifest.get("paper_claim_eligible") is not False
        or manifest.get("final_partition_acquired") is not False
    ):
        failures.append("capacity manifest is not locked to v3 development-only evidence")
        return failures
    for setting in manifest.get("settings") or []:
        matrix_path = _resolve(capacity_manifest.parent, str(setting["matrix"]))
        matrix = json.loads(matrix_path.read_text(encoding="utf-8"))
        if set(matrix.get("arms") or {}) != EXPECTED_ARMS:
            failures.append(f"{matrix_path}: development matrix arm set changed")
            continue
        payload_path = _resolve(
            matrix_path.parent,
            str(matrix["arms"]["deploystega"]["payload_manifest"]),
        )
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
        records = payload.get("records") or []
        if not records or not all(record.get("decode_success") is True for record in records):
            failures.append(f"{payload_path}: independent decode gate failed")
    return failures


def validate(
    *,
    capacity_manifest: Path,
    result_root: Path,
) -> dict[str, Any]:
    failures = _decode_gate(capacity_manifest)
    summary_path = result_root / "capacity_results.json"
    if not summary_path.is_file():
        failures.append("capacity_results.json is missing")
        summary = {}
    else:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if summary.get("evidence_stage") != "development_only":
        failures.append("result summary is not development-only")
    if summary.get("paper_claim_eligible") is not False:
        failures.append("development result incorrectly permits a paper claim")

    settings = summary.get("settings") or []
    observed_capacities = {
        int(setting["useful_payload_bits"]) for setting in settings
    }
    if observed_capacities != EXPECTED_CAPACITIES:
        failures.append(
            f"capacity set is {sorted(observed_capacities)}, expected {sorted(EXPECTED_CAPACITIES)}"
        )

    run_keys = set()
    equivalence_failures = []
    missing_order_features = []
    for setting in settings:
        capacity = int(setting["useful_payload_bits"])
        for run in setting.get("runs") or []:
            key = (
                capacity,
                str(run["observer_view"]),
                int(run["seed"]),
                str(run["arm"]),
            )
            run_keys.add(key)
            decision = run.get("preregistered_equivalence") or {}
            if decision.get("equivalent") is not True:
                equivalence_failures.append(
                    {
                        "capacity": capacity,
                        "view": key[1],
                        "seed": key[2],
                        "arm": key[3],
                        "auc": run.get("roc_auc"),
                        "ci": [run.get("auc_ci_low"), run.get("auc_ci_high")],
                        "status": decision.get("status"),
                    }
                )
            if key[3] == "deploystega":
                output_dir = Path(str(run.get("output_dir") or ""))
                if not output_dir.is_absolute():
                    output_dir = result_root / output_dir
                names_path = output_dir / "feature_names.json"
                if not names_path.is_file():
                    missing_order_features.append(
                        {"capacity": capacity, "view": key[1], "seed": key[2], "missing": "feature_names.json"}
                    )
                else:
                    names = set(json.loads(names_path.read_text(encoding="utf-8")))
                    missing = sorted(REQUIRED_ORDER_FEATURES - names)
                    if missing:
                        missing_order_features.append(
                            {"capacity": capacity, "view": key[1], "seed": key[2], "missing": missing}
                        )

    expected_keys = {
        (capacity, view, seed, arm)
        for capacity in EXPECTED_CAPACITIES
        for view in EXPECTED_VIEWS
        for seed in EXPECTED_SEEDS
        for arm in EXPECTED_ARMS
    }
    missing_runs = sorted(expected_keys - run_keys)
    unexpected_runs = sorted(run_keys - expected_keys)
    if missing_runs:
        failures.append(f"{len(missing_runs)} required development runs are missing")
    if unexpected_runs:
        failures.append(f"{len(unexpected_runs)} unexpected development runs are present")
    if equivalence_failures:
        failures.append(
            f"{len(equivalence_failures)} runs fail the preregistered equivalence criterion"
        )
    if missing_order_features:
        failures.append(
            f"{len(missing_order_features)} DeployStega runs lack required order-sensitive features"
        )

    return {
        "schema_version": 1,
        "gate": "trace_permutation_v3_development_before_new_final_acquisition",
        "status": "pass" if not failures else "fail",
        "new_final_acquisition_authorized": not failures,
        "requirements": {
            "capacities": sorted(EXPECTED_CAPACITIES),
            "observer_views": sorted(EXPECTED_VIEWS),
            "seeds": sorted(EXPECTED_SEEDS),
            "arms": sorted(EXPECTED_ARMS),
            "equivalence": "every 95% AUC CI wholly inside [0.45, 0.55]",
            "order_features": sorted(REQUIRED_ORDER_FEATURES),
            "independent_decode": "every record succeeds",
        },
        "observed_run_count": len(run_keys),
        "expected_run_count": len(expected_keys),
        "missing_runs": missing_runs,
        "unexpected_runs": unexpected_runs,
        "equivalence_failures": equivalence_failures,
        "missing_order_features": missing_order_features,
        "failures": failures,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capacity-manifest", type=Path, required=True)
    parser.add_argument("--result-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--enforce", action="store_true")
    args = parser.parse_args()
    report = validate(
        capacity_manifest=args.capacity_manifest.resolve(),
        result_root=args.result_root.resolve(),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    if args.enforce and report["status"] != "pass":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
