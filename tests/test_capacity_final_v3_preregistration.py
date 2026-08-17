import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PREREG = ROOT / "docs" / "preregistration_capacity_final_v3_20260817.json"


def test_final_v3_uses_a_fresh_locked_window() -> None:
    value = json.loads(PREREG.read_text(encoding="utf-8"))
    assert value["status"] == (
        "locked_before_any_2025_10_05_archive_download_or_v3_final_detector_outcome"
    )
    assert value["source"]["windows"]["evaluation"]["date"] == "2025-10-05"
    assert value["source"]["windows"]["evaluation"]["selected_before_download"] is True
    assert "2025-10-06" in value["source"]["forbidden_final_dates"]
    assert value["v2_disposition"]["status"] == "spent_and_not_reused"


def test_final_v3_locks_corrected_audit_and_preflight() -> None:
    value = json.loads(PREREG.read_text(encoding="utf-8"))
    assert "recurs across two or more detector partitions" in value["leakage_controls"][
        "paired_text_rule"
    ]
    assert value["leakage_controls"]["implementation_correction"]["detector_changed"] is False
    assert value["detector"]["expected_result_cells"] == 200
    assert value["detector"]["seeds"] == [42, 43, 44, 45, 46]
    assert value["one_shot_policy"]["next_v3_detector_outputs_are_final"] is True
