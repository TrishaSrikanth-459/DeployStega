#!/usr/bin/env python3
"""Disk-bounded GH Archive acquisition for high-capacity carrier traces.

The general corpus collector keeps an in-memory actor map and is appropriate
for bounded hours. This capacity collector makes three hash-bound streaming
passes while storing only identity pairs, ordered eligibility metadata, and
finally the selected row bodies. It deletes the staging database afterward.
Raw GH Archive files are hashed while streaming and are never persisted.

The collector supports either fit/development acquisition or the historical
fit/development/evaluation acquisition.  The two-window mode exists so a new
development protocol can be qualified without selecting or downloading a
future final-evaluation window.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sqlite3
import zlib
from collections import defaultdict
from pathlib import Path
from typing import Any

try:
    from scripts.build_research_splits import _text_shingles
    from scripts.collect_gharchive_corpus import (
        _iter_hour,
        _parse_window,
        _parse_window_minimum,
        content_slot_count,
        normalize_event,
    )
except ImportError:  # pragma: no cover - direct script execution
    from build_research_splits import _text_shingles
    from collect_gharchive_corpus import (
        _iter_hour,
        _parse_window,
        _parse_window_minimum,
        content_slot_count,
        normalize_event,
    )


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _emit_live_progress(*, phase: str, source: dict[str, Any]) -> None:
    record = {
        "schema_version": 1,
        "phase": phase,
        "window": source["window"],
        "url": source["url"],
        "compressed_sha256": source["compressed_sha256"],
        "compressed_bytes_streamed": source["compressed_bytes_streamed"],
        "events": source["events"],
        "normalized_rows": source["normalized_rows"],
    }
    print("LIVE_PROGRESS " + json.dumps(record, sort_keys=True), flush=True)


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=OFF")
    connection.execute("PRAGMA synchronous=OFF")
    connection.execute("PRAGMA temp_store=FILE")
    connection.execute("PRAGMA cache_size=-131072")
    connection.execute(
        """
        CREATE TABLE actor_repository (
            window_name TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            repository_id TEXT NOT NULL,
            PRIMARY KEY (window_name, actor_id, repository_id)
        ) WITHOUT ROWID
        """
    )
    return connection


def _flush_identities(connection: sqlite3.Connection, rows: list[tuple[str, str, str]]) -> None:
    if not rows:
        return
    connection.executemany(
        "INSERT OR IGNORE INTO actor_repository VALUES (?, ?, ?)",
        rows,
    )
    connection.commit()
    rows.clear()


def _stream_identity_pass(
    connection: sqlite3.Connection,
    *,
    windows: dict[str, tuple[str, list[int]]],
    artifact_class: str,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    provenance: list[dict[str, Any]] = []
    raw_counts: dict[str, int] = {}
    batch: list[tuple[str, str, str]] = []
    for window_name, (date, hours) in windows.items():
        window_events = 0
        window_rows = 0
        for hour in hours:
            events, source = _iter_hour(date, hour)
            source_events = 0
            source_rows = 0
            for event in events:
                source_events += 1
                for row in normalize_event(event):
                    source_rows += 1
                    batch.append(
                        (
                            window_name,
                            str(row["actor_id"]),
                            str(row["repository_id"]),
                        )
                    )
                    if len(batch) >= 10000:
                        _flush_identities(connection, batch)
            _flush_identities(connection, batch)
            hashing = source.pop("_hashing_reader")
            source.update(
                {
                    "compressed_sha256": hashing.digest.hexdigest(),
                    "compressed_bytes_streamed": hashing.bytes_read,
                    "events": source_events,
                    "normalized_rows": source_rows,
                    "window": window_name,
                }
            )
            provenance.append(source)
            _emit_live_progress(phase="identity_repository", source=source)
            window_events += source_events
            window_rows += source_rows
        raw_counts[f"{window_name}.events"] = window_events
        raw_counts[f"{window_name}.normalized_rows"] = window_rows
    return provenance, raw_counts


def _build_exclusions(
    connection: sqlite3.Connection,
    *,
    symmetric_global_exclusion: bool = True,
) -> dict[str, int | str]:
    connection.executescript(
        """
        CREATE INDEX identity_actor_window
        ON actor_repository(actor_id, window_name);
        CREATE INDEX identity_repository_window
        ON actor_repository(repository_id, window_name);

        CREATE TABLE cross_actor AS
        SELECT actor_id
        FROM actor_repository
        GROUP BY actor_id
        HAVING COUNT(DISTINCT window_name) > 1;
        CREATE UNIQUE INDEX cross_actor_id ON cross_actor(actor_id);

        CREATE TABLE cross_repository AS
        SELECT repository_id
        FROM actor_repository
        GROUP BY repository_id
        HAVING COUNT(DISTINCT window_name) > 1;
        CREATE UNIQUE INDEX cross_repository_id ON cross_repository(repository_id);
        """
    )
    if symmetric_global_exclusion:
        connection.executescript(
            """
            CREATE TABLE excluded_actor AS
            SELECT actor_id FROM cross_actor
            UNION
            SELECT DISTINCT actor_repository.actor_id
            FROM actor_repository
            INNER JOIN cross_repository USING (repository_id);
            """
        )
        exclusion_mode = "symmetric_global_actor_and_repository"
    else:
        connection.executescript(
            """
            CREATE TABLE excluded_actor (
                actor_id TEXT NOT NULL PRIMARY KEY
            ) WITHOUT ROWID;
            """
        )
        exclusion_mode = "selected_development_actor_repository_text"
    connection.execute("CREATE UNIQUE INDEX excluded_actor_id ON excluded_actor(actor_id)")
    connection.commit()
    return {
        "exclusion_mode": exclusion_mode,
        "cross_window_actors": int(connection.execute("SELECT COUNT(*) FROM cross_actor").fetchone()[0]),
        "cross_window_repositories": int(
            connection.execute("SELECT COUNT(*) FROM cross_repository").fetchone()[0]
        ),
        "actors_excluded_for_identity_or_repository_overlap": int(
            connection.execute("SELECT COUNT(*) FROM excluded_actor").fetchone()[0]
        ),
    }


def _release_identity_tables(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        DROP INDEX identity_actor_window;
        DROP INDEX identity_repository_window;
        DROP TABLE actor_repository;
        DROP TABLE cross_actor;
        DROP TABLE cross_repository;
        """
    )
    connection.commit()


