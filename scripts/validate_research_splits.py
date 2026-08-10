#!/usr/bin/env python3
"""Validate split hashes and leakage constraints before any experiment runs."""

from __future__ import annotations

import argparse
import hashlib
import json
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Set

try:
    from scripts.build_research_splits import TextOverlapIndex
except ImportError:  # pragma: no cover - direct script execution
    from build_research_splits import TextOverlapIndex


TEXT_KEYS = ("semantic_text", "text", "body", "message", "content", "title")


class SplitValidationError(ValueError):
    pass


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _normalise_text(value: str) -> str:
    return " ".join(value.replace("\x00", "").split())


def _text_hashes(paths: Iterable[Path]) -> Set[str]:
    hashes: Set[str] = set()
    for path in paths:
        with path.open("r", encoding="utf-8", errors="strict") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise SplitValidationError(f"invalid JSON in {path}:{line_number}: {exc}") from exc
                for key in TEXT_KEYS:
                    value = event.get(key)
                    if value is not None and str(value).strip():
                        canonical = unicodedata.normalize(
                            "NFKC", _normalise_text(str(value))
                        ).casefold()
                        hashes.add(hashlib.sha256(canonical.encode("utf-8")).hexdigest())
                        break
    return hashes


def _texts(paths: Iterable[Path]) -> list[str]:
    values: list[str] = []
    for path in paths:
        with path.open("r", encoding="utf-8", errors="strict") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise SplitValidationError(f"invalid JSON in {path}:{line_number}: {exc}") from exc
                for key in TEXT_KEYS:
                    value = event.get(key)
                    if value is not None and str(value).strip():
                        values.append(str(value))
                        break
    return values


def _manifest_values(records: Iterable[Mapping[str, Any]], key: str) -> Set[str]:
    return {value for record in records for value in record.get(key, [])}


