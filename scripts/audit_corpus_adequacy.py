#!/usr/bin/env python3
"""Create a fail-closed corpus manifest before any research split is built.

The audit never invents missing records and never weakens separation rules. It
reports whether a corpus is large enough for chronological codebook,
development, and final-evaluation windows after actor, repository, boundary,
and exact/near-text exclusions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

try:
    from scripts.build_research_splits import (
        TextOverlapIndex,
        TraceRecord,
        CONTENT_WRITE_ACTIONS,
        _cross_window_values,
        _initial_window,
        _parse_boundary,
        _text,
        _text_hash,
    )
except ImportError:  # pragma: no cover - direct script execution
    from build_research_splits import (
        TextOverlapIndex,
        TraceRecord,
        CONTENT_WRITE_ACTIONS,
        _cross_window_values,
        _initial_window,
        _parse_boundary,
        _text,
        _text_hash,
    )


def _digest_records(records: list[TraceRecord], root: Path) -> str:
    digest = hashlib.sha256()
    for record in sorted(records, key=lambda item: str(item.path.relative_to(root))):
        digest.update(str(record.path.relative_to(root)).encode("utf-8"))
        digest.update(record.sha256.encode("ascii"))
    return digest.hexdigest()


def audit_corpus(
    *,
    input_dir: Path,
    codebook_end: float,
    development_end: float,
    text_overlap_threshold: float = 0.80,
    text_shingle_size: int = 5,
    minimum_traces_per_split: int = 100,
    minimum_actors_per_split: int = 50,
    minimum_repositories_per_split: int = 50,
) -> dict[str, Any]:
    if codebook_end >= development_end:
        raise ValueError("codebook_end must be earlier than development_end")
    paths = sorted(input_dir.glob("**/*.jsonl"))
    if not paths:
        raise ValueError(f"no JSONL traces found under {input_dir}")
    records = [TraceRecord.load(path) for path in paths]
    initial: dict[str, list[TraceRecord]] = defaultdict(list)
    for record in records:
        initial[_initial_window(record, codebook_end, development_end)].append(record)
    candidates = {
        name: list(initial.get(name, []))
        for name in ("codebook_train", "development", "evaluation")
    }
    cross_actors = _cross_window_values(candidates, "actor_ids")
    cross_repositories = _cross_window_values(candidates, "repository_ids")
    clean: dict[str, list[TraceRecord]] = defaultdict(list)
    identity_excluded = 0
    for name, window in candidates.items():
        for record in window:
            if record.actor_ids & cross_actors or record.repository_ids & cross_repositories:
                identity_excluded += 1
            else:
                clean[name].append(record)

    evaluation = clean["evaluation"]
    evaluation_index = TextOverlapIndex(
        (text for record in evaluation for text in record.semantic_texts),
        shingle_size=text_shingle_size,
    )
    development = []
    near_text_excluded = 0
    for record in clean["development"]:
        if any(
            evaluation_index.overlaps(text, threshold=text_overlap_threshold)
            for text in record.semantic_texts
        ):
            near_text_excluded += 1
        else:
            development.append(record)
    later_index = TextOverlapIndex(
        (text for record in development + evaluation for text in record.semantic_texts),
        shingle_size=text_shingle_size,
    )
    codebook = []
    codebook_near_text_excluded = 0
    for record in clean["codebook_train"]:
        if any(
            later_index.overlaps(text, threshold=text_overlap_threshold)
            for text in record.semantic_texts
        ):
            codebook_near_text_excluded += 1
        else:
            codebook.append(record)
    usable_codebook = {
        (str(row.get("artifact_class") or row.get("artifactClass") or ""), _text_hash(text))
        for record in codebook
        for row in record.rows
        if str(row.get("action_type") or row.get("action") or "").lower() in CONTENT_WRITE_ACTIONS
        and (text := _text(row))
        and not later_index.overlaps(text, threshold=text_overlap_threshold)
    }

    windows = {
        "codebook_train": codebook,
        "development": development,
        "evaluation": evaluation,
    }
    window_summary: dict[str, Any] = {}
    checks: list[dict[str, Any]] = []
    for name, window in windows.items():
        actors = set().union(*(record.actor_ids for record in window)) if window else set()
        repositories = set().union(*(record.repository_ids for record in window)) if window else set()
        explicit_actor_records = sum(record.has_explicit_actor for record in window)
        summary = {
            "traces": len(window),
            "actors": len(actors),
            "repositories": len(repositories),
            "records_with_explicit_actor": explicit_actor_records,
            "records_with_repository": sum(bool(record.repository_ids) for record in window),
            "minimum_timestamp": min((record.minimum_time for record in window), default=None),
            "maximum_timestamp": max((record.maximum_time for record in window), default=None),
        }
        window_summary[name] = summary
        for metric, minimum in (
            ("traces", minimum_traces_per_split),
            ("actors", minimum_actors_per_split),
            ("repositories", minimum_repositories_per_split),
        ):
            checks.append({
                "check": f"{name}.{metric}",
                "observed": summary[metric],
                "required": minimum,
                "passed": summary[metric] >= minimum,
            })
        checks.append({
            "check": f"{name}.explicit_identity_complete",
            "observed": explicit_actor_records == len(window) and summary["records_with_repository"] == len(window),
            "required": True,
            "passed": explicit_actor_records == len(window) and summary["records_with_repository"] == len(window),
        })
    checks.append({
        "check": "codebook_train.usable_unique_content_write_texts",
        "observed": len(usable_codebook),
        "required": 1,
        "passed": bool(usable_codebook),
    })

    return {
        "schema_version": 1,
        "status": "ready" if all(check["passed"] for check in checks) else "blocked",
        "input_dir": str(input_dir.resolve()),
        "corpus_sha256": _digest_records(records, input_dir),
        "boundaries": {"codebook_end": codebook_end, "development_end": development_end},
        "policy": {
            "chronological_windows": True,
            "actor_disjoint": True,
            "repository_disjoint": True,
            "near_text_disjoint": True,
            "text_overlap_jaccard_threshold": text_overlap_threshold,
            "text_shingle_size": text_shingle_size,
            "minimum_traces_per_split": minimum_traces_per_split,
            "minimum_actors_per_split": minimum_actors_per_split,
            "minimum_repositories_per_split": minimum_repositories_per_split,
        },
        "raw_counts": {
            "traces": len(records),
            "boundary_crossing": len(initial.get("boundary_crossing", [])),
            "identity_overlap_excluded": identity_excluded,
            "development_near_text_overlap_excluded": near_text_excluded,
            "codebook_near_text_overlap_excluded": codebook_near_text_excluded,
            "usable_codebook_unique_content_write_texts": len(usable_codebook),
        },
        "windows_after_exclusions": window_summary,
        "checks": checks,
        "records": [
            {
                "path": str(record.path.relative_to(input_dir)),
                "sha256": record.sha256,
                "minimum_timestamp": record.minimum_time,
                "maximum_timestamp": record.maximum_time,
                "events": len(record.rows),
            }
            for record in sorted(records, key=lambda item: str(item.path.relative_to(input_dir)))
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--codebook-end", required=True)
    parser.add_argument("--development-end", required=True)
    parser.add_argument("--text-overlap-threshold", type=float, default=0.80)
    parser.add_argument("--text-shingle-size", type=int, default=5)
    parser.add_argument("--minimum-traces-per-split", type=int, default=100)
    parser.add_argument("--minimum-actors-per-split", type=int, default=50)
    parser.add_argument("--minimum-repositories-per-split", type=int, default=50)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    report = audit_corpus(
        input_dir=args.input_dir,
        codebook_end=_parse_boundary(args.codebook_end),
        development_end=_parse_boundary(args.development_end),
        text_overlap_threshold=args.text_overlap_threshold,
        text_shingle_size=args.text_shingle_size,
        minimum_traces_per_split=args.minimum_traces_per_split,
        minimum_actors_per_split=args.minimum_actors_per_split,
        minimum_repositories_per_split=args.minimum_repositories_per_split,
    )
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    if report["status"] != "ready":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
