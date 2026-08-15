#!/usr/bin/env python3
"""Combine independently scheduled capacity results without changing analyses."""

from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
from pathlib import Path
from typing import Any


class CapacityCombineError(ValueError):
    pass


def _relative_output_dir(value: str, *, capacity_directory: str) -> Path:
    parts = Path(value).parts
    try:
        index = parts.index(capacity_directory)
    except ValueError as exc:
        raise CapacityCombineError(
            f"run output path does not contain {capacity_directory}: {value}"
        ) from exc
    return Path(*parts[index:])


def combine(
    *,
    parts_root: Path,
    output_root: Path,
    expected_capacities: set[int],
) -> dict[str, Any]:
    if output_root.exists() and any(output_root.iterdir()):
        raise CapacityCombineError(f"output root is not empty: {output_root}")
    summaries = sorted(parts_root.rglob("capacity_results.json"))
    if not summaries:
        raise CapacityCombineError("no capacity_results.json parts found")

    settings_by_capacity: dict[int, dict[str, Any]] = {}
    for summary_path in summaries:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        if (
            int(summary.get("schema_version") or 0) != 1
            or summary.get("analysis_type") != "prospective_retrained_capacity_sweep"
            or summary.get("post_hoc_score_filtering") is not False
            or summary.get("evidence_stage") != "development_only"
            or summary.get("paper_claim_eligible") is not False
        ):
            raise CapacityCombineError(f"invalid development result part: {summary_path}")
        part_settings = summary.get("settings")
        if not isinstance(part_settings, list) or len(part_settings) != 1:
            raise CapacityCombineError(
                f"each scheduled result part must contain one capacity: {summary_path}"
            )
        setting = copy.deepcopy(part_settings[0])
        capacity = int(setting["useful_payload_bits"])
        if capacity in settings_by_capacity:
            raise CapacityCombineError(f"duplicate capacity result: {capacity}")

        directory_name = f"capacity_{capacity:06d}_bits"
        source_directory = summary_path.parent / directory_name
        if not source_directory.is_dir():
            raise CapacityCombineError(
                f"capacity result directory is missing: {source_directory}"
            )
        destination_directory = output_root / directory_name
        destination_directory.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source_directory, destination_directory)

        setting["output"] = directory_name
        runs = setting.get("runs")
        if not isinstance(runs, list) or not runs:
            raise CapacityCombineError(f"capacity {capacity} contains no completed runs")
        seen_run_keys: set[tuple[str, int, str]] = set()
        for run in runs:
            run_key = (
                str(run["observer_view"]),
                int(run["seed"]),
                str(run["arm"]),
            )
            if run_key in seen_run_keys:
                raise CapacityCombineError(
                    f"capacity {capacity} contains duplicate run {run_key}"
                )
            seen_run_keys.add(run_key)
            relative = _relative_output_dir(
                str(run.get("output_dir") or ""),
                capacity_directory=directory_name,
            )
            if not (output_root / relative).is_dir():
                raise CapacityCombineError(
                    f"copied run output directory is missing: {relative}"
                )
            run["output_dir"] = str(relative)
        settings_by_capacity[capacity] = setting

    observed = set(settings_by_capacity)
    if observed != expected_capacities:
        raise CapacityCombineError(
            f"capacity parts are {sorted(observed)}, expected {sorted(expected_capacities)}"
        )
    combined = {
        "schema_version": 1,
        "analysis_type": "prospective_retrained_capacity_sweep",
        "post_hoc_score_filtering": False,
        "scheduling": "independent_capacity_jobs_combined_without_score_filtering",
        "evidence_stage": "development_only",
        "paper_claim_eligible": False,
        "settings": [settings_by_capacity[value] for value in sorted(settings_by_capacity)],
    }
    destination = output_root / "capacity_results.json"
    temporary = destination.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(combined, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, destination)
    return combined


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parts-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--expected-capacities", default="32,64,128,256")
    args = parser.parse_args()
    expected = {
        int(value.strip())
        for value in args.expected_capacities.split(",")
        if value.strip()
    }
    result = combine(
        parts_root=args.parts_root.resolve(),
        output_root=args.output_root.resolve(),
        expected_capacities=expected,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
