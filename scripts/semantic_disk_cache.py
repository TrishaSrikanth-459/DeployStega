#!/usr/bin/env python3
"""Persistent, model-revision-scoped cache for fixed semantic transforms.

The cache contains only deterministic feature transforms.  It never stores a
fit statistic, split assignment, label, classifier, or evaluation outcome.
That makes it safe to build in independent shards and reuse across detector
seeds without leaking held-out labels into model fitting.
"""

from __future__ import annotations

import argparse
import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import numpy as np


SCHEMA_VERSION = 1


@dataclass(frozen=True)
class SemanticCacheRecord:
    ppl: float | None = None
    ntok: int | None = None
    kl: float | None = None
    embedding: np.ndarray | None = None


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SemanticDiskCache:
    """SQLite-backed cache with explicit namespace and content hashing."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path)
        # Keep every checkpoint in one portable file.  Independent GitHub
        # Actions shards never write the same database concurrently.
        self.connection.execute("PRAGMA journal_mode=DELETE")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS semantic_cache (
                namespace TEXT NOT NULL,
                text_sha256 TEXT NOT NULL,
                ppl REAL,
                ntok INTEGER,
                kl REAL,
                embedding BLOB,
                embedding_dim INTEGER,
                PRIMARY KEY (namespace, text_sha256)
            );
            """
        )
        existing = self.connection.execute(
            "SELECT value FROM metadata WHERE key = 'schema_version'"
        ).fetchone()
        if existing is not None and int(existing[0]) != SCHEMA_VERSION:
            raise ValueError(
                f"semantic cache schema {existing[0]} is not supported; expected {SCHEMA_VERSION}"
            )
        self.connection.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.commit()
        self.connection.close()

    def __enter__(self) -> "SemanticDiskCache":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def load_many(
        self,
        namespace: str,
        texts: Sequence[str],
    ) -> dict[str, SemanticCacheRecord]:
        digest_to_text = {text_digest(text): text for text in texts}
        if not digest_to_text:
            return {}
        output: dict[str, SemanticCacheRecord] = {}
        digests = sorted(digest_to_text)
        for start in range(0, len(digests), 500):
            batch = digests[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = self.connection.execute(
                "SELECT text_sha256, ppl, ntok, kl, embedding, embedding_dim "
                f"FROM semantic_cache WHERE namespace = ? AND text_sha256 IN ({placeholders})",
                (namespace, *batch),
            ).fetchall()
            for digest, ppl, ntok, kl, embedding_blob, embedding_dim in rows:
                embedding = None
                if embedding_blob is not None:
                    embedding = np.frombuffer(embedding_blob, dtype=np.float32).copy()
                    if embedding_dim is None or len(embedding) != int(embedding_dim):
                        raise ValueError(f"invalid cached embedding dimension for {digest}")
                output[digest_to_text[digest]] = SemanticCacheRecord(
                    ppl=float(ppl) if ppl is not None else None,
                    ntok=int(ntok) if ntok is not None else None,
                    kl=float(kl) if kl is not None else None,
                    embedding=embedding,
                )
        return output

    def upsert_many(
        self,
        namespace: str,
        records: Mapping[str, SemanticCacheRecord],
    ) -> None:
        rows = []
        for text, record in records.items():
            embedding = record.embedding
            embedding_array = (
                np.asarray(embedding, dtype=np.float32).reshape(-1)
                if embedding is not None
                else None
            )
            rows.append(
                (
                    namespace,
                    text_digest(text),
                    record.ppl,
                    record.ntok,
                    record.kl,
                    embedding_array.tobytes() if embedding_array is not None else None,
                    len(embedding_array) if embedding_array is not None else None,
                )
            )
        if not rows:
            return
        self.connection.executemany(
            """
            INSERT INTO semantic_cache(
                namespace, text_sha256, ppl, ntok, kl, embedding, embedding_dim
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(namespace, text_sha256) DO UPDATE SET
                ppl = COALESCE(excluded.ppl, semantic_cache.ppl),
                ntok = COALESCE(excluded.ntok, semantic_cache.ntok),
                kl = COALESCE(excluded.kl, semantic_cache.kl),
                embedding = COALESCE(excluded.embedding, semantic_cache.embedding),
                embedding_dim = COALESCE(excluded.embedding_dim, semantic_cache.embedding_dim)
            """,
            rows,
        )
        self.connection.commit()

    def row_count(self) -> int:
        return int(self.connection.execute("SELECT COUNT(*) FROM semantic_cache").fetchone()[0])


def merge_caches(inputs: Iterable[Path], output: Path) -> int:
    input_paths = [path.resolve() for path in inputs]
    output_resolved = output.resolve()
    if output_resolved in input_paths:
        raise ValueError("merge output must not also be an input")
    if output.exists():
        raise FileExistsError(f"refusing to overwrite semantic cache: {output}")
    with SemanticDiskCache(output) as destination:
        for input_path in input_paths:
            with SemanticDiskCache(input_path) as source:
                cursor = source.connection.execute(
                    "SELECT namespace, text_sha256, ppl, ntok, kl, embedding, embedding_dim "
                    "FROM semantic_cache"
                )
                destination.connection.executemany(
                    """
                    INSERT INTO semantic_cache(
                        namespace, text_sha256, ppl, ntok, kl, embedding, embedding_dim
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(namespace, text_sha256) DO UPDATE SET
                        ppl = COALESCE(excluded.ppl, semantic_cache.ppl),
                        ntok = COALESCE(excluded.ntok, semantic_cache.ntok),
                        kl = COALESCE(excluded.kl, semantic_cache.kl),
                        embedding = COALESCE(excluded.embedding, semantic_cache.embedding),
                        embedding_dim = COALESCE(excluded.embedding_dim, semantic_cache.embedding_dim)
                    """,
                    cursor,
                )
                destination.connection.commit()
        return destination.row_count()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    merge = subparsers.add_parser("merge")
    merge.add_argument("--input", type=Path, action="append", required=True)
    merge.add_argument("--output", type=Path, required=True)
    count = subparsers.add_parser("count")
    count.add_argument("--cache", type=Path, required=True)
    args = parser.parse_args()

    if args.command == "merge":
        print(merge_caches(args.input, args.output))
    else:
        with SemanticDiskCache(args.cache) as cache:
            print(cache.row_count())


if __name__ == "__main__":
    main()
