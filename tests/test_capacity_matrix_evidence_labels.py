from scripts.run_capacity_matrix import _result_evidence_labels


def test_final_mode_remains_paper_eligible():
    assert _result_evidence_labels(
        {"evidence_stage": "final"},
        allow_development_incomplete=False,
        technical_smoke=False,
    ) == {
        "analysis_type": "prospective_retrained_capacity_sweep",
        "evidence_stage": "final",
        "paper_claim_eligible": True,
    }


def test_development_mode_is_not_paper_eligible():
    assert _result_evidence_labels(
        {"evidence_stage": "development_only"},
        allow_development_incomplete=True,
        technical_smoke=False,
    )["paper_claim_eligible"] is False


def test_technical_smoke_overrides_final_manifest_labels():
    assert _result_evidence_labels(
        {"evidence_stage": "final", "paper_claim_eligible": True},
        allow_development_incomplete=False,
        technical_smoke=True,
    ) == {
        "analysis_type": "technical_all_arm_execution_smoke",
        "evidence_stage": "technical_smoke_spent_partition",
        "paper_claim_eligible": False,
    }
