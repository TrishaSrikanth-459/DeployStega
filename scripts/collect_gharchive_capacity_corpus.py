#!/usr/bin/env python3
"""Disk-bounded GH Archive acquisition for high-capacity carrier traces.

The general corpus collector keeps an in-memory actor map and is appropriate
for bounded hours.  This capacity collector instead stages normalized rows in
a temporary SQLite database, computes cross-window exclusions and eligibility
there, writes only the selected traces, and deletes the staging database.  Raw
GH Archive files are hashed while streaming and are never persisted.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sqlite3
import zlib
from pathlib import Path
from typing import Any

try:
    from scripts.collect_gharchive_corpus import (
        _iter_hour,
        _parse_window,
        _parse_window_minimum,
        content_slot_count,
        normalize_event,
    )
except ImportError:  # pragma: no cover - direct script execution
    from collect_gharchive_corpus import (
        _iter_hour,
        _parse_window,
        _parse_window_minimum,
        content_slot_count,
        normalize_event,
    )


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=OFF")
    connection.execute("PRAGMA synchronous=OFF")
    connection.execute("PRAGMA temp_store=FILE")
    connection.execute("PRAGMA cache_size=-131072")
    connection.execute(
        """
        CREATE TABLE events (
            window_name TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            repository_id TEXT NOT NULL,
            timestamp REAL NOT NULL,
            event_order TEXT NOT NULL,
            content_slot INTEGER NOT NULL,
            row_blob BLOB NOT NULL
        )
        """
    )
    return connection


def _compressed_row(row: dict[str, Any]) -> bytes:
    return zlib.compress(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        level=1,
    )


def _flush(connection: sqlite3.Connection, rows: list[tuple[Any, ...]]) -> None:
    if not rows:
        return
    connection.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    connection.commit()
    rows.clear()


def _stream_windows(
    connection: sqlite3.Connection,
    *,
    windows: dict[str, tuple[str, list[int]]],
    artifact_class: str,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    provenance: list[dict[str, Any]] = []
    raw_counts: dict[str, int] = {}
    batch: list[tuple[Any, ...]] = []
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
                            float(row["timestamp"]),
                            str(row["source_event_id_sha256"]),
                            int(content_slot_count([row], artifact_class=artifact_class) == 1),
                            _compressed_row(row),
                        )
                    )
                    if len(batch) >= 10000:
                        _flush(connection, batch)
            _flush(connection, batch)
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
            window_events += source_events
            window_rows += source_rows
        raw_counts[f"{window_name}.events"] = window_events
        raw_counts[f"{window_name}.normalized_rows"] = window_rows
    return provenance, raw_counts


def _build_exclusions(connection: sqlite3.Connection) -> dict[str, int]:
    connection.executescript(
        """
        CREATE INDEX events_actor_window ON events(actor_id, window_name);
        CREATE INDEX events_repository_window ON events(repository_id, window_name);
        CREATE INDEX events_window_actor_time ON events(window_name, actor_id, timestamp, event_order);

        CREATE TABLE cross_actor AS
        SELECT actor_id
        FROM events
        GROUP BY actor_id
        HAVING COUNT(DISTINCT window_name) > 1;
        CREATE UNIQUE INDEX cross_actor_id ON cross_actor(actor_id);

        CREATE TABLE cross_repository AS
        SELECT repository_id
        FROM events
        GROUP BY repository_id
        HAVING COUNT(DISTINCT window_name) > 1;
        CREATE UNIQUE INDEX cross_repository_id ON cross_repository(repository_id);

        CREATE TABLE excluded_actor AS
        SELECT actor_id FROM cross_actor
        UNION
        SELECT DISTINCT events.actor_id
        FROM events
        INNER JOIN cross_repository USING (repository_id);
        CREATE UNIQUE INDEX excluded_actor_id ON excluded_actor(actor_id);
        """
    )
    connection.commit()
    return {
        "cross_window_actors": int(connection.execute("SELECT COUNT(*) FROM cross_actor").fetchone()[0]),
        "cross_window_repositories": int(
            connection.execute("SELECT COUNT(*) FROM cross_repository").fetchone()[0]
        ),
        "actors_excluded_for_identity_or_repository_overlap": int(
            connection.execute("SELECT COUNT(*) FROM excluded_actor").fetchone()[0]
        ),
    }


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
                    ORDER BY timestamp, event_order
                ) AS row_number
            FROM events
            WHERE window_name = ?
              AND actor_id NOT IN (SELECT actor_id FROM excluded_actor)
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


def _write_selected(
    connection: sqlite3.Connection,
    *,
    output_root: Path,
    window_name: str,
    actors: list[str],
    maximum_events: int,
) -> dict[str, int]:
    window_dir = output_root / window_name
    window_dir.mkdir(parents=True, exist_ok=True)
    total_events = 0
    total_text = 0
    total_slots = 0
    for index, actor_id in enumerate(actors):
        rows = connection.execute(
            """
            SELECT row_blob, content_slot
            FROM events
            WHERE window_name = ? AND actor_id = ?
            ORDER BY timestamp, event_order
            LIMIT ?
            """,
            (window_name, actor_id, maximum_events),
        )
        output_path = window_dir / f"trace_{index:06d}.jsonl"
        with output_path.open("w", encoding="utf-8") as handle:
            for epoch, (blob, content_slot) in enumerate(rows):
                row = json.loads(zlib.decompress(blob).decode("utf-8"))
                row["epoch"] = epoch
                handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                total_events += 1
                total_text += int(bool(str(row.get("semantic_text") or "").strip()))
                total_slots += int(content_slot)
    return {
        "traces": len(actors),
        "events": total_events,
        "events_with_text": total_text,
        "eligible_content_slots": total_slots,
    }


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
        provenance, raw_counts = _stream_windows(
            connection,
            windows=windows,
            artifact_class=required_artifact_class,
        )
        exclusions = _build_exclusions(connection)
        rng = random.Random(seed)
        written = {}
        eligibility = {}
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
            selected = eligible[:target_traces_per_window]
            if len(selected) < target_traces_per_window:
                raise ValueError(
                    f"{window_name} has {len(selected)} eligible identity-clean actors; "
                    f"requires {target_traces_per_window}"
                )
            written[window_name] = _write_selected(
                connection,
                output_root=output_root,
                window_name=window_name,
                actors=selected,
                maximum_events=maximum_events_per_trace,
            )
        manifest = {
            "schema_version": 2,
            "source": "GH Archive public GitHub event stream",
            "source_url": "https://www.gharchive.org/",
            "raw_archives_persisted": False,
            "staging_database_persisted": False,
            "pseudonymization": "domain-separated SHA-256 of public numeric actor/repository IDs",
            "collection_algorithm": "disk_bounded_single_pass_sqlite_selection",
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
            "written": written,
            "archives": provenance,
        }
        (output_root / "corpus_collection_manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n",
            encoding="utf-8",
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
    parser.add_argument("--target-traces-per-window", type=int, default=600)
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
    if set(windows) != {"codebook_train", "development", "evaluation"}:
        parser.error("exactly codebook_train, development, and evaluation are required")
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
