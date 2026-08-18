import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PREREG = ROOT / "docs" / "preregistration_capacity_final_v4_20260817.json"


def test_final_v4_uses_a_fresh_locked_window() -> None:
    value = json.loads(PREREG.read_text(encoding="utf-8"))
    assert value["status"] == (
        "locked_before_any_2025_10_04_archive_download_or_v4_final_detector_outcome"
    )
    assert value["source"]["windows"]["evaluation"]["date"] == "2025-10-04"
    assert value["source"]["windows"]["evaluation"]["selected_before_download"] is True
    assert "2025-10-05" in value["source"]["forbidden_final_dates"]
    assert value["v3_disposition"]["status"] == "spent_and_not_reused"
    assert value["v3_disposition"]["detector_outcomes_produced"] is False


def test_final_v4_locks_arm_specific_recurrence_policy() -> None:
    value = json.loads(PREREG.read_text(encoding="utf-8"))
    recurrence = value["leakage_controls"]["normalized_text_recurrence"]
    assert recurrence["text_preserving_arms"] == ["no_payload", "deploystega"]
    assert recurrence["text_generating_arms"] == [
        "random_selection",
        "huffman_gpt2",
        "mec",
    ]
    assert "fatal" in recurrence["text_preserving_policy"]
    assert "fully reported" in recurrence["text_generating_policy"]
    correction = value["leakage_controls"]["implementation_correction"]
    assert correction["commit"] == "7909d3c1ff2e3fe4b8afaffd669003131d12ab30"
    assert correction["detector_features_changed"] is False
    assert correction["payload_protocols_changed"] is False
    assert value["detector"]["expected_result_cells"] == 200
    assert value["detector"]["seeds"] == [42, 43, 44, 45, 46]
    assert value["one_shot_policy"]["next_v4_detector_outputs_are_final"] is True
