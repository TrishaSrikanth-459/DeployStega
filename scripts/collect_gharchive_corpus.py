#!/usr/bin/env python3
"""Stream public GH Archive hours into provenance-bound benign trace shards.

Raw hourly archives are decompressed directly from HTTPS and are never written
to disk. Actor and repository IDs are pseudonymized with domain-separated
SHA-256 identifiers; public artifact URLs and public text remain because they
are necessary to reproduce the platform-trace experiment.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import io
import json
import random
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping


CONTENT_WRITE_ACTIONS = frozenset({"edit", "create", "comment", "review"})


class HashingReader(io.RawIOBase):
    def __init__(self, source):
        self.source = source
        self.digest = hashlib.sha256()
        self.bytes_read = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        block = self.source.read(size)
        if block:
            self.digest.update(block)
            self.bytes_read += len(block)
        return block

    def readinto(self, target) -> int:
        block = self.read(len(target))
        target[: len(block)] = block
        return len(block)


def _pseudo(domain: str, value: Any) -> str:
    return hashlib.sha256(f"deploystega-gharchive-v1:{domain}:{value}".encode("utf-8")).hexdigest()


def _timestamp(value: str) -> float:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _first_text(*values: Any) -> str:
    for value in values:
        if value is not None and str(value).strip():
            return " ".join(str(value).replace("\x00", "").split())[:12000]
    return ""


def _repo(event: dict[str, Any]) -> tuple[str, str]:
    repo = event.get("repo") or {}
    return str(repo.get("id") or ""), str(repo.get("name") or "")


def _base_event(
    event: dict[str, Any],
    *,
    artifact_class: str,
    action_type: str,
    artifact_id: Any,
    url: str,
    text: str,
    source_event_type: str,
) -> dict[str, Any] | None:
    actor = event.get("actor") or {}
    actor_id = actor.get("id")
    login = str(actor.get("login") or "")
    repo_id, repo_name = _repo(event)
    created_at = str(event.get("created_at") or "")
    if not actor_id or not repo_id or not created_at or login.casefold().endswith("[bot]"):
        return None
    identifier = [
        _pseudo("repository", repo_id),
        artifact_class,
        str(artifact_id or event.get("id") or ""),
    ]
    return {
        "role": "user",
        "user_key": _pseudo("actor", actor_id),
        "actor_id": _pseudo("actor", actor_id),
        "repository_id": _pseudo("repository", repo_id),
        "epoch": 0,
        "artifact_class": artifact_class,
        "identifier": identifier,
        "url": url or (f"https://github.com/{repo_name}" if repo_name else ""),
        "timestamp": _timestamp(created_at),
        "action_type": action_type,
        "semantic_text": text,
        "semantic_content_type": f"{artifact_class}:{action_type}",
        "source_event_type": source_event_type,
        "source_event_id_sha256": _pseudo("event", event.get("id") or ""),
        "source_public": bool(event.get("public", True)),
    }


def normalize_event(event: dict[str, Any]) -> list[dict[str, Any]]:
    event_type = str(event.get("type") or "")
    payload = event.get("payload") or {}
    rows: list[dict[str, Any]] = []

    if event_type == "IssuesEvent":
        issue = payload.get("issue") or {}
        action = "create" if payload.get("action") == "opened" else "edit"
        row = _base_event(
            event,
            artifact_class="Issue",
            action_type=action,
            artifact_id=issue.get("number") or issue.get("id"),
            url=str(issue.get("html_url") or ""),
            text=_first_text(issue.get("body"), issue.get("title")),
            source_event_type=event_type,
        )
        if row:
            rows.append(row)
    elif event_type == "IssueCommentEvent":
        issue = payload.get("issue") or {}
        comment = payload.get("comment") or {}
        row = _base_event(
            event,
            artifact_class="IssueComment",
            action_type="comment",
            artifact_id=comment.get("id") or issue.get("number"),
            url=str(comment.get("html_url") or issue.get("html_url") or ""),
            text=_first_text(comment.get("body")),
            source_event_type=event_type,
        )
        if row:
            rows.append(row)
    elif event_type == "PullRequestEvent":
        pull = payload.get("pull_request") or {}
        action = "create" if payload.get("action") == "opened" else "edit"
        row = _base_event(
            event,
            artifact_class="PullRequest",
            action_type=action,
            artifact_id=pull.get("number") or payload.get("number") or pull.get("id"),
            url=str(pull.get("html_url") or ""),
            text=_first_text(pull.get("body"), pull.get("title")),
            source_event_type=event_type,
        )
        if row:
            rows.append(row)
    elif event_type == "PullRequestReviewEvent":
        review = payload.get("review") or {}
        pull = payload.get("pull_request") or {}
        row = _base_event(
            event,
            artifact_class="PullRequestReview",
            action_type="review",
            artifact_id=review.get("id") or pull.get("number"),
            url=str(review.get("html_url") or pull.get("html_url") or ""),
            text=_first_text(review.get("body")),
            source_event_type=event_type,
        )
        if row:
            rows.append(row)
    elif event_type == "PullRequestReviewCommentEvent":
        comment = payload.get("comment") or {}
        row = _base_event(
            event,
            artifact_class="PullRequestComment",
            action_type="comment",
            artifact_id=comment.get("id"),
            url=str(comment.get("html_url") or ""),
            text=_first_text(comment.get("body")),
            source_event_type=event_type,
        )
        if row:
            rows.append(row)
    elif event_type == "CommitCommentEvent":
        comment = payload.get("comment") or {}
        row = _base_event(
            event,
            artifact_class="CommitComment",
            action_type="comment",
            artifact_id=comment.get("id") or comment.get("commit_id"),
            url=str(comment.get("html_url") or ""),
            text=_first_text(comment.get("body")),
            source_event_type=event_type,
        )
        if row:
            rows.append(row)
    elif event_type == "PushEvent":
        repo_id, repo_name = _repo(event)
        for index, commit in enumerate(payload.get("commits") or []):
            sha = str(commit.get("sha") or f"{event.get('id')}:{index}")
            row = _base_event(
                event,
                artifact_class="Commit",
                action_type="create",
                artifact_id=sha,
                url=f"https://github.com/{repo_name}/commit/{sha}" if repo_name else "",
                text=_first_text(commit.get("message")),
                source_event_type=event_type,
            )
            if row:
                rows.append(row)
    else:
        action = str(payload.get("action") or "view").lower()
        row = _base_event(
            event,
            artifact_class=event_type.removesuffix("Event") or "Repository",
            action_type=action if action in {"create", "edit", "comment", "review", "view"} else "view",
            artifact_id=event.get("id"),
            url="",
            text="",
            source_event_type=event_type,
        )
        if row:
            rows.append(row)
    return rows


def content_slot_count(
    rows: Iterable[Mapping[str, Any]],
    *,
    artifact_class: str | None = None,
) -> int:
    """Count real, text-bearing write events eligible for a selection slot."""

    return sum(
        1
        for row in rows
        if str(row.get("action_type") or row.get("action") or "").lower()
        in CONTENT_WRITE_ACTIONS
        and bool(str(row.get("semantic_text") or "").strip())
        and (
            artifact_class is None
            or str(row.get("artifact_class") or row.get("artifactClass") or "")
            == artifact_class
        )
    )


def _iter_hour(date: str, hour: int) -> tuple[Iterable[dict[str, Any]], dict[str, Any]]:
    url = f"https://data.gharchive.org/{date}-{hour}.json.gz"
    request = urllib.request.Request(url, headers={"User-Agent": "DeployStega-research/1"})
    response = urllib.request.urlopen(request, timeout=120)
    hashing = HashingReader(response)
    buffered = io.BufferedReader(hashing)
    compressed = gzip.GzipFile(fileobj=buffered)

    def generate():
        try:
            for raw in compressed:
                if raw.strip():
                    value = json.loads(raw)
                    if isinstance(value, dict):
                        yield value
        finally:
            compressed.close()
            response.close()

    provenance = {
        "url": url,
        "etag": response.headers.get("ETag"),
        "last_modified": response.headers.get("Last-Modified"),
        "content_length": response.headers.get("Content-Length"),
        "_hashing_reader": hashing,
    }
    return generate(), provenance


def collect(
    *,
    windows: dict[str, tuple[str, list[int]]],
    output_root: Path,
    minimum_events_per_trace: int,
    maximum_events_per_trace: int,
    target_traces_per_window: int,
    seed: int,
    minimum_content_slots: Mapping[str, int] | None = None,
    required_artifact_class: str | None = None,
) -> dict[str, Any]:
    if output_root.exists() and any(output_root.iterdir()):
        raise ValueError(f"output root is not empty: {output_root}")
    by_window: dict[str, dict[str, list[dict[str, Any]]]] = {}
    provenance: list[dict[str, Any]] = []
    raw_counts = Counter()
    for window_name, (date, hours) in windows.items():
        traces: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for hour in hours:
            events, source = _iter_hour(date, hour)
            source_events = source_rows = 0
            for event in events:
                source_events += 1
                for row in normalize_event(event):
                    source_rows += 1
                    traces[row["actor_id"]].append(row)
            hashing = source.pop("_hashing_reader")
            source.update({
                "compressed_sha256": hashing.digest.hexdigest(),
                "compressed_bytes_streamed": hashing.bytes_read,
                "events": source_events,
                "normalized_rows": source_rows,
                "window": window_name,
            })
            provenance.append(source)
            raw_counts[f"{window_name}.events"] += source_events
            raw_counts[f"{window_name}.normalized_rows"] += source_rows
        by_window[window_name] = traces

    actors_by_window = {name: set(traces) for name, traces in by_window.items()}
    cross_actors = set()
    for name, actors in actors_by_window.items():
        for other_name, other in actors_by_window.items():
            if name < other_name:
                cross_actors.update(actors & other)
    repositories_by_window: dict[str, set[str]] = {}
    for name, traces in by_window.items():
        repositories_by_window[name] = {
            row["repository_id"] for rows in traces.values() for row in rows
        }
    cross_repositories = set()
    for name, repositories in repositories_by_window.items():
        for other_name, other in repositories_by_window.items():
            if name < other_name:
                cross_repositories.update(repositories & other)

    minimum_content_slots = dict(minimum_content_slots or {})
    unknown_slot_windows = set(minimum_content_slots) - set(windows)
    if unknown_slot_windows:
        raise ValueError(
            f"minimum content slots refer to unknown windows: {sorted(unknown_slot_windows)}"
        )
    if any(value < 0 for value in minimum_content_slots.values()):
        raise ValueError("minimum content slots must be non-negative")

    rng = random.Random(seed)
    written: dict[str, Any] = {}
    output_root.mkdir(parents=True, exist_ok=True)
    for window_name, traces in by_window.items():
        eligible = []
        for actor, rows in traces.items():
            if actor in cross_actors:
                continue
            if any(row["repository_id"] in cross_repositories for row in rows):
                continue
            rows.sort(key=lambda row: (float(row["timestamp"]), row["source_event_id_sha256"]))
            if len(rows) < minimum_events_per_trace:
                continue
            bounded_rows = rows[:maximum_events_per_trace]
            required_slots = int(minimum_content_slots.get(window_name, 0))
            if content_slot_count(
                bounded_rows,
                artifact_class=required_artifact_class,
            ) < required_slots:
                continue
            eligible.append((actor, bounded_rows))
        rng.shuffle(eligible)
        eligible = eligible[:target_traces_per_window]
        window_dir = output_root / window_name
        window_dir.mkdir(parents=True, exist_ok=True)
        event_count = 0
        text_count = 0
        for index, (_actor, rows) in enumerate(eligible):
            for epoch, row in enumerate(rows):
                row["epoch"] = epoch
            path = window_dir / f"trace_{index:06d}.jsonl"
            with path.open("w", encoding="utf-8") as handle:
                for row in rows:
                    handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            event_count += len(rows)
            text_count += sum(bool(row["semantic_text"]) for row in rows)
        written[window_name] = {
            "traces": len(eligible),
            "events": event_count,
            "events_with_text": text_count,
        }

    manifest = {
        "schema_version": 1,
        "source": "GH Archive public GitHub event stream",
        "source_url": "https://www.gharchive.org/",
        "raw_archives_persisted": False,
        "pseudonymization": "domain-separated SHA-256 of public numeric actor/repository IDs",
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
            "cross_window_actors_excluded": len(cross_actors),
            "cross_window_repositories_excluded": len(cross_repositories),
            "seed": seed,
        },
        "raw_counts": dict(raw_counts),
        "written": written,
        "archives": provenance,
    }
    (output_root / "corpus_collection_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def _parse_window(value: str) -> tuple[str, tuple[str, list[int]]]:
    try:
        name, date, raw_hours = value.split("=", 2)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("window must be NAME=YYYY-MM-DD=HOUR[,HOUR...]") from exc
    hours = [int(hour) for hour in raw_hours.split(",") if hour.strip()]
    if not name or not hours or any(hour < 0 or hour > 23 for hour in hours):
        raise argparse.ArgumentTypeError("window name and UTC hours are required")
    dt.date.fromisoformat(date)
    return name, (date, hours)


def _parse_window_minimum(value: str) -> tuple[str, int]:
    try:
        name, raw_minimum = value.split("=", 1)
        minimum = int(raw_minimum)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "minimum content slots must be NAME=NON_NEGATIVE_INTEGER"
        ) from exc
    if not name or minimum < 0:
        raise argparse.ArgumentTypeError(
            "minimum content slots must be NAME=NON_NEGATIVE_INTEGER"
        )
    return name, minimum


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--window", action="append", type=_parse_window, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--minimum-events-per-trace", type=int, default=3)
    parser.add_argument("--maximum-events-per-trace", type=int, default=200)
    parser.add_argument("--target-traces-per-window", type=int, default=300)
    parser.add_argument(
        "--minimum-content-slots",
        action="append",
        type=_parse_window_minimum,
        default=[],
        help=(
            "per-window minimum real text-bearing write events, expressed as "
            "NAME=COUNT; useful for capacity-carrier acquisition"
        ),
    )
    parser.add_argument(
        "--required-artifact-class",
        help="when set, minimum-content-slots counts only this artifact class",
    )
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
        seed=args.seed,
        minimum_content_slots=dict(args.minimum_content_slots),
        required_artifact_class=args.required_artifact_class,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