def _create_clean_events(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE clean_events (
            window_name TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            timestamp REAL NOT NULL,
            event_order TEXT NOT NULL,
            row_sequence INTEGER NOT NULL,
            content_slot INTEGER NOT NULL,
            PRIMARY KEY (window_name, actor_id, timestamp, event_order, row_sequence)
        ) WITHOUT ROWID
        """
    )
    connection.execute(
        """
        CREATE TEMP TABLE incoming_clean_events (
            window_name TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            timestamp REAL NOT NULL,
            event_order TEXT NOT NULL,
            row_sequence INTEGER NOT NULL,
            content_slot INTEGER NOT NULL
        )
        """
    )
    connection.commit()


def _flush_clean_events(connection: sqlite3.Connection, rows: list[tuple[Any, ...]]) -> None:
    if not rows:
        return
    connection.executemany(
        "INSERT INTO incoming_clean_events VALUES (?, ?, ?, ?, ?, ?)", rows
    )
    connection.execute(
        """
        INSERT INTO clean_events
        SELECT incoming.*
        FROM incoming_clean_events AS incoming
        LEFT JOIN excluded_actor AS excluded USING (actor_id)
        WHERE excluded.actor_id IS NULL
        """
    )
    connection.execute("DELETE FROM incoming_clean_events")
    connection.commit()
    rows.clear()


def _stream_clean_event_pass(
    connection: sqlite3.Connection,
    *,
    windows: dict[str, tuple[str, list[int]]],
    artifact_class: str,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    _create_clean_events(connection)
    provenance: list[dict[str, Any]] = []
    raw_counts: dict[str, int] = {}
    batch: list[tuple[Any, ...]] = []
    row_sequence = 0
    for window_name, (date, hours) in windows.items():
        window_events = 0
        window_rows = 0
        for hour in hours:
            events, source = _iter_hour(date, hour)
            source_events = 0
            source_rows = 0
            for event in events:
                source_events += 1
                for row in normalize_event(event):
                    source_rows += 1
                    row_sequence += 1
                    batch.append(
                        (
                            window_name,
                            str(row["actor_id"]),
                            float(row["timestamp"]),
                            str(row["source_event_id_sha256"]),
                            row_sequence,
                            int(
                                content_slot_count([row], artifact_class=artifact_class)
                                == 1
                            ),
                        )
                    )
                    if len(batch) >= 10000:
                        _flush_clean_events(connection, batch)
            _flush_clean_events(connection, batch)
            hashing = source.pop("_hashing_reader")
            source.update(
                {
                    "compressed_sha256": hashing.digest.hexdigest(),
                    "compressed_bytes_streamed": hashing.bytes_read,
                    "events": source_events,
                    "normalized_rows": source_rows,
                    "window": window_name,
                }
            )
            provenance.append(source)
            _emit_live_progress(phase="ordered_slot_eligibility", source=source)
            window_events += source_events
            window_rows += source_rows
        raw_counts[f"{window_name}.events"] = window_events
        raw_counts[f"{window_name}.normalized_rows"] = window_rows
    return provenance, raw_counts


def _eligible_actors(
    connection: sqlite3.Connection,
    *,
    window_name: str,
    minimum_events: int,
    maximum_events: int,
    minimum_slots: int,
) -> list[str]:
    query = """
        WITH ranked AS (
            SELECT
                actor_id,
                content_slot,
                ROW_NUMBER() OVER (
                    PARTITION BY actor_id
                    ORDER BY timestamp, event_order, row_sequence
                ) AS row_number
            FROM clean_events
            WHERE window_name = ?
        )
        SELECT actor_id
        FROM ranked
        WHERE row_number <= ?
        GROUP BY actor_id
        HAVING COUNT(*) >= ? AND SUM(content_slot) >= ?
        ORDER BY actor_id
    """
    return [
        str(row[0])
        for row in connection.execute(
            query,
            (window_name, maximum_events, minimum_events, minimum_slots),
        )
    ]


def _compressed_row(row: dict[str, Any]) -> bytes:
    return zlib.compress(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        level=1,
    )


def _flush_selected_rows(connection: sqlite3.Connection, rows: list[tuple[Any, ...]]) -> None:
    if not rows:
        return
    connection.executemany(
        "INSERT INTO selected_rows VALUES (?, ?, ?, ?, ?, ?, ?)", rows
    )
    connection.commit()
    rows.clear()


class _OwnedTextOverlapIndex:
    def __init__(self, *, shingle_size: int = 5, threshold: float = 0.8):
        self.shingle_size = shingle_size
        self.threshold = threshold
        self._sets: list[frozenset[str]] = []
        self._owners: list[str] = []
        self._by_shingle: dict[str, set[int]] = defaultdict(set)

    def add(self, owner: str, texts: list[str]) -> None:
        for text in sorted(set(texts)):
            shingles = _text_shingles(text, self.shingle_size)
            if not shingles:
                continue
            index = len(self._sets)
            self._sets.append(shingles)
            self._owners.append(owner)
            for shingle in shingles:
                self._by_shingle[shingle].add(index)

    def overlapping_owners(self, text: str) -> set[str]:
        query = _text_shingles(text, self.shingle_size)
        if not query:
            return set()
        candidates: set[int] = set()
        for shingle in query:
            candidates.update(self._by_shingle.get(shingle, ()))
        owners: set[str] = set()
        for index in candidates:
            reference = self._sets[index]
            union = len(query | reference)
            if union and len(query & reference) / union >= self.threshold:
                owners.add(self._owners[index])
        return owners

    def overlaps(self, text: str) -> bool:
        return bool(self.overlapping_owners(text))


def _candidate_metadata(
    connection: sqlite3.Connection,
    *,
    candidate_actors: dict[str, list[str]],
    maximum_events: int,
) -> tuple[dict[str, dict[str, list[str]]], dict[str, dict[str, set[str]]]]:
    texts: dict[str, dict[str, list[str]]] = defaultdict(dict)
    repositories: dict[str, dict[str, set[str]]] = defaultdict(dict)
    for window_name, actors in candidate_actors.items():
        for actor_id in actors:
            actor_texts: list[str] = []
            actor_repositories: set[str] = set()
            rows = connection.execute(
                """
                SELECT row_blob
                FROM selected_rows
                WHERE window_name = ? AND actor_id = ?
                ORDER BY timestamp, event_order, row_sequence
                LIMIT ?
                """,
                (window_name, actor_id, maximum_events),
            )
            for (blob,) in rows:
                row = json.loads(zlib.decompress(blob).decode("utf-8"))
                text = " ".join(str(row.get("semantic_text") or "").split())
                if text:
                    actor_texts.append(text)
                repository = str(row.get("repository_id") or "").strip()
                if repository:
                    actor_repositories.add(repository)
            texts[window_name][actor_id] = actor_texts
            repositories[window_name][actor_id] = actor_repositories
    return dict(texts), dict(repositories)


def _repository_greedy(
    actors: set[str] | list[str],
    *,
    repositories: dict[str, set[str]],
    target: int,
    rng: random.Random,
) -> tuple[list[str], set[str]]:
    remaining = sorted(actors)
    rng.shuffle(remaining)
    selected: list[str] = []
    covered: set[str] = set()
    while remaining and len(selected) < target:
        best_index = max(
            range(len(remaining)),
            key=lambda index: len(repositories[remaining[index]] - covered),
        )
        actor = remaining.pop(best_index)
        selected.append(actor)
        covered.update(repositories[actor])
    return selected, covered


def _select_text_disjoint_actors(
    *,
    candidate_actors: dict[str, list[str]],
    texts: dict[str, dict[str, list[str]]],
    repositories: dict[str, dict[str, set[str]]],
    target: int,
    seed: int,
) -> tuple[dict[str, list[str]], dict[str, Any]]:
    development = candidate_actors["development"]
    evaluation = candidate_actors["evaluation"]
    development_index = _OwnedTextOverlapIndex()
    for actor in development:
        development_index.add(actor, texts["development"][actor])
    conflicts: dict[str, set[str]] = {}
    for actor in evaluation:
        actor_conflicts: set[str] = set()
        for text in texts["evaluation"][actor]:
            actor_conflicts.update(development_index.overlapping_owners(text))
        conflicts[actor] = actor_conflicts

    best_remaining = 0
    selected_evaluation: list[str] | None = None
    available_development: set[str] | None = None
    for attempt in range(64):
        rng = random.Random(seed + attempt)
        remaining_evaluation = list(evaluation)
        rng.shuffle(remaining_evaluation)
        available = set(development)
        chosen: list[str] = []
        covered_repositories: set[str] = set()
        while remaining_evaluation and len(chosen) < target:
            viable = [
                actor
                for actor in remaining_evaluation
                if len(available - conflicts[actor]) >= target
            ]
            if not viable:
                break
            rank = {actor: index for index, actor in enumerate(remaining_evaluation)}
            actor = min(
                viable,
                key=lambda value: (
                    len(conflicts[value] & available),
                    -len(repositories["evaluation"][value] - covered_repositories),
                    rank[value],
                ),
            )
            chosen.append(actor)
            covered_repositories.update(repositories["evaluation"][actor])
            available.difference_update(conflicts[actor])
            remaining_evaluation.remove(actor)
        best_remaining = max(best_remaining, len(available))
        if (
            len(chosen) == target
            and len(available) >= target
            and len(covered_repositories) >= target
        ):
            selected_evaluation = chosen
            available_development = available
            break
    if selected_evaluation is None or available_development is None:
        raise ValueError(
            f"could not construct {target} development/evaluation traces with the locked "
            f"near-text rule; best remaining development candidates={best_remaining}"
        )

    rng = random.Random(seed ^ 0xD3E10)
    selected_development, development_repositories = _repository_greedy(
        available_development,
        repositories=repositories["development"],
        target=target,
        rng=rng,
    )
    evaluation_repositories = set().union(
        *(repositories["evaluation"][actor] for actor in selected_evaluation)
    )
    if len(development_repositories) < target:
        raise ValueError(
            "text-clean development candidates cover only "
            f"{len(development_repositories)} repositories; requires {target}"
        )

    later_index = _OwnedTextOverlapIndex()
    for window_name, actors in (
        ("development", selected_development),
        ("evaluation", selected_evaluation),
    ):
        for actor in actors:
            later_index.add(actor, texts[window_name][actor])
    clean_codebook = [
        actor
        for actor in candidate_actors["codebook_train"]
        if not any(later_index.overlaps(text) for text in texts["codebook_train"][actor])
    ]
    selected_codebook, codebook_repositories = _repository_greedy(
        clean_codebook,
        repositories=repositories["codebook_train"],
        target=target,
        rng=random.Random(seed ^ 0xC0DEB00),
    )
    if len(selected_codebook) < target or len(codebook_repositories) < target:
        raise ValueError(
            "text-clean codebook candidates are inadequate: "
            f"actors={len(clean_codebook)}, repositories={len(codebook_repositories)}, "
            f"required={target}"
        )

    selected = {
        "codebook_train": selected_codebook,
        "development": selected_development,
        "evaluation": selected_evaluation,
    }
    report = {
        "algorithm": "seeded_outcome_blind_cross_partition_text_conflict_greedy_v1",
        "text_shingle_size": 5,
        "maximum_jaccard_overlap": 0.8,
        "candidate_actors": {
            name: len(values) for name, values in candidate_actors.items()
        },
        "selected_actors": {name: len(values) for name, values in selected.items()},
        "selected_repositories": {
            "codebook_train": len(codebook_repositories),
            "development": len(development_repositories),
            "evaluation": len(evaluation_repositories),
        },
        "development_candidates_remaining_after_evaluation": len(
            available_development
        ),
        "codebook_candidates_without_later_text_overlap": len(clean_codebook),
    }
    return selected, report


def _select_fit_development_actors(
    *,
    candidate_actors: dict[str, list[str]],
    texts: dict[str, dict[str, list[str]]],
    repositories: dict[str, dict[str, set[str]]],
    target: int,
    seed: int,
) -> tuple[dict[str, list[str]], dict[str, Any]]:
    """Select a fit/development corpus without acquiring a final window."""

    if set(candidate_actors) != {"codebook_train", "development"}:
        raise ValueError("fit/development selection requires exactly two windows")
    selected_development, development_repositories = _repository_greedy(
        candidate_actors["development"],
        repositories=repositories["development"],
        target=target,
        rng=random.Random(seed ^ 0xD3E10),
    )
    if len(selected_development) < target or len(development_repositories) < target:
        raise ValueError(
            "development candidates are inadequate: "
            f"actors={len(selected_development)}, "
            f"repositories={len(development_repositories)}, required={target}"
        )

    development_index = _OwnedTextOverlapIndex()
    selected_development_actor_set = set(selected_development)
    for actor in selected_development:
        development_index.add(actor, texts["development"][actor])
    clean_codebook = [
        actor
        for actor in candidate_actors["codebook_train"]
        if actor not in selected_development_actor_set
        and not (repositories["codebook_train"][actor] & development_repositories)
        and not any(
            development_index.overlaps(text) for text in texts["codebook_train"][actor]
        )
    ]
    selected_codebook, codebook_repositories = _repository_greedy(
        clean_codebook,
        repositories=repositories["codebook_train"],
        target=target,
        rng=random.Random(seed ^ 0xC0DEB00),
    )
    if len(selected_codebook) < target or len(codebook_repositories) < target:
        raise ValueError(
            "text-clean codebook candidates are inadequate: "
            f"actors={len(selected_codebook)}, "
            f"repositories={len(codebook_repositories)}, required={target}"
        )

    selected = {
        "codebook_train": selected_codebook,
        "development": selected_development,
    }
    selected_codebook_repositories = set().union(
        *(repositories["codebook_train"][actor] for actor in selected_codebook)
    )
    selected_development_repositories = set().union(
        *(repositories["development"][actor] for actor in selected_development)
    )
    if set(selected_codebook) & set(selected_development):
        raise ValueError("fit/development actor separation failed after selection")
    if selected_codebook_repositories & selected_development_repositories:
        raise ValueError("fit/development repository separation failed after selection")
    report = {
        "algorithm": "seeded_outcome_blind_fit_development_actor_repository_text_greedy_v3",
        "text_shingle_size": 5,
        "maximum_jaccard_overlap": 0.8,
        "candidate_actors": {
            name: len(values) for name, values in candidate_actors.items()
        },
        "selected_actors": {name: len(values) for name, values in selected.items()},
        "selected_repositories": {
            "codebook_train": len(codebook_repositories),
            "development": len(development_repositories),
        },
        "codebook_candidates_without_selected_development_actor_repository_or_text_overlap": len(clean_codebook),
        "selected_actor_intersection": 0,
        "selected_repository_intersection": 0,
        "final_partition_acquired": False,
    }
    return selected, report


def _write_selected_pass(
    connection: sqlite3.Connection,
    *,
    windows: dict[str, tuple[str, list[int]]],
    output_root: Path,
    candidate_actors: dict[str, list[str]],
    maximum_events: int,
    artifact_class: str,
    target_traces: int,
    selection_seed: int,
) -> tuple[
    dict[str, dict[str, int]],
    list[dict[str, Any]],
    dict[str, int],
    dict[str, Any],
]:
    allowed_sequences: dict[tuple[str, str], set[int]] = {}
    for window_name, actors in candidate_actors.items():
        for actor in actors:
            allowed_sequences[(window_name, actor)] = {
                int(row[0])
                for row in connection.execute(
                    """
                    SELECT row_sequence
                    FROM clean_events
                    WHERE window_name = ? AND actor_id = ?
                    ORDER BY timestamp, event_order, row_sequence
                    LIMIT ?
                    """,
                    (window_name, actor, maximum_events),
                )
            }
    connection.execute("DROP TABLE clean_events")
    connection.execute(
        """
        CREATE TABLE selected_rows (
            window_name TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            timestamp REAL NOT NULL,
            event_order TEXT NOT NULL,
            row_sequence INTEGER NOT NULL,
            content_slot INTEGER NOT NULL,
            row_blob BLOB NOT NULL,
            PRIMARY KEY (window_name, actor_id, timestamp, event_order, row_sequence)
        ) WITHOUT ROWID
        """
    )
    connection.commit()
    provenance: list[dict[str, Any]] = []
    raw_counts: dict[str, int] = {}
    batch: list[tuple[Any, ...]] = []
    row_sequence = 0
    for window_name, (date, hours) in windows.items():
        window_events = 0
        window_rows = 0
        for hour in hours:
            events, source = _iter_hour(date, hour)
            source_events = 0
            source_rows = 0
            for event in events:
                source_events += 1
                for row in normalize_event(event):
                    source_rows += 1
                    row_sequence += 1
                    actor_id = str(row["actor_id"])
                    if row_sequence not in allowed_sequences.get(
                        (window_name, actor_id), ()
                    ):
                        continue
                    batch.append(
                        (
                            window_name,
                            actor_id,
                            float(row["timestamp"]),
                            str(row["source_event_id_sha256"]),
                            row_sequence,
                            int(
                                content_slot_count([row], artifact_class=artifact_class)
                                == 1
                            ),
                            _compressed_row(row),
                        )
                    )
                    if len(batch) >= 10000:
                        _flush_selected_rows(connection, batch)
            _flush_selected_rows(connection, batch)
            hashing = source.pop("_hashing_reader")
            source.update(
                {
                    "compressed_sha256": hashing.digest.hexdigest(),
                    "compressed_bytes_streamed": hashing.bytes_read,
                    "events": source_events,
                    "normalized_rows": source_rows,
                    "window": window_name,
                }
            )
            provenance.append(source)
            _emit_live_progress(phase="selected_trace_writing", source=source)
            window_events += source_events
            window_rows += source_rows
        raw_counts[f"{window_name}.events"] = window_events
        raw_counts[f"{window_name}.normalized_rows"] = window_rows

    texts, repositories = _candidate_metadata(
        connection,
        candidate_actors=candidate_actors,
        maximum_events=maximum_events,
    )
    if set(candidate_actors) == {"codebook_train", "development"}:
        selected_actors, selection_report = _select_fit_development_actors(
            candidate_actors=candidate_actors,
            texts=texts,
            repositories=repositories,
            target=target_traces,
            seed=selection_seed,
        )
    else:
        selected_actors, selection_report = _select_text_disjoint_actors(
            candidate_actors=candidate_actors,
            texts=texts,
            repositories=repositories,
            target=target_traces,
            seed=selection_seed,
        )
    stats = {
        name: {
            "traces": len(actors),
            "events": 0,
            "events_with_text": 0,
            "eligible_content_slots": 0,
        }
        for name, actors in selected_actors.items()
    }
    for window_name, actors in selected_actors.items():
        (output_root / window_name).mkdir(parents=True, exist_ok=True)
        for index, actor_id in enumerate(actors):
            rows = connection.execute(
                """
                SELECT row_blob, content_slot
                FROM selected_rows
                WHERE window_name = ? AND actor_id = ?
                ORDER BY timestamp, event_order, row_sequence
                LIMIT ?
                """,
                (window_name, actor_id, maximum_events),
            )
            output_path = output_root / window_name / f"trace_{index:06d}.jsonl"
            with output_path.open("w", encoding="utf-8") as handle:
                for epoch, (blob, content_slot) in enumerate(rows):
                    row = json.loads(zlib.decompress(blob).decode("utf-8"))
                    row["epoch"] = epoch
                    handle.write(
                        json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                    )
                    stats[window_name]["events"] += 1
                    stats[window_name]["events_with_text"] += int(
                        bool(str(row.get("semantic_text") or "").strip())
                    )
                    stats[window_name]["eligible_content_slots"] += int(content_slot)
    return stats, provenance, raw_counts, selection_report


def _provenance_signature(provenance: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (
            item["window"],
            item["url"],
            item["compressed_sha256"],
            item["compressed_bytes_streamed"],
            item["events"],
            item["normalized_rows"],
        )
        for item in provenance
    ]


def collect(
    *,
    windows: dict[str, tuple[str, list[int]]],
    output_root: Path,
    minimum_events_per_trace: int,
    maximum_events_per_trace: int,
    target_traces_per_window: int,
    minimum_content_slots: dict[str, int],
    required_artifact_class: str,
    seed: int,
) -> dict[str, Any]:
    if output_root.exists() and any(output_root.iterdir()):
        raise ValueError(f"output root is not empty: {output_root}")
    if set(minimum_content_slots) != set(windows):
        raise ValueError("every window requires an explicit minimum content-slot count")
    output_root.mkdir(parents=True, exist_ok=True)
    staging_path = output_root / ".capacity_staging.sqlite3"
    connection = _connect(staging_path)
    try:
        provenance, raw_counts = _stream_identity_pass(
            connection,
            windows=windows,
            artifact_class=required_artifact_class,
        )
        two_window_development = set(windows) == {"codebook_train", "development"}
        exclusions = _build_exclusions(
            connection,
            symmetric_global_exclusion=not two_window_development,
        )
        _release_identity_tables(connection)
        eligibility_provenance, eligibility_raw_counts = _stream_clean_event_pass(
            connection,
            windows=windows,
            artifact_class=required_artifact_class,
        )
        if _provenance_signature(eligibility_provenance) != _provenance_signature(provenance):
            raise ValueError("GH Archive content changed between identity and eligibility passes")
        if eligibility_raw_counts != raw_counts:
            raise ValueError("GH Archive row counts changed between acquisition passes")
        rng = random.Random(seed)
        eligibility = {}
        candidate_actors: dict[str, list[str]] = {}
        eligibility_failures: dict[str, dict[str, int]] = {}
        for window_name in windows:
            eligible = _eligible_actors(
                connection,
                window_name=window_name,
                minimum_events=minimum_events_per_trace,
                maximum_events=maximum_events_per_trace,
                minimum_slots=int(minimum_content_slots[window_name]),
            )
            eligibility[window_name] = len(eligible)
            rng.shuffle(eligible)
            candidate_limit = target_traces_per_window * (
                5 if window_name == "codebook_train" else 3
            )
            candidates = eligible[:candidate_limit]
            if len(candidates) < target_traces_per_window:
                eligibility_failures[window_name] = {
                    "eligible_identity_clean_actors": len(candidates),
                    "required": target_traces_per_window,
                }
            candidate_actors[window_name] = candidates
        acquisition_checkpoint = {
            "schema_version": 1,
            "status": "failed_eligibility" if eligibility_failures else "eligibility_passed",
            "evidence_stage": (
                "fit_development_only"
                if "evaluation" not in windows
                else "fit_development_evaluation"
            ),
            "final_partition_acquired": "evaluation" in windows,
            "raw_archives_persisted": False,
            "windows": {
                name: {"date": date, "hours_utc": hours}
                for name, (date, hours) in windows.items()
            },
            "selection": {
                "target_traces_per_window": target_traces_per_window,
                "seed": seed,
                **exclusions,
            },
            "raw_counts": raw_counts,
            "eligible_identity_clean_actors": eligibility,
            "eligibility_failures": eligibility_failures,
            "archives": provenance,
        }
        _write_json_atomic(
            output_root / "acquisition_checkpoint.json", acquisition_checkpoint
        )
        print(
            "LIVE_PROGRESS "
            + json.dumps(
                {
                    "schema_version": 1,
                    "phase": "eligibility_summary",
                    "status": acquisition_checkpoint["status"],
                    "eligible_identity_clean_actors": eligibility,
                    "eligibility_failures": eligibility_failures,
                },
                sort_keys=True,
            ),
            flush=True,
        )
        if eligibility_failures:
            details = "; ".join(
                f"{name} has {values['eligible_identity_clean_actors']} eligible "
                f"identity-clean actors; requires {values['required']}"
                for name, values in sorted(eligibility_failures.items())
            )
            raise ValueError(details)
        try:
            written, writing_provenance, writing_raw_counts, text_selection = (
                _write_selected_pass(
                    connection,
                    windows=windows,
                    output_root=output_root,
                    candidate_actors=candidate_actors,
                    maximum_events=maximum_events_per_trace,
                    artifact_class=required_artifact_class,
                    target_traces=target_traces_per_window,
                    selection_seed=seed,
                )
            )
        except Exception as exc:
            acquisition_checkpoint.update(
                {
                    "status": "failed_selected_trace_construction",
                    "failure_type": type(exc).__name__,
                    "failure_message": str(exc),
                }
            )
            _write_json_atomic(
                output_root / "acquisition_checkpoint.json", acquisition_checkpoint
            )
            print(
                "LIVE_PROGRESS "
                + json.dumps(
                    {
                        "schema_version": 1,
                        "phase": "selected_trace_construction",
                        "status": acquisition_checkpoint["status"],
                        "failure_type": type(exc).__name__,
                        "failure_message": str(exc),
                    },
                    sort_keys=True,
                ),
                flush=True,
            )
            raise
        if _provenance_signature(writing_provenance) != _provenance_signature(provenance):
            raise ValueError("GH Archive content changed between identity and writing passes")
        if writing_raw_counts != raw_counts:
            raise ValueError("GH Archive row counts changed during selected-trace writing")
        manifest = {
            "schema_version": 2,
            "source": "GH Archive public GitHub event stream",
            "source_url": "https://www.gharchive.org/",
            "evidence_stage": (
                "fit_development_only"
                if "evaluation" not in windows
                else "fit_development_evaluation"
            ),
            "final_partition_acquired": "evaluation" in windows,
            "raw_archives_persisted": False,
            "staging_database_persisted": False,
            "pseudonymization": "domain-separated SHA-256 of public numeric actor/repository IDs",
            "collection_algorithm": "disk_bounded_three_pass_sqlite_metadata_selection",
            "acquisition_passes": {
                "identity_repository": "verified",
                "ordered_slot_eligibility": "verified_against_identity_pass",
                "selected_trace_writing": "verified_against_identity_pass",
            },
            "windows": {
                name: {"date": date, "hours_utc": hours}
                for name, (date, hours) in windows.items()
            },
            "selection": {
                "minimum_events_per_trace": minimum_events_per_trace,
                "maximum_events_per_trace": maximum_events_per_trace,
                "target_traces_per_window": target_traces_per_window,
                "minimum_content_slots": dict(sorted(minimum_content_slots.items())),
                "required_artifact_class": required_artifact_class,
                "seed": seed,
                **exclusions,
            },
            "raw_counts": raw_counts,
            "eligible_identity_clean_actors": eligibility,
            "outcome_blind_text_selection": text_selection,
            "written": written,
            "archives": provenance,
        }
        _write_json_atomic(
            output_root / "corpus_collection_manifest.json", manifest
        )
        return manifest
    finally:
        connection.close()
        staging_path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--window", action="append", type=_parse_window, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--minimum-events-per-trace", type=int, default=2)
    parser.add_argument("--maximum-events-per-trace", type=int, default=300)
    parser.add_argument("--target-traces-per-window", type=int, default=400)
    parser.add_argument(
        "--minimum-content-slots",
        action="append",
        type=_parse_window_minimum,
        required=True,
    )
    parser.add_argument("--required-artifact-class", required=True)
    parser.add_argument("--seed", type=int, default=20260810)
    args = parser.parse_args()
    windows = dict(args.window)
    if set(windows) not in (
        {"codebook_train", "development"},
        {"codebook_train", "development", "evaluation"},
    ):
        parser.error(
            "windows must be codebook_train and development, with optional evaluation"
        )
    result = collect(
        windows=windows,
        output_root=args.output_root,
        minimum_events_per_trace=args.minimum_events_per_trace,
        maximum_events_per_trace=args.maximum_events_per_trace,
        target_traces_per_window=args.target_traces_per_window,
        minimum_content_slots=dict(args.minimum_content_slots),
        required_artifact_class=args.required_artifact_class,
        seed=args.seed,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
