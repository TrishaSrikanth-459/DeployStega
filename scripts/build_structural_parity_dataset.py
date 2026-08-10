#!/usr/bin/env python3
"""Build exact benign/covert pairs from final carrier slots.

This builder does not move payload text onto a new skeleton.  Each generated
covert trace is paired with the exact held-out carrier template named in its
generation summary.  Structural fields must match event-for-event, and text
may differ only at slots listed in the receiver session manifest.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from routing.semantic.selection_encoder import (  # noqa: E402
    PublicSlotContext,
    SelectionProtocolError,
    event_text,
    observation_matches_context,
    read_session_manifest,
)


TEXT_KEYS = {"semantic_text", "text", "body", "message", "content", "title"}
DROP_KEYS = {
    "experiment_id",
    "semantic_label",
    "semantic_content_type",
    "semantic_meaning",
    "semantic_ref",
    "role",
    "user_key",
    "source_trace_id",
    "metadata",
    "payload_chunk_index",
    "payload_bits",
}


class StructuralParityError(ValueError):
    pass


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="strict") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise StructuralParityError(f"invalid JSON in {path}:{line_number}: {exc}") from exc
            if not isinstance(value, dict):
                raise StructuralParityError(f"expected object in {path}:{line_number}")
            rows.append(value)
    if not rows:
        raise StructuralParityError(f"trace is empty: {path}")
    return rows


def _write_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def _normalise_text(value: str) -> str:
    return " ".join(value.replace("\x00", "").split())


def _parity_text(event: Mapping[str, Any]) -> str:
    value = event_text(event)
    if value:
        return value
    title = event.get("title")
    return str(title).replace("\x00", "").strip() if title is not None else ""


def _action(event: Mapping[str, Any]) -> str:
    return str(event.get("action_type") or event.get("action") or "").strip().lower()


def _structural_view(event: Mapping[str, Any], *, event_index: int) -> Dict[str, Any]:
    view = {
        key: value
        for key, value in event.items()
        if key not in TEXT_KEYS
        and key not in DROP_KEYS
        and not key.startswith("semantic_")
    }
    view["epoch"] = int(view.get("epoch", event_index))
    action = _action(event)
    view["action"] = action
    view["action_type"] = action
    return view


def _paired_event(
    carrier: Mapping[str, Any],
    *,
    text: str,
    pair_id: str,
    event_index: int,
    role: str,
) -> Dict[str, Any]:
    output = _structural_view(carrier, event_index=event_index)
    output["role"] = role
    output["user_key"] = pair_id
    output["source_trace_id"] = pair_id
    output["semantic_text"] = text
    artifact_class = str(output.get("artifact_class") or output.get("artifactClass") or "unknown")
    output["semantic_content_type"] = f"{artifact_class}:{output['action_type']}"
    return output


def _scheduled_indices(
    rows: Sequence[Mapping[str, Any]],
    contexts: Sequence[PublicSlotContext],
) -> List[int]:
    indices: List[int] = []
    search_start = 0
    for context in contexts:
        matched: Optional[int] = None
        for index in range(search_start, len(rows)):
            row = rows[index]
            if _action(row) != "edit":
                continue
            if observation_matches_context(row, context):
                matched = index
                break
        if matched is None:
            raise StructuralParityError(
                f"session slot {context.sequence} cannot be matched to the generated trace"
            )
        indices.append(matched)
        search_start = matched + 1
    return indices


def _prepare_output(out_root: Path, *, overwrite: bool) -> None:
    if out_root.exists() and any(out_root.iterdir()):
        if not overwrite:
            raise StructuralParityError(
                f"output directory is not empty: {out_root}; pass --overwrite to replace it"
            )
        resolved = out_root.resolve()
        if resolved == Path(resolved.anchor):
            raise StructuralParityError("refusing to overwrite a filesystem root")
        shutil.rmtree(resolved)
    out_root.mkdir(parents=True, exist_ok=True)


def build_structural_parity_dataset(
    carrier_dir: str | Path,
    covert_dir: str | Path,
    out_root: str | Path,
    *,
    generation_summary_path: str | Path,
    session_manifest_dir: str | Path,
    max_pairs: Optional[int] = None,
    role: str = "sender",
    overwrite: bool = False,
) -> Tuple[Path, Path, Dict[str, Any]]:
    carrier_dir = Path(carrier_dir)
    covert_dir = Path(covert_dir)
    out_root = Path(out_root)
    session_manifest_dir = Path(session_manifest_dir)
    generation_summary_path = Path(generation_summary_path)
    _prepare_output(out_root, overwrite=overwrite)

    generation = json.loads(generation_summary_path.read_text(encoding="utf-8"))
    if generation.get("protocol_version") != 2:
        raise StructuralParityError("structural parity requires selection protocol version 2")
    trace_records = list(generation.get("traces") or [])
    if max_pairs is not None:
        trace_records = trace_records[:max_pairs]
    if not trace_records:
        raise StructuralParityError("generation summary contains no traces")

    benign_out = out_root / "benign"
    covert_out = out_root / "covert"
    benign_out.mkdir(parents=True, exist_ok=True)
    covert_out.mkdir(parents=True, exist_ok=True)
    pair_records: List[Dict[str, Any]] = []

    for pair_index, trace_record in enumerate(trace_records):
        trace_name = str(trace_record["trace"])
        carrier_name = str(trace_record["source_template"])
        session_name = str(trace_record["receiver_session_manifest"])
        carrier_path = carrier_dir / carrier_name
        covert_path = covert_dir / trace_name
        session_path = session_manifest_dir / session_name
        if not carrier_path.exists() or not covert_path.exists() or not session_path.exists():
            raise StructuralParityError(
                f"missing pair input: carrier={carrier_path.exists()}, "
                f"covert={covert_path.exists()}, session={session_path.exists()}"
            )

        carrier_rows = _load_jsonl(carrier_path)
        generated_rows = _load_jsonl(covert_path)
        if len(carrier_rows) != len(generated_rows):
            raise StructuralParityError(
                f"event count differs for {trace_name}: {len(carrier_rows)} != {len(generated_rows)}"
            )
        for event_index, (carrier, generated) in enumerate(zip(carrier_rows, generated_rows)):
            if _structural_view(carrier, event_index=event_index) != _structural_view(
                generated,
                event_index=event_index,
            ):
                raise StructuralParityError(
                    f"structural mismatch in {trace_name} at event {event_index}"
                )

        try:
            session, contexts = read_session_manifest(session_path)
        except SelectionProtocolError as exc:
            raise StructuralParityError(str(exc)) from exc
        if session.message_id == "":
            raise StructuralParityError("session message_id must not be empty")
        expected_codebook_id = generation.get("codebook_manifest_id")
        if expected_codebook_id and session.codebook_id != expected_codebook_id:
            raise StructuralParityError(
                f"session codebook ID differs from generation summary for {trace_name}"
            )
        expected_slots = trace_record.get("payload_slots")
        if expected_slots is not None and int(expected_slots) != len(contexts):
            raise StructuralParityError(
                f"session slot count differs from generation summary for {trace_name}"
            )
        scheduled = set(_scheduled_indices(generated_rows, contexts))
        changed = {
            index
            for index, (carrier, generated) in enumerate(zip(carrier_rows, generated_rows))
            if _normalise_text(_parity_text(carrier)) != _normalise_text(_parity_text(generated))
        }
        unexpected = changed - scheduled
        if unexpected:
            raise StructuralParityError(
                f"text changed outside scheduled payload slots in {trace_name}: {sorted(unexpected)}"
            )

        pair_id = Path(trace_name).stem
        benign_rows = [
            _paired_event(
                carrier,
                text=_parity_text(carrier),
                pair_id=pair_id,
                event_index=event_index,
                role=role,
            )
            for event_index, carrier in enumerate(carrier_rows)
        ]
        covert_rows = [
            _paired_event(
                carrier,
                text=_parity_text(generated),
                pair_id=pair_id,
                event_index=event_index,
                role=role,
            )
            for event_index, (carrier, generated) in enumerate(zip(carrier_rows, generated_rows))
        ]
        output_name = f"{pair_id}.jsonl"
        _write_jsonl(benign_out / output_name, benign_rows)
        _write_jsonl(covert_out / output_name, covert_rows)
        pair_records.append(
            {
                "pair_id": pair_id,
                "carrier": carrier_name,
                "covert_trace": trace_name,
                "session_manifest": session_name,
                "events": len(carrier_rows),
                "scheduled_payload_slots": len(scheduled),
                "changed_text_slots": len(changed),
                "structural_fields_identical": True,
                "unexpected_text_changes": 0,
            }
        )

    summary = {
        "schema_version": 2,
        "pair_count": len(pair_records),
        "carrier_dir": str(carrier_dir.resolve()),
        "covert_dir": str(covert_dir.resolve()),
        "generation_summary": str(generation_summary_path.resolve()),
        "session_manifest_dir": str(session_manifest_dir.resolve()),
        "benign_out": str(benign_out.resolve()),
        "covert_out": str(covert_out.resolve()),
        "role": role,
        "construction": "exact_final_carrier_pairing",
        "post_hoc_payload_overlay": False,
        "structural_validation": "event-for-event exact match",
        "text_validation": "differences allowed only in scheduled protocol slots",
    }
    (out_root / "manifest.json").write_text(
        json.dumps({"summary": summary, "pairs": pair_records}, indent=2) + "\n",
        encoding="utf-8",
    )
    return benign_out, covert_out, summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--carrier-dir", type=Path, required=True)
    parser.add_argument("--covert-dir", type=Path, required=True)
    parser.add_argument("--generation-summary", type=Path, required=True)
    parser.add_argument("--session-manifest-dir", type=Path, required=True)
    parser.add_argument("--out-root", type=Path, required=True)
    parser.add_argument("--max-pairs", type=int, help="omit for all generated traces")
    parser.add_argument("--role", default="sender")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    _, _, summary = build_structural_parity_dataset(
        args.carrier_dir,
        args.covert_dir,
        args.out_root,
        generation_summary_path=args.generation_summary,
        session_manifest_dir=args.session_manifest_dir,
        max_pairs=args.max_pairs,
        role=args.role,
        overwrite=args.overwrite,
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
