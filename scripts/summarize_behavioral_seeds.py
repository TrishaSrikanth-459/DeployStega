#!/usr/bin/env python3
"""Aggregate locked behavioral-generator seeds without weakening equivalence."""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
from pathlib import Path
from typing import Any


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def summarize(root: Path, expected_seeds: list[int]) -> dict[str, Any]:
    records = []
    reference_split = None
    reference_model = None
    for seed in expected_seeds:
        path = root / f"seed_{seed}" / "results.json"
        if not path.is_file():
            raise ValueError(f"missing locked seed result: {path}")
        value = json.loads(path.read_text(encoding="utf-8"))
        if int(value.get("seed") or seed) != seed:
            # Older reports did not record seed; the directory binding remains
            # authoritative for those reports. A conflicting explicit seed fails.
            raise ValueError(f"seed result is mislabeled: {path}")
        if reference_split is None:
            reference_split = value.get("source_group_split")
            reference_model = value.get("generator_model")
        elif value.get("source_group_split") != reference_split:
            raise ValueError("locked seeds do not use the same source-group partitions")
        elif value.get("generator_model") != reference_model:
            raise ValueError("locked seeds do not use the same generator model")
        equivalence = value.get("preregistered_equivalence") or {}
        records.append({
            "seed": seed,
            "results_path": str(path.relative_to(root)),
            "results_sha256": _sha256(path),
            "test_auc": float(value["test_auc"]),
            "auc_ci_low": float(equivalence["confidence_interval"][0]),
            "auc_ci_high": float(equivalence["confidence_interval"][1]),
            "equivalent": equivalence.get("equivalent") is True,
            "status": str(equivalence.get("status") or "missing"),
        })
    values = [record["test_auc"] for record in records]
    all_equivalent = all(record["equivalent"] for record in records)
    return {
        "schema_version": 1,
        "analysis": "preregistered_multi_seed_behavioral_equivalence",
        "expected_seeds": expected_seeds,
        "complete": len(records) == len(expected_seeds),
        "all_seeds_must_pass": True,
        "all_seeds_equivalent": all_equivalent,
        "claim_status": (
            "behavioral_equivalence_demonstrated"
            if all_equivalent
            else "behavioral_equivalence_not_demonstrated"
        ),
        "mean_test_auc": statistics.mean(values),
        "population_sd_test_auc": statistics.pstdev(values),
        "generator_model": reference_model,
        "records": records,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--seeds", default="42,43,44,45,46")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"refusing to overwrite existing summary: {args.output}")
    seeds = [int(value.strip()) for value in args.seeds.split(",") if value.strip()]
    if not seeds or len(seeds) != len(set(seeds)):
        parser.error("seeds must be a non-empty unique list")
    result = summarize(args.root, seeds)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
