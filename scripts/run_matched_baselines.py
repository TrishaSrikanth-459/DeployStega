#!/usr/bin/env python3
"""Run a capacity-, carrier-, schema-, and split-matched baseline matrix.

This is the canonical baseline entry point.  It does not generate baseline
text.  Each encoder implementation must first produce an arm satisfying the
matrix contract, including independent decode results.  The runner refuses a
primary experiment when the historical Huffman-GPT-2 arm, a random-selection
control, DeployStega, and an executable MEC arm are not all present.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

import numpy as np
from sklearn.metrics import auc, roc_curve

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(SCRIPTS_DIR))

from adversarial_evaluation import (  # noqa: E402
    audit_split_boundaries,
    build_file_entries,
    require_immutable_model_revision,
    run_engineered_evaluation,
    split_entries_by_group,
)
from equivalence import auc_equivalence_decision  # noqa: E402
from routing.trace_permutation import (  # noqa: E402
    TracePermutationError,
    assert_trace_permutation_preservation,
)


REQUIRED_PRIMARY_ARMS = {
    "no_payload",
    "random_selection",
    "deploystega",
    "huffman_gpt2",
    "mec",
}
PAYLOAD_ARMS_EXEMPT = {"no_payload"}
TEXT_PRESERVING_ARMS = {"no_payload", "deploystega"}
TEXT_GENERATING_ARMS = {"random_selection", "huffman_gpt2", "mec"}
TEXT_KEYS = {"semantic_text", "text", "body", "message", "content", "title"}
IGNORED_STRUCTURAL_KEYS = {
    "semantic_label",
    "semantic_content_type",
    "semantic_meaning",
    "semantic_ref",
    "experiment_id",
    "payload_chunk_index",
    "payload_bits",
}


class MatchedMatrixError(ValueError):
    pass


def _text_policy_for_arm(arm_name: str) -> Tuple[str, str]:
    """Return the frozen text behavior and recurrence policy for an arm."""
    if arm_name in TEXT_PRESERVING_ARMS:
        return "text_preserving", "fatal"
    if arm_name in TEXT_GENERATING_ARMS:
        return "text_generating", "diagnostic"
    raise MatchedMatrixError(
        f"arm {arm_name!r} has no declared text behavior for split preflight"
    )


def _write_live_checkpoint(
    *,
    output_root: Path,
    runs: Sequence[Mapping[str, Any]],
    expected_run_count: int,
    status: str,
) -> None:
    # Keep incomplete shards metric-blind. Full metrics are written only to
    # matched_baseline_results.json after every preregistered cell completes.
    public_runs = [
        {
            "observer_view": run["observer_view"],
            "seed": run["seed"],
            "arm": run["arm"],
            "status": "completed",
        }
        for run in runs
    ]
    checkpoint = {
        "schema_version": 1,
        "status": status,
        "expected_run_count": expected_run_count,
        "completed_run_count": len(runs),
        "runs": public_runs,
    }
    destination = output_root / "preliminary_results.json"
    temporary = destination.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(checkpoint, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, destination)


def _resolve(base: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (base / path).resolve()


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise MatchedMatrixError(f"invalid JSON in {path}:{line_number}: {exc}") from exc
            if not isinstance(value, dict):
                raise MatchedMatrixError(f"expected object in {path}:{line_number}")
            rows.append(value)
    return rows


def _event_text(event: Mapping[str, Any]) -> str:
    for key in ("semantic_text", "text", "body", "message", "content", "title"):
        value = event.get(key)
        if value is not None and str(value).strip():
            return " ".join(str(value).replace("\x00", "").split())
    return ""


def _structural_view(event: Mapping[str, Any], index: int) -> Dict[str, Any]:
    output = {
        key: value
        for key, value in event.items()
        if key not in TEXT_KEYS
        and key not in IGNORED_STRUCTURAL_KEYS
        and not key.startswith("semantic_")
    }
    output["epoch"] = int(output.get("epoch", index))
    action = str(event.get("action_type") or event.get("action") or "").lower()
    output["action"] = action
    output["action_type"] = action
    # Pair/group labels are required to have the same value within each arm,
    # but their literal values need not be identical across arm directories.
    output.pop("user_key", None)
    output.pop("source_trace_id", None)
    return output


def _validate_arm_structure(
    benign_dir: Path,
    covert_dir: Path,
    arm_name: str,
    *,
    trace_permutation: bool = False,
) -> List[str]:
    benign_files = {path.name: path for path in benign_dir.glob("*.jsonl")}
    covert_files = {path.name: path for path in covert_dir.glob("*.jsonl")}
    if not benign_files or set(benign_files) != set(covert_files):
        raise MatchedMatrixError(
            f"arm {arm_name!r} must have exactly the same JSONL filenames as the benign directory"
        )
    for name in sorted(benign_files):
        benign_rows = _read_jsonl(benign_files[name])
        covert_rows = _read_jsonl(covert_files[name])
        if len(benign_rows) != len(covert_rows):
            raise MatchedMatrixError(f"arm {arm_name!r} changes event count in {name}")
        if trace_permutation:
            try:
                assert_trace_permutation_preservation(benign_rows, covert_rows)
            except TracePermutationError as exc:
                raise MatchedMatrixError(
                    f"arm {arm_name!r} violates v3 preservation in {name}: {exc}"
                ) from exc
            continue
        for index, (benign, covert) in enumerate(zip(benign_rows, covert_rows)):
            if _structural_view(benign, index) != _structural_view(covert, index):
                raise MatchedMatrixError(
                    f"arm {arm_name!r} changes carrier structure in {name} at event {index}"
                )
            if arm_name == "no_payload" and _event_text(benign) != _event_text(covert):
                raise MatchedMatrixError(
                    f"no_payload control changes text in {name} at event {index}"
                )
    return sorted(benign_files)


def _load_payload_manifest(path: Path) -> Dict[str, Tuple[str, int, int]]:
    value = json.loads(path.read_text(encoding="utf-8"))
    records = value.get("records")
    if not isinstance(records, list) or not records:
        raise MatchedMatrixError(f"payload manifest has no records: {path}")
    output: Dict[str, Tuple[str, int, int]] = {}
    for record in records:
        if record.get("decode_success") is not True:
            raise MatchedMatrixError(
                f"payload record {record.get('pair_id')!r} did not decode successfully in {path}"
            )
        pair_id = str(record["pair_id"])
        output[pair_id] = (
            str(record["payload_sha256"]),
            int(record["useful_payload_bits"]),
            int(record["payload_slots"]),
        )
    return output


def _validate_matrix(
    matrix: Mapping[str, Any],
    *,
    manifest_dir: Path,
    allow_incomplete: bool,
) -> Tuple[Path, Dict[str, Dict[str, Any]], Dict[str, Any]]:
    if int(matrix.get("schema_version") or 0) != 1:
        raise MatchedMatrixError("matrix schema_version must be 1")
    benign_dir = _resolve(manifest_dir, str(matrix["benign_dir"]))
    arms = matrix.get("arms")
    if not isinstance(arms, dict) or not arms:
        raise MatchedMatrixError("matrix must define at least one arm")
    missing = REQUIRED_PRIMARY_ARMS - set(arms)
    if missing and not allow_incomplete:
        raise MatchedMatrixError(f"primary matrix is missing required arms: {sorted(missing)}")

    resolved: Dict[str, Dict[str, Any]] = {}
    reference_payload: Dict[str, Tuple[str, int, int]] | None = None
    reference_files: List[str] | None = None
    for arm_name, raw_arm in sorted(arms.items()):
        if not isinstance(raw_arm, dict):
            raise MatchedMatrixError(f"arm {arm_name!r} must be an object")
        covert_dir = _resolve(manifest_dir, str(raw_arm["covert_dir"]))
        version = str(raw_arm.get("version") or "")
        files = _validate_arm_structure(
            benign_dir,
            covert_dir,
            arm_name,
            trace_permutation=(
                arm_name == "deploystega" and version == "trace-permutation-v3"
            ),
        )
        if reference_files is None:
            reference_files = files
        elif files != reference_files:
            raise MatchedMatrixError(f"arm {arm_name!r} does not use the common file set")

        payload_records = None
        payload_manifest = raw_arm.get("payload_manifest")
        if arm_name not in PAYLOAD_ARMS_EXEMPT:
            if not payload_manifest:
                raise MatchedMatrixError(f"arm {arm_name!r} requires a payload_manifest")
            payload_path = _resolve(manifest_dir, str(payload_manifest))
            payload_records = _load_payload_manifest(payload_path)
            expected_pair_ids = {Path(name).stem for name in files}
            if set(payload_records) != expected_pair_ids:
                raise MatchedMatrixError(
                    f"arm {arm_name!r} payload manifest pair IDs do not match carrier filenames"
                )
            if reference_payload is None:
                reference_payload = payload_records
            elif payload_records != reference_payload:
                raise MatchedMatrixError(
                    f"arm {arm_name!r} does not use the same decoded payload bits and slot budget"
                )
        resolved[arm_name] = {
            "covert_dir": covert_dir,
            "payload_records": payload_records,
            "implementation": raw_arm.get("implementation", "unspecified"),
            "version": raw_arm.get("version", "unspecified"),
            "preservation_contract": (
                "exact_event_multiset_and_fixed_schedule"
                if arm_name == "deploystega" and version == "trace-permutation-v3"
                else "rowwise_structural_parity"
            ),
        }

    validation = {
        "required_arms_present": not missing,
        "missing_required_arms": sorted(missing),
        "common_carrier_files": len(reference_files or []),
        "common_payload_records": len(reference_payload or {}),
        "useful_payload_bit_values": sorted(
            {record[1] for record in (reference_payload or {}).values()}
        ),
        "payload_slot_values": sorted(
            {record[2] for record in (reference_payload or {}).values()}
        ),
        "capacity_matched": reference_payload is not None,
        "structure_matched": True,
    }
    return benign_dir, resolved, validation


def _score_map(path: Path) -> Dict[Tuple[str, int], Tuple[str, float]]:
    """Index observations by carrier, while retaining component bootstrap groups."""

    output: Dict[Tuple[str, int], Tuple[str, float]] = {}
    with path.open("r", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            key = (Path(str(row["source_file"])).name, int(row["label"]))
            if key in output:
                raise MatchedMatrixError(f"duplicate score key {key} in {path}")
            output[key] = (str(row["group"]), float(row["score"]))
    return output


def _auc(labels: np.ndarray, scores: np.ndarray) -> float:
    fpr, tpr, _ = roc_curve(labels, scores)
    return float(auc(fpr, tpr))


def _paired_auc_delta(
    reference_scores: Mapping[Tuple[str, int], Tuple[str, float]],
    comparison_scores: Mapping[Tuple[str, int], Tuple[str, float]],
    *,
    seed: int,
    n_boot: int = 2000,
) -> Dict[str, Any]:
    if set(reference_scores) != set(comparison_scores):
        raise MatchedMatrixError("paired AUC comparison has different test observations")
    keys = sorted(reference_scores)
    reference_groups = [reference_scores[key][0] for key in keys]
    comparison_groups = [comparison_scores[key][0] for key in keys]
    if reference_groups != comparison_groups:
        raise MatchedMatrixError("paired AUC comparison has different component groups")
    groups = np.array(reference_groups, dtype=object)
    labels = np.array([key[1] for key in keys], dtype=int)
    reference = np.array([reference_scores[key][1] for key in keys], dtype=float)
    comparison = np.array([comparison_scores[key][1] for key in keys], dtype=float)
    observed = _auc(labels, reference) - _auc(labels, comparison)
    unique_groups = np.unique(groups)
    rng = np.random.default_rng(seed)
    deltas: List[float] = []
    for _ in range(n_boot):
        sampled = rng.choice(unique_groups, size=len(unique_groups), replace=True)
        indices = np.concatenate([np.flatnonzero(groups == group) for group in sampled])
        if len(np.unique(labels[indices])) < 2:
            continue
        deltas.append(_auc(labels[indices], reference[indices]) - _auc(labels[indices], comparison[indices]))
    if not deltas:
        raise MatchedMatrixError("no valid paired bootstrap samples")
    return {
        "reference_minus_comparison_auc": observed,
        "ci_low": float(np.percentile(deltas, 2.5)),
        "ci_high": float(np.percentile(deltas, 97.5)),
        "n_boot_valid": len(deltas),
    }


def _preflight_split_audits(
    *,
    benign_dir: Path,
    arms: Mapping[str, Mapping[str, Any]],
    seeds: Sequence[int],
    test_size: float,
    validation_size: float,
    minimum_test_groups: int,
) -> List[Dict[str, Any]]:
    """Validate every arm/seed split before the first detector outcome."""
    reports: List[Dict[str, Any]] = []
    for arm_name, arm in sorted(arms.items()):
        text_behavior, recurrent_text_policy = _text_policy_for_arm(arm_name)
        entries = build_file_entries(
            str(benign_dir),
            str(arm["covert_dir"]),
            "user_key",
            connect_repositories=True,
        )
        for seed in seeds:
            trainval_entries, test_entries = split_entries_by_group(
                entries,
                test_size,
                seed,
                f"preflight train/test arm={arm_name} seed={seed}",
            )
            fit_entries, validation_entries = split_entries_by_group(
                trainval_entries,
                validation_size,
                seed + 17,
                f"preflight fit/validation arm={arm_name} seed={seed}",
            )
            audit = audit_split_boundaries(
                fit_entries,
                validation_entries,
                test_entries,
                enforce=True,
                recurrent_text_policy=recurrent_text_policy,
            )
            observed_test_groups = len({entry.group for entry in test_entries})
            if observed_test_groups < minimum_test_groups:
                raise MatchedMatrixError(
                    f"arm {arm_name!r}, seed={seed} has {observed_test_groups} test groups; "
                    f"minimum is {minimum_test_groups}"
                )
            reports.append(
                {
                    "arm": arm_name,
                    "seed": seed,
                    "status": audit["status"],
                    "text_behavior": text_behavior,
                    "recurrent_text_policy": recurrent_text_policy,
                    "test_groups": observed_test_groups,
                    "split_leakage_audit": audit,
                }
            )
    return reports


def run_matrix(
    *,
    matrix_path: Path,
    output_root: Path,
    observer_views: Sequence[str],
    seeds: Sequence[int],
    features: str,
    classifier: str,
    target_fpr: float,
    test_size: float,
    validation_size: float,
    workers: int,
    manifest_path: str,
    allow_incomplete: bool,
    semantic_lm_revision: str,
    semantic_embedding_revision: str,
    semantic_cache_path: str,
    equivalence_margin: float,
    minimum_test_groups: int,
) -> Dict[str, Any]:
    if features in {"semantic", "cross"}:
        if "raw" in observer_views:
            require_immutable_model_revision(
                semantic_lm_revision,
                "semantic LM revision",
            )
        if set(observer_views) & {"raw", "drop_lm"}:
            require_immutable_model_revision(
                semantic_embedding_revision,
                "semantic embedding revision",
            )
    if output_root.exists() and any(output_root.iterdir()):
        raise MatchedMatrixError(
            f"output root is not empty: {output_root}; use a new versioned run directory"
        )
    matrix = json.loads(matrix_path.read_text(encoding="utf-8"))
    benign_dir, arms, validation = _validate_matrix(
        matrix,
        manifest_dir=matrix_path.parent.resolve(),
        allow_incomplete=allow_incomplete,
    )
    split_preflight = _preflight_split_audits(
        benign_dir=benign_dir,
        arms=arms,
        seeds=seeds,
        test_size=test_size,
        validation_size=validation_size,
        minimum_test_groups=minimum_test_groups,
    )
    output_root.mkdir(parents=True, exist_ok=True)
    runs: List[Dict[str, Any]] = []
    expected_run_count = len(observer_views) * len(seeds) * len(arms)
    _write_live_checkpoint(
        output_root=output_root,
        runs=runs,
        expected_run_count=expected_run_count,
        status="in_progress",
    )
    feature_names_by_view_seed: Dict[Tuple[str, int], List[str]] = {}
    test_scores: Dict[
        Tuple[str, int, str],
        Dict[Tuple[str, int], Tuple[str, float]],
    ] = {}

    for view in observer_views:
        for seed in seeds:
            for arm_name, arm in sorted(arms.items()):
                _, recurrent_text_policy = _text_policy_for_arm(arm_name)
                output_dir = output_root / view / f"seed_{seed}" / arm_name
                print(
                    "LIVE_RESULT "
                    + json.dumps(
                        {
                            "schema_version": 1,
                            "status": "started",
                            "observer_view": view,
                            "seed": seed,
                            "arm": arm_name,
                            "completed_run_count": len(runs),
                            "expected_run_count": expected_run_count,
                        },
                        sort_keys=True,
                    ),
                    flush=True,
                )
                arguments = argparse.Namespace(
                    features=features,
                    classifier=classifier,
                    bert_context=False,
                    benign_dir=str(benign_dir),
                    covert_dir=str(arm["covert_dir"]),
                    target_fpr=target_fpr,
                    test_size=test_size,
                    validation_size=validation_size,
                    seed=seed,
                    output_dir=str(output_dir),
                    manifest_path=manifest_path,
                    workers=workers,
                    no_progress=False,
                    max_samples=10000,
                    bert_epochs=3,
                    bert_batch_size=16,
                    bert_max_length=128,
                    user_key="role",
                    group_key="user_key",
                    strict_split_audit=True,
                    recurrent_text_policy=recurrent_text_policy,
                    epsilon_smoothing=1e-6,
                    preclassifier_normalization=view,
                    allow_schema_mismatch=False,
                    semantic_lm_revision=semantic_lm_revision,
                    semantic_embedding_revision=semantic_embedding_revision,
                    semantic_cache_path=semantic_cache_path,
                )
                result = run_engineered_evaluation(arguments)
                names = json.loads((output_dir / "feature_names.json").read_text(encoding="utf-8"))
                schema_key = (view, seed)
                if schema_key not in feature_names_by_view_seed:
                    feature_names_by_view_seed[schema_key] = names
                elif names != feature_names_by_view_seed[schema_key]:
                    raise MatchedMatrixError(
                        f"feature schema differs for arm {arm_name!r}, view={view}, seed={seed}"
                    )
                score_map = _score_map(output_dir / "test_scores.csv")
                test_scores[(view, seed, arm_name)] = score_map
                observed_groups = len({group for group, _score in score_map.values()})
                run_record = {
                    "observer_view": view,
                    "seed": seed,
                    "arm": arm_name,
                    "implementation": arm["implementation"],
                    "version": arm["version"],
                    "roc_auc": result["roc_auc"],
                    "auc_ci_low": result["auc_ci_low"],
                    "auc_ci_high": result["auc_ci_high"],
                    "pr_auc": result["pr_auc"],
                    "tpr": result["tpr"],
                    "actual_fpr": result["actual_fpr"],
                    "feature_dim": result["feature_dim"],
                    "feature_schema_fit_scope": result["feature_schema_fit_scope"],
                    "split_leakage_audit": result["split_leakage_audit"],
                    "preregistered_equivalence": auc_equivalence_decision(
                        estimate=float(result["roc_auc"]),
                        ci_low=float(result["auc_ci_low"]),
                        ci_high=float(result["auc_ci_high"]),
                        margin=equivalence_margin,
                        confidence=0.95,
                        observed_groups=observed_groups,
                        minimum_groups=minimum_test_groups,
                    ),
                    "output_dir": str(output_dir),
                }
                runs.append(run_record)
                _write_live_checkpoint(
                    output_root=output_root,
                    runs=runs,
                    expected_run_count=expected_run_count,
                    status="in_progress",
                )
                print(
                    "LIVE_RESULT "
                    + json.dumps(
                        {
                            "schema_version": 1,
                            "status": "completed",
                            "observer_view": view,
                            "seed": seed,
                            "arm": arm_name,
                            "completed_run_count": len(runs),
                            "expected_run_count": expected_run_count,
                        },
                        sort_keys=True,
                    ),
                    flush=True,
                )

    paired_differences: List[Dict[str, Any]] = []
    if "deploystega" in arms:
        for view in observer_views:
            for seed in seeds:
                reference = test_scores[(view, seed, "deploystega")]
                for arm_name in sorted(arms):
                    if arm_name == "deploystega":
                        continue
                    difference = _paired_auc_delta(
                        reference,
                        test_scores[(view, seed, arm_name)],
                        seed=seed,
                    )
                    paired_differences.append(
                        {
                            "observer_view": view,
                            "seed": seed,
                            "reference": "deploystega",
                            "comparison": arm_name,
                            **difference,
                        }
                    )

    result = {
        "schema_version": 1,
        "matrix": str(matrix_path.resolve()),
        "validation": validation,
        "split_preflight": split_preflight,
        "observer_views": list(observer_views),
        "seeds": list(seeds),
        "features": features,
        "classifier": classifier,
        "equivalence_policy": {
            "confidence": 0.95,
            "auc_margin_around_chance": equivalence_margin,
            "minimum_test_groups": minimum_test_groups,
            "criterion": "95% group-bootstrap AUC CI wholly inside the closed equivalence region",
        },
        "semantic_model_revisions": {
            "lm": semantic_lm_revision or None,
            "embedding": semantic_embedding_revision or None,
        },
        "semantic_cache_path": semantic_cache_path or None,
        "runs": runs,
        "paired_auc_differences": paired_differences,
    }
    (output_root / "matched_baseline_results.json").write_text(
        json.dumps(result, indent=2) + "\n",
        encoding="utf-8",
    )
    _write_live_checkpoint(
        output_root=output_root,
        runs=runs,
        expected_run_count=expected_run_count,
        status="complete",
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument(
        "--observer-views",
        default="raw,drop_lm_length",
        help="comma-separated explicit normalization views",
    )
    parser.add_argument("--seeds", default="42,43,44,45,46")
    parser.add_argument("--features", choices=["behavioral", "semantic", "cross"], default="cross")
    parser.add_argument("--classifier", choices=["logistic", "rf", "svm"], default="rf")
    parser.add_argument("--target-fpr", type=float, default=0.05)
    parser.add_argument("--test-size", type=float, default=0.3)
    parser.add_argument("--validation-size", type=float, default=0.2)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--manifest-path", default="experiments/experiment_manifest.json")
    parser.add_argument("--semantic-lm-revision", default="")
    parser.add_argument("--semantic-embedding-revision", default="")
    parser.add_argument("--semantic-cache-path", default="")
    parser.add_argument("--equivalence-margin", type=float, default=0.05)
    parser.add_argument("--minimum-test-groups", type=int, default=100)
    parser.add_argument("--allow-incomplete-matrix", action="store_true")
    args = parser.parse_args()

    views = [value.strip() for value in args.observer_views.split(",") if value.strip()]
    invalid_views = set(views) - {"raw", "drop_lm", "drop_lm_length"}
    if invalid_views:
        parser.error(f"invalid observer views: {sorted(invalid_views)}")
    seeds = [int(value.strip()) for value in args.seeds.split(",") if value.strip()]
    result = run_matrix(
        matrix_path=args.matrix,
        output_root=args.output_root,
        observer_views=views,
        seeds=seeds,
        features=args.features,
        classifier=args.classifier,
        target_fpr=args.target_fpr,
        test_size=args.test_size,
        validation_size=args.validation_size,
        workers=args.workers,
        manifest_path=args.manifest_path,
        allow_incomplete=args.allow_incomplete_matrix,
        semantic_lm_revision=args.semantic_lm_revision,
        semantic_embedding_revision=args.semantic_embedding_revision,
        semantic_cache_path=args.semantic_cache_path,
        equivalence_margin=args.equivalence_margin,
        minimum_test_groups=args.minimum_test_groups,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
