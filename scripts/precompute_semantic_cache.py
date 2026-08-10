#!/usr/bin/env python3
"""Precompute one deterministic shard of model-backed semantic transforms."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from adversarial_evaluation import (
    SemanticFeatureExtractor,
    load_normalized_routing_records,
    require_immutable_model_revision,
)
from semantic_disk_cache import SemanticDiskCache, text_digest


def _resolve(base: Path, value: str) -> Path:
    path = Path(value)
    return path.resolve() if path.is_absolute() else (base / path).resolve()


def _matrix_directories(path: Path) -> list[Path]:
    value = json.loads(path.read_text(encoding="utf-8"))
    base = path.parent.resolve()
    directories = [_resolve(base, str(value["benign_dir"]))]
    arms = value.get("arms")
    if not isinstance(arms, dict):
        raise ValueError(f"matrix has no arms object: {path}")
    directories.extend(_resolve(base, str(arm["covert_dir"])) for arm in arms.values())
    return directories


def _capacity_directories(path: Path) -> list[Path]:
    value = json.loads(path.read_text(encoding="utf-8"))
    settings = value.get("settings")
    if not isinstance(settings, list):
        raise ValueError(f"capacity manifest has no settings list: {path}")
    directories: list[Path] = []
    for setting in settings:
        matrix = _resolve(path.parent.resolve(), str(setting["matrix"]))
        directories.extend(_matrix_directories(matrix))
    return directories


def collect_texts(
    directories: list[Path],
    *,
    max_files_per_directory: int | None,
) -> tuple[list[str], dict[str, Any]]:
    texts: dict[str, str] = {}
    files_scanned = 0
    events_scanned = 0
    directory_counts: dict[str, int] = {}
    for directory in sorted(set(directories)):
        if not directory.is_dir():
            raise FileNotFoundError(f"semantic input directory does not exist: {directory}")
        files = sorted(directory.glob("*.jsonl"))
        if max_files_per_directory is not None:
            files = files[:max_files_per_directory]
        directory_counts[str(directory)] = len(files)
        for path in files:
            records = load_normalized_routing_records(path)
            files_scanned += 1
            events_scanned += len(records)
            for record in records:
                if record.semantic_text is None:
                    continue
                text = str(record.semantic_text).replace("\x00", "").strip()
                if not text:
                    continue
                if len(text) > 8000:
                    text = text[:8000]
                texts.setdefault(text_digest(text), text)
    return [texts[key] for key in sorted(texts)], {
        "files_scanned": files_scanned,
        "events_scanned": events_scanned,
        "directory_file_counts": directory_counts,
        "unique_texts_total": len(texts),
    }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--matrix", type=Path)
    source.add_argument("--capacity-manifest", type=Path)
    source.add_argument("--input-dir", type=Path, action="append")
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--max-files-per-directory", type=int)
    parser.add_argument("--semantic-lm-revision", required=True)
    parser.add_argument("--semantic-embedding-revision", required=True)
    args = parser.parse_args()

    require_immutable_model_revision(args.semantic_lm_revision, "semantic LM revision")
    require_immutable_model_revision(
        args.semantic_embedding_revision,
        "semantic embedding revision",
    )
    if args.shard_count < 1 or not 0 <= args.shard_index < args.shard_count:
        parser.error("shard index must be in [0, shard count)")
    if args.cache.exists():
        raise FileExistsError(f"refusing to overwrite semantic cache: {args.cache}")

    if args.matrix:
        directories = _matrix_directories(args.matrix.resolve())
        source_description = {"matrix": str(args.matrix.resolve())}
    elif args.capacity_manifest:
        directories = _capacity_directories(args.capacity_manifest.resolve())
        source_description = {"capacity_manifest": str(args.capacity_manifest.resolve())}
    else:
        directories = [path.resolve() for path in args.input_dir]
        source_description = {"input_directories": [str(path) for path in directories]}

    texts, scan_report = collect_texts(
        directories,
        max_files_per_directory=args.max_files_per_directory,
    )
    shard_texts = [
        text
        for text in texts
        if int(text_digest(text), 16) % args.shard_count == args.shard_index
    ]
    extractor = SemanticFeatureExtractor(
        normalization_mode="raw",
        lm_revision=args.semantic_lm_revision,
        embedding_revision=args.semantic_embedding_revision,
        semantic_cache_path=str(args.cache),
    )
    computed = extractor.prewarm_texts(shard_texts)
    extractor.close()
    with SemanticDiskCache(args.cache) as cache:
        cache_rows = cache.row_count()

    report = {
        "schema_version": 1,
        "analysis_type": "fixed_semantic_transform_precomputation",
        "contains_labels": False,
        "contains_fitted_statistics": False,
        "source": source_description,
        **scan_report,
        "shard_index": args.shard_index,
        "shard_count": args.shard_count,
        "unique_texts_in_shard": len(shard_texts),
        "unique_texts_computed": computed,
        "cache_rows": cache_rows,
        "semantic_model_revisions": {
            "lm": args.semantic_lm_revision,
            "embedding": args.semantic_embedding_revision,
        },
        "cache_sha256": sha256_file(args.cache),
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