def validate_split_root(
    split_root: Path,
    *,
    require_source_provenance: bool = False,
) -> Dict[str, Any]:
    manifest_path = split_root / "split_manifest.json"
    if not manifest_path.exists():
        raise SplitValidationError(f"missing split manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    schema_version = int(manifest.get("schema_version") or 0)
    if schema_version not in {1, 2}:
        raise SplitValidationError("split manifest schema_version must be 1 or 2")

    codebook_source_records = manifest.get("codebook_sources", [])
    codebook_carrier_records = manifest.get("codebook_carriers", [])
    development_records = manifest.get("development", [])
    evaluation_records = manifest.get("evaluation", [])
    if not codebook_source_records:
        raise SplitValidationError("manifest contains no codebook source provenance")

    source_records_rehashed = 0
    for record in codebook_source_records:
        source_path = Path(str(record.get("source_path") or ""))
        if not source_path.is_absolute() or not source_path.exists():
            if require_source_provenance:
                raise SplitValidationError(f"codebook source is missing: {source_path}")
            continue
        actual = _file_hash(source_path)
        if actual != record["sha256"]:
            raise SplitValidationError(
                f"codebook source hash mismatch for {source_path}: {actual} != {record['sha256']}"
            )
        source_records_rehashed += 1

    carrier_splits = [
        ("development", development_records),
        ("evaluation", evaluation_records),
    ]
    if schema_version >= 2:
        if not codebook_carrier_records:
            raise SplitValidationError("schema 2 manifest contains no codebook carriers")
        carrier_splits.insert(0, ("codebook_train", codebook_carrier_records))
    for split_name, records in carrier_splits:
        directory = split_root / split_name / "carriers"
        expected_names = {str(record["output"]) for record in records}
        actual_names = {path.name for path in directory.glob("*.jsonl")}
        if actual_names != expected_names:
            raise SplitValidationError(
                f"{split_name} carrier files differ from the manifest: "
                f"missing={sorted(expected_names - actual_names)}, "
                f"extra={sorted(actual_names - expected_names)}"
            )
        for record in records:
            path = directory / record["output"]
            if not path.exists():
                raise SplitValidationError(f"manifest file is missing: {path}")
            actual = _file_hash(path)
            if actual != record["sha256"]:
                raise SplitValidationError(f"hash mismatch for {path}: {actual} != {record['sha256']}")

    codebook_actors = _manifest_values(codebook_source_records, "actor_hashes")
    development_actors = _manifest_values(development_records, "actor_hashes")
    evaluation_actors = _manifest_values(evaluation_records, "actor_hashes")
    codebook_repositories = _manifest_values(codebook_source_records, "repository_hashes")
    development_repositories = _manifest_values(development_records, "repository_hashes")
    evaluation_repositories = _manifest_values(evaluation_records, "repository_hashes")
    for left_name, left, right_name, right in (
        ("codebook", codebook_actors, "development", development_actors),
        ("codebook", codebook_actors, "evaluation", evaluation_actors),
        ("development", development_actors, "evaluation", evaluation_actors),
    ):
        if left & right:
            raise SplitValidationError(f"actor identities overlap {left_name} and {right_name}")
    for left_name, left, right_name, right in (
        ("codebook", codebook_repositories, "development", development_repositories),
        ("codebook", codebook_repositories, "evaluation", evaluation_repositories),
        ("development", development_repositories, "evaluation", evaluation_repositories),
    ):
        if left & right:
            raise SplitValidationError(
                f"repository identities overlap {left_name} and {right_name}"
            )

    codebook_carrier_paths = sorted((split_root / "codebook_train" / "carriers").glob("*.jsonl"))
    development_paths = sorted((split_root / "development" / "carriers").glob("*.jsonl"))
    evaluation_paths = sorted((split_root / "evaluation" / "carriers").glob("*.jsonl"))
    if schema_version >= 2 and not codebook_carrier_paths:
        raise SplitValidationError("schema 2 codebook partition contains no carrier traces")
    if not development_paths or not evaluation_paths:
        raise SplitValidationError("all three split directories must contain JSONL data")
    codebook_pool = manifest.get("codebook_pool") or {}
    expected_codebook_path = split_root / str(codebook_pool.get("path") or "")
    actual_codebook_jsonl = sorted((split_root / "codebook_train").glob("*.jsonl"))
    if actual_codebook_jsonl != [expected_codebook_path]:
        raise SplitValidationError(
            "codebook directory must contain exactly the manifested codebook pool"
        )
    actual_pool_hash = _file_hash(expected_codebook_path)
    if actual_pool_hash != codebook_pool.get("sha256"):
        raise SplitValidationError("codebook pool hash does not match the split manifest")
    actual_pool_rows = sum(
        1
        for line in expected_codebook_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
    if actual_pool_rows != int(codebook_pool.get("rows") or -1):
        raise SplitValidationError("codebook pool row count does not match the split manifest")
    codebook_partition_paths = codebook_carrier_paths or [expected_codebook_path]
    codebook_texts = _text_hashes(codebook_partition_paths)
    development_texts = _text_hashes(development_paths)
    evaluation_texts = _text_hashes(evaluation_paths)
    if codebook_texts & development_texts:
        raise SplitValidationError("codebook text overlaps development carriers")
    if codebook_texts & evaluation_texts:
        raise SplitValidationError("codebook text overlaps evaluation carriers")
    if development_texts & evaluation_texts:
        raise SplitValidationError("development text overlaps evaluation carriers")
    rules = manifest.get("rules") or {}
    if schema_version >= 2:
        threshold = float(rules.get("text_overlap_jaccard_threshold") or 0.0)
        shingle_size = int(rules.get("text_shingle_size") or 0)
        if not 0.0 < threshold <= 1.0 or shingle_size < 1:
            raise SplitValidationError("manifest has invalid near-duplicate text policy")
        development_values = _texts(development_paths)
        evaluation_values = _texts(evaluation_paths)
        evaluation_index = TextOverlapIndex(evaluation_values, shingle_size=shingle_size)
        if any(evaluation_index.overlaps(text, threshold=threshold) for text in development_values):
            raise SplitValidationError("development text is near-duplicate of evaluation text")
        later_index = TextOverlapIndex(
            development_values + evaluation_values,
            shingle_size=shingle_size,
        )
        if any(
            later_index.overlaps(text, threshold=threshold)
            for text in _texts(codebook_partition_paths)
        ):
            raise SplitValidationError("codebook text is near-duplicate of later carrier text")

        counts = manifest.get("counts") or {}
        for prefix in ("codebook", "development", "evaluation"):
            trace_key = "codebook_source_traces" if prefix == "codebook" else f"{prefix}_traces"
            if int(counts.get(trace_key) or 0) < int(rules.get("minimum_traces_per_split") or 1):
                raise SplitValidationError(f"{prefix} trace count is below the preregistered minimum")
            if int(counts.get(f"{prefix}_actors") or 0) < int(rules.get("minimum_actors_per_split") or 1):
                raise SplitValidationError(f"{prefix} actor count is below the preregistered minimum")
            if int(counts.get(f"{prefix}_repositories") or 0) < int(rules.get("minimum_repositories_per_split") or 1):
                raise SplitValidationError(f"{prefix} repository count is below the preregistered minimum")

    return {
        "status": "valid",
        "split_root": str(split_root.resolve()),
        "split_manifest_sha256": _file_hash(manifest_path),
        "codebook_pool_sha256": actual_pool_hash,
        "codebook_texts": len(codebook_texts),
        "development_texts": len(development_texts),
        "evaluation_texts": len(evaluation_texts),
        "codebook_actors": len(codebook_actors),
        "development_actors": len(development_actors),
        "evaluation_actors": len(evaluation_actors),
        "codebook_repositories": len(codebook_repositories),
        "development_repositories": len(development_repositories),
        "evaluation_repositories": len(evaluation_repositories),
        "source_provenance_required": require_source_provenance,
        "source_records_rehashed": source_records_rehashed,
        "source_records_manifested": len(codebook_source_records),
        "near_duplicate_policy_validated": schema_version >= 2,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split-root", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--require-source-provenance", action="store_true")
    args = parser.parse_args()

    result = validate_split_root(
        args.split_root,
        require_source_provenance=args.require_source_provenance,
    )
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
