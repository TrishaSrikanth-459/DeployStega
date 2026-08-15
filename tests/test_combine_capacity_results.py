from __future__ import annotations

import json
from pathlib import Path

from scripts.combine_capacity_results import combine


def _write_part(root: Path, capacity: int) -> None:
    part = root / f"part-{capacity}"
    run_directory = (
        part
        / f"capacity_{capacity:06d}_bits"
        / "raw"
        / "seed_42"
        / "deploystega"
    )
    run_directory.mkdir(parents=True)
    (run_directory / "feature_names.json").write_text("[]\n", encoding="utf-8")
    summary = {
        "schema_version": 1,
        "analysis_type": "prospective_retrained_capacity_sweep",
        "post_hoc_score_filtering": False,
        "evidence_stage": "development_only",
        "paper_claim_eligible": False,
        "settings": [
            {
                "useful_payload_bits": capacity,
                "matrix": f"matrix-{capacity}.json",
                "output": str(part / f"capacity_{capacity:06d}_bits"),
                "runs": [
                    {
                        "observer_view": "raw",
                        "seed": 42,
                        "arm": "deploystega",
                        "output_dir": str(run_directory),
                    }
                ],
                "paired_auc_differences": [],
            }
        ],
    }
    (part / "capacity_results.json").write_text(
        json.dumps(summary) + "\n", encoding="utf-8"
    )


def test_combine_capacity_results_copies_outputs_and_rewrites_paths(
    tmp_path: Path,
) -> None:
    parts = tmp_path / "parts"
    _write_part(parts, 64)
    _write_part(parts, 32)

    output = tmp_path / "combined"
    result = combine(
        parts_root=parts,
        output_root=output,
        expected_capacities={32, 64},
    )

    assert [setting["useful_payload_bits"] for setting in result["settings"]] == [32, 64]
    for setting in result["settings"]:
        capacity = setting["useful_payload_bits"]
        relative = Path(setting["runs"][0]["output_dir"])
        assert not relative.is_absolute()
        assert relative.parts[0] == f"capacity_{capacity:06d}_bits"
        assert (output / relative / "feature_names.json").is_file()
    assert json.loads((output / "capacity_results.json").read_text()) == result
