#!/usr/bin/env python3
"""Build time-separated, identity-disjoint DeployStega research splits.

The split is created before codebook construction or covert generation:

* ``codebook_train`` contains a deduplicated text pool from the early window;
* ``development/carriers`` contains complete middle-window traces; and
* ``evaluation/carriers`` contains complete later-window traces.

Traces crossing a time boundary are excluded.  Actors and repositories that
appear in more than one window are excluded from every window.  Development
traces sharing normalized semantic text with evaluation traces are excluded.
Finally, codebook texts occurring in either later split are removed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import shutil
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Set, Tuple


TEXT_KEYS = ("semantic_text", "text", "body", "message", "content", "title")
ACTOR_KEYS = ("user_key", "actor_id", "actor_login", "login", "user_id")


class SplitBuildError(ValueError):
    pass


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _normalise_text(value: str) -> str:
    return " ".join(value.replace("\x00", "").split())


def _text(event: Mapping[str, Any]) -> str:
    for key in TEXT_KEYS:
        value = event.get(key)
        if value is not None and str(value).strip():
            return _normalise_text(str(value))
    return ""


def _text_hash(value: str) -> str:
    canonical = unicodedata.normalize("NFKC", _normalise_text(value)).casefold()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _parse_boundary(value: str) -> float:
    try:
        return float(value)
    except ValueError:
        pass
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise SplitBuildError("ISO time boundaries must include a timezone")
    return parsed.timestamp()


def _timestamp(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    raw = str(value or "").strip()
    if not raw:
        raise SplitBuildError("timestamp is empty")
    try:
        return float(raw)
    except ValueError:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise SplitBuildError("event ISO timestamps must include a timezone")
        return parsed.timestamp()


def _actor_ids(event: Mapping[str, Any]) -> Set[str]:
    result: Set[str] = set()
    for key in ACTOR_KEYS:
        value = event.get(key)
        if value not in (None, "", []):
            # Field aliases must not create different identities for the same
            # actor. Case-fold strings because platform logins are case-insensitive.
            canonical = value.casefold() if isinstance(value, str) else value
            result.add(f"actor:{_canonical_json(canonical)}")
    return result


def _repository_id(event: Mapping[str, Any]) -> str:
    explicit = event.get("repository_id") or event.get("repository_full_name")
    if explicit not in (None, "", []):
        canonical = explicit.casefold() if isinstance(explicit, str) else explicit
        return f"repository:{_canonical_json(canonical)}"
    identifier = event.get("identifier") or event.get("artifact_ids")
    if isinstance(identifier, list) and len(identifier) >= 2:
        owner_repo = [
            item.casefold() if isinstance(item, str) else item
            for item in identifier[:2]
        ]
        return f"repository:{_canonical_json(owner_repo)}"
    url = str(event.get("url") or "").strip()
    if url:
        parts = [part for part in url.split("/") if part]
        if "github.com" in parts:
            index = parts.index("github.com")
            if len(parts) > index + 2:
                return f"repository:{parts[index + 1].casefold()}/{parts[index + 2].casefold()}"
    return ""


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SplitBuildError(f"invalid JSON in {path}:{line_number}: {exc}") from exc
            if not isinstance(value, dict):
                raise SplitBuildError(f"expected object in {path}:{line_number}")
            rows.append(value)
    if not rows:
        raise SplitBuildError(f"trace is empty: {path}")
    return rows


@dataclass(frozen=True)
class TraceRecord:
    path: Path
    rows: Tuple[Dict[str, Any], ...]
    minimum_time: float
    maximum_time: float
    actor_ids: frozenset[str]
    repository_ids: frozenset[str]
    text_hashes: frozenset[str]
    sha256: str

    @classmethod
    def load(cls, path: Path) -> "TraceRecord":
        rows = _load_jsonl(path)
        timestamps: List[float] = []
        actors: Set[str] = set()
        repositories: Set[str] = set()
        texts: Set[str] = set()
        for row in rows:
            value = row.get("timestamp")
            if value is None:
                raise SplitBuildError(f"event has no timestamp in {path}")
            timestamps.append(_timestamp(value))
            actors.update(_actor_ids(row))
            repository = _repository_id(row)
            if repository:
                repositories.add(repository)
            value_text = _text(row)
            if value_text:
                texts.add(_text_hash(value_text))
        if not actors:
            # File identity is a conservative fallback for anonymized corpora.
            actors.add(f"trace:{path.stem}")
        return cls(
            path=path,
            rows=tuple(rows),
            minimum_time=min(timestamps),
            maximum_time=max(timestamps),
            actor_ids=frozenset(actors),
            repository_ids=frozenset(repositories),
            text_hashes=frozenset(texts),
            sha256=_file_hash(path),
        )


def _initial_window(record: TraceRecord, codebook_end: float, development_end: float) -> str:
    if record.maximum_time < codebook_end:
        return "codebook_train"
    if record.minimum_time >= codebook_end and record.maximum_time < development_end:
        return "development"
    if record.minimum_time >= development_end:
        return "evaluation"
    return "boundary_crossing"


def _cross_window_values(
    records_by_window: Mapping[str, Sequence[TraceRecord]],
    attribute: str,
) -> Set[str]:
    windows_by_value: Dict[str, Set[str]] = defaultdict(set)
    for window, records in records_by_window.items():
        for record in records:
            for value in getattr(record, attribute):
                windows_by_value[value].add(window)
    return {value for value, windows in windows_by_value.items() if len(windows) > 1}


def _prepare_output(output_root: Path, *, overwrite: bool) -> None:
    if output_root.exists() and any(output_root.iterdir()):
        if not overwrite:
            raise SplitBuildError(
                f"output directory is not empty: {output_root}; pass --overwrite to replace it"
            )
        resolved = output_root.resolve()
        if resolved == Path(resolved.anchor):
            raise SplitBuildError("refusing to overwrite a filesystem root")
        shutil.rmtree(resolved)
    output_root.mkdir(parents=True, exist_ok=True)


def _copy_records(records: Sequence[TraceRecord], target: Path) -> List[Dict[str, Any]]:
    target.mkdir(parents=True, exist_ok=True)
    manifest: List[Dict[str, Any]] = []
    for index, record in enumerate(sorted(records, key=lambda item: (item.minimum_time, item.path.name))):
        output_name = f"trace_{index:06d}.jsonl"
        shutil.copy2(record.path, target / output_name)
        manifest.append(
            {
                "output": output_name,
                "source": record.path.name,
                "sha256": record.sha256,
                "events": len(record.rows),
                "minimum_timestamp": record.minimum_time,
                "maximum_timestamp": record.maximum_time,
                "actor_hashes": sorted(
                    hashlib.sha256(value.encode("utf-8")).hexdigest() for value in record.actor_ids
                ),
                "repository_hashes": sorted(
                    hashlib.sha256(value.encode("utf-8")).hexdigest()
                    for value in record.repository_ids
                ),
                "text_hashes": sorted(record.text_hashes),
            }
        )
    return manifest


def _source_records_manifest(records: Sequence[TraceRecord]) -> List[Dict[str, Any]]:
    """Record immutable provenance for sources that are reduced to a text pool."""

    manifest: List[Dict[str, Any]] = []
    for record in sorted(records, key=lambda item: (item.minimum_time, str(item.path))):
        manifest.append(
            {
                "source_path": str(record.path.resolve()),
                "sha256": record.sha256,
                "events": len(record.rows),
                "minimum_timestamp": record.minimum_time,
                "maximum_timestamp": record.maximum_time,
                "actor_hashes": sorted(
                    hashlib.sha256(value.encode("utf-8")).hexdigest()
                    for value in record.actor_ids
                ),
                "repository_hashes": sorted(
                    hashlib.sha256(value.encode("utf-8")).hexdigest()
                    for value in record.repository_ids
                ),
                "text_hashes": sorted(record.text_hashes),
            }
        )
    return manifest


def _build_codebook_pool(
    records: Sequence[TraceRecord],
    *,
    forbidden_text_hashes: Set[str],
    output_path: Path,
) -> Tuple[List[Dict[str, Any]], Counter]:
    selected: Dict[Tuple[str, str], Dict[str, Any]] = {}
    removed = Counter()
    for record in records:
        for row in record.rows:
            artifact_class = str(row.get("artifact_class") or row.get("artifactClass") or "")
            action_type = str(row.get("action_type") or row.get("action") or "").lower()
            text = _text(row)
            if not artifact_class or action_type != "edit" or not text:
                continue
            digest = _text_hash(text)
            if digest in forbidden_text_hashes:
                removed["later_split_overlap"] += 1
                continue
            key = (artifact_class, digest)
            selected.setdefault(
                key,
                {
                    "artifact_class": artifact_class,
                    "action_type": "edit",
                    "semantic_text": text,
                    "semantic_content_type": f"{artifact_class}:edit",
                    "text_sha256": digest,
                },
            )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as handle:
        for key in sorted(selected):
            handle.write(json.dumps(selected[key], ensure_ascii=False, separators=(",", ":")) + "\n")
    counts = Counter(value["artifact_class"] for value in selected.values())
    return list(selected.values()), counts


def build_research_splits(
    *,
    input_dir: Path,
    output_root: Path,
    codebook_end: float,
    development_end: float,
    overwrite: bool,
) -> Dict[str, Any]:
    if codebook_end >= development_end:
        raise SplitBuildError("codebook_end must be earlier than development_end")
    _prepare_output(output_root, overwrite=overwrite)

    paths = sorted(input_dir.glob("**/*.jsonl"))
    if not paths:
        raise SplitBuildError(f"no JSONL traces found under {input_dir}")
    records = [TraceRecord.load(path) for path in paths]
    initial: Dict[str, List[TraceRecord]] = defaultdict(list)
    for record in records:
        initial[_initial_window(record, codebook_end, development_end)].append(record)

    candidate_windows = {
        name: list(initial.get(name, []))
        for name in ("codebook_train", "development", "evaluation")
    }
    cross_actors = _cross_window_values(candidate_windows, "actor_ids")
    cross_repositories = _cross_window_values(candidate_windows, "repository_ids")

    excluded_identity: List[TraceRecord] = []
    identity_clean: Dict[str, List[TraceRecord]] = defaultdict(list)
    for window, window_records in candidate_windows.items():
        for record in window_records:
            if record.actor_ids & cross_actors or record.repository_ids & cross_repositories:
                excluded_identity.append(record)
            else:
                identity_clean[window].append(record)

    evaluation_records = identity_clean["evaluation"]
    evaluation_texts = set().union(*(record.text_hashes for record in evaluation_records)) if evaluation_records else set()
    development_records: List[TraceRecord] = []
    excluded_text_overlap: List[TraceRecord] = []
    for record in identity_clean["development"]:
        if record.text_hashes & evaluation_texts:
            excluded_text_overlap.append(record)
        else:
            development_records.append(record)
    development_texts = (
        set().union(*(record.text_hashes for record in development_records))
        if development_records
        else set()
    )

    codebook_records = identity_clean["codebook_train"]
    if not codebook_records:
        raise SplitBuildError(
            "no codebook source traces remain after time and identity exclusions"
        )
    if not development_records:
        raise SplitBuildError(
            "no development traces remain after time, identity, and text-overlap exclusions"
        )
    if not evaluation_records:
        raise SplitBuildError(
            "no evaluation traces remain after time and identity exclusions"
        )
    usable_codebook_texts = {
        (str(row.get("artifact_class") or row.get("artifactClass") or ""), _text_hash(text))
        for record in codebook_records
        for row in record.rows
        if str(row.get("action_type") or row.get("action") or "").lower() == "edit"
        and (text := _text(row))
        and _text_hash(text) not in development_texts | evaluation_texts
    }
    if not usable_codebook_texts:
        raise SplitBuildError(
            "no unique edit texts remain for the codebook after later-split overlap removal"
        )
    development_manifest = _copy_records(
        development_records,
        output_root / "development" / "carriers",
    )
    evaluation_manifest = _copy_records(
        evaluation_records,
        output_root / "evaluation" / "carriers",
    )
    pool_rows, pool_counts = _build_codebook_pool(
        codebook_records,
        forbidden_text_hashes=development_texts | evaluation_texts,
        output_path=output_root / "codebook_train" / "codebook_pool.jsonl",
    )
    codebook_pool_path = output_root / "codebook_train" / "codebook_pool.jsonl"

    summary = {
        "schema_version": 1,
        "input_dir": str(input_dir.resolve()),
        "boundaries": {
            "codebook_end": codebook_end,
            "development_end": development_end,
        },
        "rules": {
            "time_separated": True,
            "boundary_crossing_traces_excluded": True,
            "cross_window_actors_excluded": True,
            "cross_window_repositories_excluded": True,
            "development_evaluation_text_overlap_excluded": True,
            "codebook_later_text_overlap_removed": True,
        },
        "counts": {
            "input_traces": len(records),
            "boundary_crossing_traces": len(initial.get("boundary_crossing", [])),
            "identity_overlap_traces_excluded": len(excluded_identity),
            "development_text_overlap_traces_excluded": len(excluded_text_overlap),
            "codebook_source_traces": len(codebook_records),
            "codebook_unique_texts": len(pool_rows),
            "development_traces": len(development_records),
            "evaluation_traces": len(evaluation_records),
        },
        "codebook_counts_by_artifact_class": dict(sorted(pool_counts.items())),
        "codebook_sources": _source_records_manifest(codebook_records),
        "codebook_pool": {
            "path": "codebook_train/codebook_pool.jsonl",
            "sha256": _file_hash(codebook_pool_path),
            "rows": len(pool_rows),
        },
        "development": development_manifest,
        "evaluation": evaluation_manifest,
        "excluded_source_files": {
            "boundary_crossing": sorted(record.path.name for record in initial.get("boundary_crossing", [])),
            "identity_overlap": sorted(record.path.name for record in excluded_identity),
            "development_text_overlap": sorted(record.path.name for record in excluded_text_overlap),
        },
    }
    (output_root / "split_manifest.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument(
        "--codebook-end",
        required=True,
        help="exclusive early-window end as epoch seconds or timezone-aware ISO-8601",
    )
    parser.add_argument(
        "--development-end",
        required=True,
        help="exclusive development-window end as epoch seconds or timezone-aware ISO-8601",
    )
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    summary = build_research_splits(
        input_dir=args.input_dir,
        output_root=args.output_root,
        codebook_end=_parse_boundary(args.codebook_end),
        development_end=_parse_boundary(args.development_end),
        overwrite=args.overwrite,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
