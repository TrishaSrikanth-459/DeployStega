#!/usr/bin/env python3
"""Validate split hashes and leakage constraints before any experiment runs."""

from __future__ import annotations

import argparse
import hashlib
import json
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Set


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


def _manifest_values(records: Iterable[Mapping[str, Any]], key: str) -> Set[str]:
    return {value for record in records for value in record.get(key, [])}


def validate_split_root(split_root: Path) -> Dict[str, Any]:
    manifest_path = split_root / "split_manifest.json"
    if not manifest_path.exists():
        raise SplitValidationError(f"missing split manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    codebook_source_records = manifest.get("codebook_sources", [])
    development_records = manifest.get("development", [])
    evaluation_records = manifest.get("evaluation", [])
    if not codebook_source_records:
        raise SplitValidationError("manifest contains no codebook source provenance")

    for record in codebook_source_records:
        source_path = Path(str(record.get("source_path") or ""))
        if not source_path.is_absolute() or not source_path.exists():
            raise SplitValidationError(f"codebook source is missing: {source_path}")
        actual = _file_hash(source_path)
        if actual != record["sha256"]:
            raise SplitValidationError(
                f"codebook source hash mismatch for {source_path}: {actual} != {record['sha256']}"
            )

    for split_name, records in (
        ("development", development_records),
        ("evaluation", evaluation_records),
    ):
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

    codebook_paths = sorted((split_root / "codebook_train").rglob("*.jsonl"))
    development_paths = sorted((split_root / "development" / "carriers").glob("*.jsonl"))
    evaluation_paths = sorted((split_root / "evaluation" / "carriers").glob("*.jsonl"))
    if not codebook_paths or not development_paths or not evaluation_paths:
        raise SplitValidationError("all three split directories must contain JSONL data")
    codebook_pool = manifest.get("codebook_pool") or {}
    expected_codebook_path = split_root / str(codebook_pool.get("path") or "")
    if codebook_paths != [expected_codebook_path]:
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
    codebook_texts = _text_hashes(codebook_paths)
    development_texts = _text_hashes(development_paths)
    evaluation_texts = _text_hashes(evaluation_paths)
    if codebook_texts & development_texts:
        raise SplitValidationError("codebook text overlaps development carriers")
    if codebook_texts & evaluation_texts:
        raise SplitValidationError("codebook text overlaps evaluation carriers")
    if development_texts & evaluation_texts:
        raise SplitValidationError("development text overlaps evaluation carriers")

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
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split-root", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    result = validate_split_root(args.split_root)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
