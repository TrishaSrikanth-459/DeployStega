#!/usr/bin/env python3
"""Generate sender traces for the operational selection protocol.

Generation and decoding are intentionally separate commands.  This script
never instantiates a decoder and never reports a decode success rate.  It
writes:

* sender traces containing no payload/debug labels;
* receiver-allowed session manifests containing public slot state only; and
* a sender-private expectation file containing payload hashes for later scoring.

The codebook directory and carrier directory must be disjoint outputs of the
research split builder.  The channel key is read from an environment variable,
not accepted on the command line or written to an artifact.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import random
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from routing.semantic.selection_encoder import (  # noqa: E402
    PROTOCOL_VERSION,
    PAYLOAD_ACTION_TYPES,
    PublicSlotContext,
    SelectionCapacityError,
    SelectionEncoder,
    SelectionProtocolError,
    SelectionSession,
    codebook_manifest_id,
    event_text,
    load_codebooks_from_traces,
    set_event_text,
    write_session_manifest,
)
from runtime_env import apply_memory_limit, load_env_file  # noqa: E402
from validate_research_splits import validate_split_root  # noqa: E402

load_env_file(PROJECT_ROOT)
apply_memory_limit()


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SelectionProtocolError(f"invalid JSON in {path}:{line_number}: {exc}") from exc
            if not isinstance(value, dict):
                raise SelectionProtocolError(f"expected object in {path}:{line_number}")
            rows.append(value)
    return rows


def _write_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def _payload_slots(
    rows: Sequence[Mapping[str, Any]],
    *,
    artifact_class: str,
    payload_actions: frozenset[str],
) -> Tuple[List[int], List[PublicSlotContext]]:
    indices: List[int] = []
    contexts: List[PublicSlotContext] = []
    for row_index, row in enumerate(rows):
        event_class = str(row.get("artifact_class") or row.get("artifactClass") or "")
        action = str(row.get("action_type") or row.get("action") or "").lower()
        if event_class != artifact_class or action not in payload_actions or not event_text(row):
            continue
        context = PublicSlotContext.from_event(row, sequence=len(contexts))
        if context.artifact_class != artifact_class:
            raise SelectionProtocolError("slot context changed artifact class during canonicalization")
        indices.append(row_index)
        contexts.append(context)
    return indices, contexts


def _load_templates(
    carrier_dir: Path,
    *,
    artifact_class: str,
    payload_actions: frozenset[str],
) -> List[Tuple[Path, List[Dict[str, Any]], List[int], List[PublicSlotContext]]]:
    templates: List[Tuple[Path, List[Dict[str, Any]], List[int], List[PublicSlotContext]]] = []
    for path in sorted(carrier_dir.glob("*.jsonl")):
        rows = _load_jsonl(path)
        indices, contexts = _payload_slots(
            rows,
            artifact_class=artifact_class,
            payload_actions=payload_actions,
        )
        if contexts:
            templates.append((path, rows, indices, contexts))
    return templates


def _load_secrets(secrets_dir: Path, *, max_secret_bytes: int) -> List[Tuple[str, str]]:
    secrets: List[Tuple[str, str]] = []
    for path in sorted(secrets_dir.glob("*.txt")):
        text = path.read_text(encoding="utf-8", errors="strict").strip()
        if not text:
            continue
        if len(text.encode("utf-8")) <= max_secret_bytes:
            secrets.append((path.stem.removeprefix("secret_"), text))
    return secrets


def _prepare_output(output_dir: Path, *, overwrite: bool) -> None:
    if output_dir.exists() and any(output_dir.iterdir()):
        if not overwrite:
            raise SelectionProtocolError(
                f"output directory is not empty: {output_dir}; pass --overwrite to replace it"
            )
        # Resolve and validate a narrow target before removing generated output.
        resolved = output_dir.resolve()
        if resolved == PROJECT_ROOT.resolve() or PROJECT_ROOT.resolve() not in resolved.parents:
            raise SelectionProtocolError(
                "refusing to overwrite an output directory outside the repository or the repository root"
            )
        shutil.rmtree(resolved)
    output_dir.mkdir(parents=True, exist_ok=True)


def _validate_split_report(
    report_path: Path | None,
    *,
    codebook_dir: Path,
    carrier_dir: Path,
    allow_unvalidated: bool,
) -> Dict[str, Any]:
    if report_path is None:
        if allow_unvalidated:
            return {"status": "unvalidated_diagnostic", "report": None}
        raise SelectionProtocolError(
            "a successful --split-validation-report is required; use "
            "--allow-unvalidated-splits only for tests and diagnostics"
        )
    value = json.loads(report_path.read_text(encoding="utf-8"))
    if value.get("status") != "valid":
        raise SelectionProtocolError(f"split validation report is not valid: {report_path}")
    split_root = Path(str(value["split_root"])).resolve()
    expected_codebook_dir = split_root / "codebook_train"
    allowed_carrier_dirs = {
        split_root / "development" / "carriers",
        split_root / "evaluation" / "carriers",
    }
    if codebook_dir.resolve() != expected_codebook_dir:
        raise SelectionProtocolError(
            f"codebook directory must be the validated codebook split: {expected_codebook_dir}"
        )
    if carrier_dir.resolve() not in allowed_carrier_dirs:
        raise SelectionProtocolError(
            "carrier directory must be a validated development/evaluation carrier split"
        )

    # A report can become stale after any split file changes. Re-run the
    # authoritative checks and require its immutable digests to agree.
    fresh = validate_split_root(split_root)
    for key in ("split_manifest_sha256", "codebook_pool_sha256"):
        if value.get(key) != fresh.get(key):
            raise SelectionProtocolError(
                f"split validation report is stale or inconsistent for {key}; rerun validation"
            )
    return {
        "status": "valid",
        "report": str(report_path.resolve()),
        "split_root": str(split_root),
        "split_manifest_sha256": fresh["split_manifest_sha256"],
        "codebook_pool_sha256": fresh["codebook_pool_sha256"],
    }


def generate_selection_traces(
    *,
    codebook_dir: Path,
    carrier_dir: Path,
    secrets_dir: Path,
    output_dir: Path,
    channel_key: str,
    channel_id: str,
    num_traces: int,
    seed: int,
    max_secret_bytes: int,
    artifact_class: str,
    min_body_chars: int,
    max_body_chars: int,
    retrieval_mode: str,
    hard_negative_candidates: int,
    overwrite: bool,
    split_validation_report: Path | None,
    allow_unvalidated_splits: bool,
    payload_actions: Sequence[str] = tuple(sorted(PAYLOAD_ACTION_TYPES)),
) -> Dict[str, Any]:
    if codebook_dir.resolve() == carrier_dir.resolve():
        raise SelectionProtocolError("codebook and carrier directories must be different splits")
    if num_traces < 1:
        raise SelectionProtocolError("num_traces must be positive")
    if max_secret_bytes < 1:
        raise SelectionProtocolError("max_secret_bytes must be positive")
    if min_body_chars < 1 or max_body_chars < min_body_chars:
        raise SelectionProtocolError("body length bounds must satisfy 1 <= minimum <= maximum")
    if retrieval_mode == "hard-negative" and (
        hard_negative_candidates < 2
        or hard_negative_candidates & (hard_negative_candidates - 1)
    ):
        raise SelectionProtocolError(
            "hard_negative_candidates must be a power of two greater than or equal to two"
        )
    allowed_payload_actions = frozenset(str(value).strip().lower() for value in payload_actions)
    if not allowed_payload_actions or not allowed_payload_actions <= PAYLOAD_ACTION_TYPES:
        raise SelectionProtocolError(
            f"payload_actions must be a non-empty subset of {sorted(PAYLOAD_ACTION_TYPES)}"
        )

    split_validation = _validate_split_report(
        split_validation_report,
        codebook_dir=codebook_dir,
        carrier_dir=carrier_dir,
        allow_unvalidated=allow_unvalidated_splits,
    )

    _prepare_output(output_dir, overwrite=overwrite)
    sender_dir = output_dir / "sender"
    manifest_dir = output_dir / "receiver_session_manifests"
    sender_dir.mkdir(parents=True, exist_ok=True)
    manifest_dir.mkdir(parents=True, exist_ok=True)

    codebooks = load_codebooks_from_traces(
        codebook_dir,
        artifact_classes=(artifact_class,),
        min_chars=min_body_chars,
        max_chars=max_body_chars,
        max_bodies_per_class=65536,
    )
    if artifact_class not in codebooks:
        raise SelectionProtocolError(f"no selection codebook available for {artifact_class}")
    if (
        retrieval_mode == "hard-negative"
        and codebooks[artifact_class].size < hard_negative_candidates
    ):
        raise SelectionProtocolError(
            f"{artifact_class} codebook has {codebooks[artifact_class].size} bodies but "
            f"hard-negative retrieval requires {hard_negative_candidates}"
        )
    encoder = SelectionEncoder(codebooks, channel_key=channel_key)
    manifest_id = codebook_manifest_id(codebooks)

    templates = _load_templates(
        carrier_dir,
        artifact_class=artifact_class,
        payload_actions=allowed_payload_actions,
    )
    if not templates:
        raise SelectionProtocolError(
            f"no carrier traces contain {artifact_class} payload slots with actions "
            f"{sorted(allowed_payload_actions)} under {carrier_dir}"
        )
    secrets = _load_secrets(secrets_dir, max_secret_bytes=max_secret_bytes)
    if not secrets:
        raise SelectionProtocolError(
            f"no non-empty secrets of at most {max_secret_bytes} bytes found under {secrets_dir}"
        )

    rng = random.Random(seed)
    rng.shuffle(secrets)
    generated = 0
    capacity_skips = 0
    trace_reports: List[Dict[str, Any]] = []
    private_expectations: List[Dict[str, Any]] = []

    for secret_id, secret_text in secrets:
        if generated >= num_traces:
            break
        opaque_message_id = hmac.new(
            channel_key.encode("utf-8"),
            (
                f"message-id|{channel_id}|{seed}|{secret_id}|".encode("utf-8")
                + secret_text.encode("utf-8")
            ),
            hashlib.sha256,
        ).hexdigest()[:32]
        session = SelectionSession(
            channel_id=channel_id,
            message_id=opaque_message_id,
            codebook_id=manifest_id,
            retrieval_mode=retrieval_mode,
            candidate_count=hard_negative_candidates,
        )

        chosen: Tuple[
            Path,
            List[Dict[str, Any]],
            List[int],
            List[PublicSlotContext],
            Any,
        ] | None = None
        for template_path, template_rows, indices, contexts in rng.sample(templates, len(templates)):
            try:
                encoding = encoder.encode(secret_text, contexts=contexts, session=session)
            except SelectionCapacityError:
                continue
            chosen = (template_path, template_rows, indices, contexts, encoding)
            break

        if chosen is None:
            capacity_skips += 1
            continue

        template_path, template_rows, indices, contexts, encoding = chosen
        used_contexts = contexts[: len(encoding.chunks)]
        used_indices = indices[: len(encoding.chunks)]
        rows = [dict(row) for row in template_rows]
        trace_id = f"trace_{generated:06d}"

        for event_index, row in enumerate(rows):
            row["role"] = "sender"
            row["user_key"] = trace_id
            row["source_trace_id"] = trace_id
            row.setdefault("epoch", event_index)

        for chunk, row_index, context in zip(encoding.chunks, used_indices, used_contexts):
            if chunk.artifact_class != context.artifact_class:
                raise SelectionProtocolError("encoder emitted a body for the wrong artifact class")
            row = rows[row_index]
            set_event_text(row, chunk.body)
            row["semantic_content_type"] = f"{context.artifact_class}:{context.action_type}"
            # No payload marker, encoder label, chunk number, or bit count is
            # written to an observer-visible trace.
            row.pop("semantic_label", None)
            row.pop("payload_chunk_index", None)
            row.pop("payload_bits", None)

        trace_name = f"{trace_id}.jsonl"
        manifest_name = f"{trace_id}.session.json"
        _write_jsonl(sender_dir / trace_name, rows)
        write_session_manifest(
            manifest_dir / manifest_name,
            session=session,
            contexts=used_contexts,
        )

        trace_reports.append(
            {
                "trace": trace_name,
                "receiver_session_manifest": manifest_name,
                "source_template": template_path.name,
                "payload_bytes": encoding.payload_bytes,
                "framed_bytes": encoding.frame_bytes,
                "payload_slots": len(encoding.chunks),
                "anchor_sources": sorted({context.anchor_source for context in used_contexts}),
            }
        )
        private_expectations.append(
            {
                "trace": trace_name,
                "message_id": opaque_message_id,
                "source_secret_id": secret_id,
                "payload_sha256": hashlib.sha256(secret_text.encode("utf-8")).hexdigest(),
                "payload_bytes": len(secret_text.encode("utf-8")),
            }
        )
        generated += 1

    summary = {
        "protocol": "deploystega-selection",
        "protocol_version": PROTOCOL_VERSION,
        "generator": "scripts/generate_selection_traces.py",
        "decode_performed": False,
        "receiver_evidence": "not collected by this command",
        "channel_id": channel_id,
        "retrieval_mode": retrieval_mode,
        "hard_negative_candidates": (
            hard_negative_candidates if retrieval_mode == "hard-negative" else None
        ),
        "artifact_class": artifact_class,
        "payload_actions": sorted(allowed_payload_actions),
        "seed": seed,
        "requested_traces": num_traces,
        "generated_traces": generated,
        "capacity_skips": capacity_skips,
        "codebook_dir": str(codebook_dir.resolve()),
        "carrier_dir": str(carrier_dir.resolve()),
        "split_validation": split_validation,
        "codebook_manifest_id": manifest_id,
        "codebooks": {
            artifact: {
                "size": codebook.size,
                "bits_per_global_selection": codebook.bits_per_selection,
                "source_digest": codebook.source_digest,
            }
            for artifact, codebook in sorted(codebooks.items())
        },
        "traces": trace_reports,
    }
    (output_dir / "generation_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (output_dir / "sender_private_expectations.json").write_text(
        json.dumps({"expectations": private_expectations}, indent=2) + "\n",
        encoding="utf-8",
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codebook-dir", type=Path, required=True)
    parser.add_argument("--carrier-dir", type=Path, required=True)
    parser.add_argument("--secrets-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--channel-key-env", default="DEPLOYSTEGA_CHANNEL_KEY")
    parser.add_argument("--channel-id", required=True)
    parser.add_argument("--split-validation-report", type=Path)
    parser.add_argument(
        "--allow-unvalidated-splits",
        action="store_true",
        help="tests/diagnostics only; primary research requires a successful validation report",
    )
    parser.add_argument("--num-traces", type=int, default=25)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--max-secret-bytes", type=int, default=64)
    parser.add_argument("--artifact-class", default="PullRequest")
    parser.add_argument(
        "--payload-actions",
        default=",".join(sorted(PAYLOAD_ACTION_TYPES)),
        help="comma-separated content-bearing actions eligible for protocol slots",
    )
    parser.add_argument("--min-body-chars", type=int, default=80)
    parser.add_argument("--max-body-chars", type=int, default=4000)
    parser.add_argument("--retrieval-mode", choices=("hard-negative", "global"), default="hard-negative")
    parser.add_argument("--hard-negative-candidates", type=int, default=256)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    channel_key = os.getenv(args.channel_key_env, "")
    if not channel_key:
        parser.error(f"environment variable {args.channel_key_env!r} is required")

    summary = generate_selection_traces(
        codebook_dir=args.codebook_dir,
        carrier_dir=args.carrier_dir,
        secrets_dir=args.secrets_dir,
        output_dir=args.output_dir,
        channel_key=channel_key,
        channel_id=args.channel_id,
        num_traces=args.num_traces,
        seed=args.seed,
        max_secret_bytes=args.max_secret_bytes,
        artifact_class=args.artifact_class,
        min_body_chars=args.min_body_chars,
        max_body_chars=args.max_body_chars,
        retrieval_mode=args.retrieval_mode,
        hard_negative_candidates=args.hard_negative_candidates,
        overwrite=args.overwrite,
        split_validation_report=args.split_validation_report,
        allow_unvalidated_splits=args.allow_unvalidated_splits,
        payload_actions=[value for value in args.payload_actions.split(",") if value.strip()],
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
