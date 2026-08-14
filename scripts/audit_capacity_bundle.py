#!/usr/bin/env python3
"""Audit a newly prepared capacity bundle before durable publication."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

try:
    from scripts.audit_remote_research_inputs import audit_capacity
    from scripts.run_matched_baselines import _validate_matrix
except ImportError:  # pragma: no cover - direct script execution
    from audit_remote_research_inputs import audit_capacity
    from run_matched_baselines import _validate_matrix


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capacity-manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--development-v3", action="store_true")
    args = parser.parse_args()
    report = audit_capacity(
        args.capacity_manifest.resolve(),
        development_v3=args.development_v3,
    )
    value = json.loads(args.capacity_manifest.read_text(encoding="utf-8"))
    contract_reports = []
    for setting in value["settings"]:
        matrix_path = (args.capacity_manifest.parent / setting["matrix"]).resolve()
        _benign, _arms, validation = _validate_matrix(
            json.loads(matrix_path.read_text(encoding="utf-8")),
            manifest_dir=matrix_path.parent,
            allow_incomplete=args.development_v3,
        )
        contract_reports.append(
            {
                "useful_payload_bits": int(setting["useful_payload_bits"]),
                "matrix": str(matrix_path),
                "validation": validation,
            }
        )
    report["full_contract_validation"] = contract_reports
    report["status"] = "pass"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
