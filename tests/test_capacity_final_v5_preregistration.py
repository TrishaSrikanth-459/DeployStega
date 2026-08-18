import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PREREG = ROOT / "docs" / "preregistration_capacity_final_v5_20260818.json"


def _load() -> dict:
    return json.loads(PREREG.read_text(encoding="utf-8"))


def test_final_v5_uses_a_fresh_locked_window() -> None:
    value = _load()
    assert value["status"] == (
        "locked_before_any_2025_10_03_archive_download_or_v5_final_detector_outcome"
    )
    assert value["source"]["windows"]["evaluation"]["date"] == "2025-10-03"
    assert value["source"]["windows"]["evaluation"]["selected_before_download"] is True
    assert value["source"]["windows"]["evaluation"]["previously_acquired_or_inspected_for_deploystega"] is False
    assert "2025-10-04" in value["source"]["forbidden_final_dates"]
    assert value["v4_disposition"]["status"] == "spent_and_not_reused_for_paper_claims"
    assert value["v4_disposition"]["detector_cells_written"] == 4
    assert value["v4_disposition"]["detector_cells_inspected"] == 0


def test_final_v5_records_successful_nonpaper_all_arm_smoke() -> None:
    value = _load()
    smoke = value["technical_validation"]
    assert smoke["status"] == "success"
    assert smoke["version"] == 8
    assert smoke["result_cells"] == 5
    assert smoke["preflight_cells"] == 5
    assert smoke["arms"] == [
        "no_payload",
        "random_selection",
        "deploystega",
        "huffman_gpt2",
        "mec",
    ]
    assert smoke["runner_commit"] == "5c78286ba8adfb50536c33ab5d60f817753857ac"
    assert smoke["paper_claim_eligible"] is False
    assert smoke["detector_metrics_inspected"] is False


def test_final_v5_locks_preflight_runtime_and_arm_specific_recurrence() -> None:
    value = _load()
    leakage = value["leakage_controls"]
    assert "prepare_engineered_evaluation_split" in leakage["preflight_runtime_identity"]
    recurrence = leakage["normalized_text_recurrence"]
    assert recurrence["text_preserving_arms"] == ["no_payload", "deploystega"]
    assert recurrence["text_generating_arms"] == [
        "random_selection",
        "huffman_gpt2",
        "mec",
    ]
    assert "fatal" in recurrence["text_preserving_policy"]
    assert "fully reported" in recurrence["text_generating_policy"]
    correction = leakage["implementation_correction"]
    assert correction["runner_commit"] == "5c78286ba8adfb50536c33ab5d60f817753857ac"
    assert correction["detector_features_changed"] is False
    assert correction["payload_protocols_changed"] is False


def test_final_v5_locks_complete_matrix_and_blinding() -> None:
    value = _load()
    assert value["matched_matrix"]["required_arms"] == [
        "no_payload",
        "random_selection",
        "deploystega",
        "huffman_gpt2",
        "mec",
    ]
    assert value["detector"]["expected_result_cells"] == 200
    assert value["detector"]["seeds"] == [42, 43, 44, 45, 46]
    assert value["detector"]["observer_views"] == ["raw", "drop_lm_length"]
    assert "until all four capacity shards" in value["detector"]["metric_blinding"]
    assert value["one_shot_policy"]["next_v5_detector_outputs_are_final"] is True
    assert value["one_shot_policy"]["rerun_after_any_v5_metric_inspection"] is False
