import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PREREG = ROOT / "docs" / "preregistration_capacity_final_v2_20260816.json"


def test_final_v2_is_locked_before_untouched_window_and_outcomes() -> None:
    value = json.loads(PREREG.read_text(encoding="utf-8"))
    assert value["status"] == (
        "locked_before_any_2025_10_06_archive_download_or_final_detector_outcome"
    )
    assert value["source"]["windows"]["evaluation"]["date"] == "2025-10-06"
    assert value["source"]["windows"]["evaluation"]["selected_before_download"] is True
    assert value["one_shot_policy"]["next_detector_outputs_are_final"] is True
    assert value["one_shot_policy"]["development_detector_rerun_before_final"] is False


def test_final_v2_locks_complete_leakage_safe_five_arm_matrix() -> None:
    value = json.loads(PREREG.read_text(encoding="utf-8"))
    assert value["final_carrier_selection"]["target_carriers"] == 334
    assert value["final_carrier_selection"]["exact_trace_permutation_preflight"][
        "minimum_stratified_rank_bits"
    ] == 328
    assert value["matched_matrix"]["capacities_useful_bits"] == [32, 64, 128, 256]
    assert set(value["matched_matrix"]["required_arms"]) == {
        "no_payload",
        "random_selection",
        "deploystega",
        "huffman_gpt2",
        "mec",
    }
    assert value["detector"]["observer_views"] == ["raw", "drop_lm_length"]
    assert value["detector"]["seeds"] == [42, 43, 44, 45, 46]
    assert value["detector"]["expected_result_cells"] == 200
    assert value["leakage_controls"]["feature_schema_fit_scope"] == "fit_only"
    assert value["leakage_controls"]["detector_split_group"].startswith(
        "actor_repository_connected_components"
    )
    assert value["equivalence"]["equivalence_region"] == [0.45, 0.55]
