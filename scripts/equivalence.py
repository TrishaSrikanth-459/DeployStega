"""Preregistered confidence-interval criterion for chance-level ROC AUC."""

from __future__ import annotations

from typing import Any


def auc_equivalence_decision(
    *,
    estimate: float,
    ci_low: float,
    ci_high: float,
    margin: float,
    confidence: float,
    observed_groups: int,
    minimum_groups: int,
) -> dict[str, Any]:
    if not 0.0 < margin < 0.5:
        raise ValueError("equivalence margin must be in (0, 0.5)")
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be in (0, 1)")
    if ci_low > estimate or estimate > ci_high:
        raise ValueError("AUC estimate must lie inside its confidence interval")
    if minimum_groups < 2:
        raise ValueError("minimum_groups must be at least two")
    lower = 0.5 - margin
    upper = 0.5 + margin
    precision_adequate = observed_groups >= minimum_groups
    # Equality at a preregistered boundary is accepted: the entire closed
    # confidence interval is still contained in the closed equivalence region.
    interval_inside = ci_low >= lower and ci_high <= upper
    passed = precision_adequate and interval_inside
    reasons = []
    if not precision_adequate:
        reasons.append("fewer independent test groups than preregistered")
    if not interval_inside:
        reasons.append("confidence interval is not wholly inside the equivalence region")
    return {
        "criterion": "confidence_interval_wholly_inside_preregistered_auc_region",
        "chance_auc": 0.5,
        "margin": margin,
        "equivalence_region": [lower, upper],
        "confidence": confidence,
        "estimate": estimate,
        "confidence_interval": [ci_low, ci_high],
        "observed_independent_groups": observed_groups,
        "minimum_independent_groups": minimum_groups,
        "precision_adequate": precision_adequate,
        "interval_inside_region": interval_inside,
        "equivalent": passed,
        "status": "equivalent" if passed else "not_demonstrated",
        "failure_reasons": reasons,
    }
