from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from scripts.validate_research_splits import validate_split_root
except ImportError:  # Direct execution from scripts/.
    from validate_research_splits import validate_split_root


EVENT_MARKERS = {
    "artifact_ids",
    "artifactIds",
    "url",
    "identifier",
    "artifact_class",
    "artifactClass",
    "action",
    "action_type",
    "actionType",
    "text",
    "semantic_text",
    "semantic_content",
}
LABEL_SCHEMA = {
    "benign": "No covert communication is present in this user's trace.",
    "covert": "This user's trace contains covert activity by design (ground truth).",
}


@dataclass(frozen=True)
class ExportedTrace:
    trace_id: str
    label: str
    source_file: str
    events: List[Dict[str, Any]]
    eval_records: List[Dict[str, Any]]


@dataclass(frozen=True)
class ReceiverTrace:
    trace_id: str
    source_file: str
    paired_covert_trace_id: str
    paired_covert_source_file: str
    records: List[Dict[str, Any]]


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Export a static DeployStega-Bench dataset from materialized benign "
            "and covert trace JSONL files."
        )
    )
    parser.add_argument("--benign-dir", required=True, help="Directory of benign per-user JSONL traces")
    parser.add_argument("--covert-dir", required=True, help="Directory of covert per-user JSONL traces")
    parser.add_argument("--out-dir", required=True, help="Output directory for the release")
    parser.add_argument("--trace-glob", default="*.jsonl", help="Trace-file glob within each input directory")
    parser.add_argument("--receiver-dir", default="", help="Optional directory of receiver-side covert decode JSONL records")
    parser.add_argument("--receiver-glob", default="*.jsonl", help="Receiver-file glob within --receiver-dir")
    parser.add_argument(
        "--structural-parity-manifest",
        default="",
        help=(
            "Optional structural parity manifest. When supplied, receiver records are paired "
            "to sampled covert parity traces through each pair's covert_reference_file."
        ),
    )
    parser.add_argument("--dataset-name", default="DeployStega-Bench")
    parser.add_argument("--format-version", type=int, default=1)
    parser.add_argument(
        "--research-validation-report",
        default="",
        help="Required for format version 2: successful validate_research_splits.py report",
    )
    parser.add_argument(
        "--decode-manifest",
        default="",
        help="Required for format version 2: independent receiver decode result manifest",
    )
    parser.add_argument("--seed", type=int, default=0, help="Seed for deterministic trace order and optional splits")
    parser.add_argument("--max-traces-per-label", type=int, default=None, help="Optional cap per label for small public/dev releases")
    parser.add_argument("--epoch-origin-unix", type=float, default=0.0, help="Origin used only when input events lack timestamps")
    parser.add_argument("--epoch-duration-seconds", type=float, default=86400.0, help="Epoch width used only when input events lack timestamps")
    parser.add_argument("--event-spacing-seconds", type=float, default=0.001, help="Tie-break spacing used only for synthesized timestamps")
    parser.add_argument(
        "--interaction-shard-max-bytes",
        type=int,
        default=0,
        help=(
            "Optional max bytes per aggregate interaction shard. When positive, "
            "interaction_dataset.jsonl is written as interaction_dataset_shards/*.jsonl."
        ),
    )
    parser.add_argument(
        "--split-fracs",
        default="",
        help='Optional train/validation/test fractions, e.g. "0.7,0.15,0.15". Stored in dataset_index.json only.',
    )
    return parser.parse_args()


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception as exc:
                raise ValueError(f"Invalid JSON in {path} line {lineno}") from exc
            if not isinstance(obj, dict):
                raise TypeError(f"JSONL line {lineno} in {path} must be an object")
            if any(marker in obj for marker in EVENT_MARKERS):
                rows.append(obj)
    if not rows:
        raise ValueError(f"No event-like rows found in {path}")
    return rows


def _read_jsonl_objects(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception as exc:
                raise ValueError(f"Invalid JSON in {path} line {lineno}") from exc
            if not isinstance(obj, dict):
                raise TypeError(f"JSONL line {lineno} in {path} must be an object")
            rows.append(obj)
    if not rows:
        raise ValueError(f"No JSON object rows found in {path}")
    return rows


def _parse_timestamp(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            parsed = float(raw)
            return parsed if math.isfinite(parsed) else None
        except Exception:
            pass
        iso_value = raw.replace(" UTC", "+00:00")
        if iso_value.endswith("Z"):
            iso_value = iso_value[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(iso_value).timestamp()
        except Exception:
            return None
    return None


def _metadata_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, (list, tuple)):
        out: Dict[str, Any] = {}
        for item in value:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                out[str(item[0])] = item[1]
        return out
    return {}


def _coerce_identifier(value: Any, *, fallback: Any) -> List[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if value is not None:
        return [value]
    return [fallback]


def _event_fingerprint(event: Dict[str, Any]) -> str:
    encoded = json.dumps(event, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _stable_url(obj: Dict[str, Any], artifact_id_list: List[Any]) -> str:
    url = obj.get("url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    encoded = json.dumps(artifact_id_list, sort_keys=True, ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()[:16]
    artifact_class = str(artifact_id_list[0]) if artifact_id_list else "Artifact"
    return f"deploystega-bench://{artifact_class}/{digest}"


def _semantic_content(obj: Dict[str, Any], metadata: Dict[str, Any]) -> Optional[str]:
    for key in ("semantic_content", "semantic_text", "text"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value
    value = metadata.get("semantic_content")
    if isinstance(value, str) and value.strip():
        return value
    return None


def _to_event_and_eval_record(
    obj: Dict[str, Any],
    *,
    input_index: int,
    epoch_origin_unix: float,
    epoch_duration_seconds: float,
    event_spacing_seconds: float,
) -> Tuple[Dict[str, Any], Dict[str, Any], bool]:
    raw_metadata = _metadata_dict(obj.get("metadata"))
    artifact_ids = obj.get("artifact_ids", obj.get("artifactIds"))

    artifact_class = obj.get("artifact_class", obj.get("artifactClass"))
    if artifact_class is None and isinstance(artifact_ids, list) and artifact_ids:
        artifact_class = artifact_ids[0]
    artifact_class = str(artifact_class or "Repository").strip() or "Repository"

    epoch_raw = obj.get("epoch", raw_metadata.get("epoch", 0))
    try:
        epoch = int(epoch_raw)
    except Exception:
        epoch = 0

    role = str(obj.get("role", raw_metadata.get("role", "user"))).strip().lower() or "user"
    if role not in {"sender", "receiver", "user"}:
        role = "user"

    action_type = str(
        obj.get("action_type")
        or obj.get("actionType")
        or obj.get("action")
        or raw_metadata.get("action_type")
        or "route_access"
    ).strip() or "route_access"

    timestamp = _parse_timestamp(obj.get("timestamp", raw_metadata.get("timestamp")))
    timestamp_was_synthesized = timestamp is None
    if timestamp is None:
        timestamp = float(epoch_origin_unix + epoch * epoch_duration_seconds + input_index * event_spacing_seconds)

    if isinstance(artifact_ids, list):
        artifact_id_list = artifact_ids
    elif isinstance(artifact_ids, tuple):
        artifact_id_list = list(artifact_ids)
    else:
        identifier = _coerce_identifier(obj.get("identifier", raw_metadata.get("identifier")), fallback=obj.get("url", input_index))
        artifact_id_list = [artifact_class, *identifier]

    semantic = _semantic_content(obj, raw_metadata)

    # Aggregate convenience view: one trace per line, semantic text embedded in metadata.
    metadata: Dict[str, Any] = {
        "artifact_class": artifact_class,
        "role": role,
        "epoch": epoch,
        "action_type": action_type,
    }
    if semantic is not None:
        metadata["semantic_content"] = semantic

    event = {
        "timestamp": timestamp,
        "action_type": action_type,
        "artifact_ids": artifact_id_list,
        "metadata": metadata,
    }
    event["event_id"] = _event_fingerprint(event)

    # Primary release format: same per-event JSONL schema consumed by the research
    # evaluation code in scripts/adversarial_evaluation.py and scripts/run_ablation.py.
    eval_record: Dict[str, Any] = {
        "role": role,
        "epoch": epoch,
        "artifact_class": artifact_class,
        "identifier": artifact_id_list[1:] if artifact_id_list else [],
        "url": _stable_url(obj, artifact_id_list),
        "timestamp": timestamp,
        "action_type": action_type,
        "metadata": [],
    }
    if semantic is not None:
        eval_record["semantic_text"] = semantic
        eval_record["semantic_content_type"] = f"{artifact_class}:{action_type}"

    return event, eval_record, timestamp_was_synthesized


def _load_trace_file(
    path: Path,
    *,
    label: str,
    trace_id: str,
    source_root: Path,
    epoch_origin_unix: float,
    epoch_duration_seconds: float,
    event_spacing_seconds: float,
) -> Tuple[ExportedTrace, int]:
    rows = _read_jsonl(path)
    synthesized = 0
    paired_events: List[Tuple[int, Dict[str, Any], Dict[str, Any]]] = []
    for idx, obj in enumerate(rows):
        event, eval_record, was_synthesized = _to_event_and_eval_record(
            obj,
            input_index=idx,
            epoch_origin_unix=epoch_origin_unix,
            epoch_duration_seconds=epoch_duration_seconds,
            event_spacing_seconds=event_spacing_seconds,
        )
        synthesized += int(was_synthesized)
        paired_events.append((idx, event, eval_record))

    paired_sorted = sorted(paired_events, key=lambda item: (item[1]["timestamp"], item[0]))
    events_sorted = [event for _idx, event, _eval_record in paired_sorted]
    eval_records_sorted = [eval_record for _idx, _event, eval_record in paired_sorted]
    rel_source = path.relative_to(source_root).as_posix()
    return ExportedTrace(
        trace_id=trace_id,
        label=label,
        source_file=rel_source,
        events=events_sorted,
        eval_records=eval_records_sorted,
    ), synthesized


def _trace_files(directory: Path, pattern: str) -> List[Path]:
    files = sorted(path for path in directory.glob(pattern) if path.is_file())
    if not files:
        raise ValueError(f"No trace files matching {pattern!r} found in {directory}")
    return files


def _build_traces(
    *,
    benign_dir: Path,
    covert_dir: Path,
    trace_glob: str,
    max_traces_per_label: Optional[int],
    seed: int,
    epoch_origin_unix: float,
    epoch_duration_seconds: float,
    event_spacing_seconds: float,
) -> Tuple[List[ExportedTrace], Dict[str, int]]:
    traces: List[ExportedTrace] = []
    timestamp_synthesized_by_label: Dict[str, int] = {"benign": 0, "covert": 0}

    for label, directory in (("benign", benign_dir), ("covert", covert_dir)):
        files = _trace_files(directory, trace_glob)
        if max_traces_per_label is not None and len(files) > max_traces_per_label:
            rng = random.Random(f"{seed}:{label}")
            files = sorted(rng.sample(files, max_traces_per_label))
        for idx, path in enumerate(files):
            trace_id = f"{label}_{idx:06d}"
            trace, synthesized = _load_trace_file(
                path,
                label=label,
                trace_id=trace_id,
                source_root=directory,
                epoch_origin_unix=epoch_origin_unix,
                epoch_duration_seconds=epoch_duration_seconds,
                event_spacing_seconds=event_spacing_seconds,
            )
            traces.append(trace)
            timestamp_synthesized_by_label[label] += synthesized

    return traces, timestamp_synthesized_by_label


def _receiver_lookup_key(path: Path) -> str:
    stem = path.stem
    if stem.startswith("receiver_"):
        return stem.removeprefix("receiver_")
    if stem.startswith("trace_"):
        return stem.removeprefix("trace_")
    return stem


def _load_parity_to_receiver_key(manifest_path: Path) -> Dict[str, str]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    pairs = manifest.get("pairs") if isinstance(manifest, dict) else None
    if not isinstance(pairs, list):
        raise ValueError(f"{manifest_path} does not contain a list-valued 'pairs' field")

    mapping: Dict[str, str] = {}
    for pair in pairs:
        if not isinstance(pair, dict):
            continue
        pair_id = pair.get("pair_id")
        reference = pair.get("covert_trace") or pair.get("covert_reference_file")
        if not isinstance(pair_id, str) or not isinstance(reference, str):
            continue
        reference_stem = Path(reference).stem
        if reference_stem.startswith("trace_"):
            mapping[f"{pair_id}.jsonl"] = reference_stem.removeprefix("trace_")
    if not mapping:
        raise ValueError(f"No parity-to-receiver mappings found in {manifest_path}")
    return mapping


def _sanitize_receiver_record(record: Dict[str, Any]) -> Dict[str, Any]:
    allowed_keys = (
        "role",
        "user_key",
        "experiment_id",
        "secret_id",
        "encoding",
        "verification_passed",
        "payload_chunks",
        "source_template",
    )
    sanitized = {key: record[key] for key in allowed_keys if key in record}

    decoded_secret = record.get("decoded_secret")
    if isinstance(decoded_secret, str):
        encoded = decoded_secret.encode("utf-8")
        sanitized["decoded_secret_sha256"] = hashlib.sha256(encoded).hexdigest()
        sanitized["decoded_secret_length"] = len(decoded_secret)
    return sanitized


def _build_receiver_traces(
    *,
    traces: Sequence[ExportedTrace],
    receiver_dir: Optional[Path],
    receiver_glob: str,
    structural_parity_manifest: Optional[Path],
) -> List[ReceiverTrace]:
    if receiver_dir is None:
        return []
    receiver_files = _trace_files(receiver_dir, receiver_glob)
    receiver_by_key = {_receiver_lookup_key(path): path for path in receiver_files}
    parity_to_receiver_key = (
        _load_parity_to_receiver_key(structural_parity_manifest)
        if structural_parity_manifest is not None
        else {}
    )

    receiver_traces: List[ReceiverTrace] = []
    for trace in traces:
        if trace.label != "covert":
            continue
        receiver_key = parity_to_receiver_key.get(trace.source_file)
        if receiver_key is None:
            receiver_key = _receiver_lookup_key(Path(trace.source_file))
        receiver_path = receiver_by_key.get(receiver_key)
        if receiver_path is None:
            continue

        rows = _read_jsonl_objects(receiver_path)
        records = [
            {
                "paired_covert_trace_id": trace.trace_id,
                "paired_covert_source_file": trace.source_file,
                **_sanitize_receiver_record(row),
            }
            for row in rows
        ]
        receiver_traces.append(
            ReceiverTrace(
                trace_id=trace.trace_id,
                source_file=receiver_path.name,
                paired_covert_trace_id=trace.trace_id,
                paired_covert_source_file=trace.source_file,
                records=records,
            )
        )
    return receiver_traces


def _build_v2_decode_receiver_traces(
    *,
    traces: Sequence[ExportedTrace],
    decode_records: Sequence[Dict[str, Any]],
) -> List[ReceiverTrace]:
    records_by_pair = {str(record["pair_id"]): record for record in decode_records}
    covert_by_pair = {
        Path(trace.source_file).stem: trace for trace in traces if trace.label == "covert"
    }
    missing = sorted(set(covert_by_pair) - set(records_by_pair))
    if missing:
        raise ValueError(f"decode manifest is missing exported covert pairs: {missing[:10]}")

    receiver_traces: List[ReceiverTrace] = []
    for pair_id, trace in sorted(covert_by_pair.items()):
        decode = records_by_pair[pair_id]
        payload_hash = str(
            decode.get("observed_payload_sha256") or decode.get("payload_sha256") or ""
        )
        record = {
            "role": "receiver",
            "verification_passed": decode.get("decode_success") is True,
            "payload_chunks": int(decode.get("payload_slots") or 0),
            "decoded_secret_sha256": payload_hash,
            "decoded_secret_length": int(decode.get("useful_payload_bits") or 0) // 8,
            "paired_covert_trace_id": trace.trace_id,
            "paired_covert_source_file": trace.source_file,
        }
        receiver_traces.append(
            ReceiverTrace(
                trace_id=trace.trace_id,
                source_file="independent_decode_manifest",
                paired_covert_trace_id=trace.trace_id,
                paired_covert_source_file=trace.source_file,
                records=[record],
            )
        )
    return receiver_traces


def _parse_split_fracs(spec: str) -> Optional[Tuple[float, float, float]]:
    if not spec.strip():
        return None
    parts = [float(part.strip()) for part in spec.split(",")]
    if len(parts) != 3:
        raise ValueError("--split-fracs must contain exactly three comma-separated fractions")
    total = sum(parts)
    if total <= 0:
        raise ValueError("--split-fracs must sum to a positive value")
    return tuple(part / total for part in parts)  # type: ignore[return-value]


def _assign_splits(traces: Sequence[ExportedTrace], fracs: Optional[Tuple[float, float, float]], seed: int) -> Dict[str, str]:
    if fracs is None:
        return {}
    rng = random.Random(seed)
    by_label: Dict[str, List[ExportedTrace]] = {"benign": [], "covert": []}
    for trace in traces:
        by_label.setdefault(trace.label, []).append(trace)

    assignments: Dict[str, str] = {}
    names = ("train", "validation", "test")
    for label, label_traces in by_label.items():
        shuffled = list(label_traces)
        rng.shuffle(shuffled)
        n = len(shuffled)
        cut1 = round(fracs[0] * n)
        cut2 = cut1 + round(fracs[1] * n)
        for split, group in zip(names, (shuffled[:cut1], shuffled[cut1:cut2], shuffled[cut2:])):
            for trace in group:
                assignments[trace.trace_id] = split
    return assignments


def _write_release(
    *,
    traces: List[ExportedTrace],
    receiver_traces: List[ReceiverTrace],
    out_dir: Path,
    dataset_name: str,
    format_version: int,
    seed: int,
    split_assignments: Dict[str, str],
    timestamp_synthesized_by_label: Dict[str, int],
    source_args: Dict[str, Any],
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    interaction_path = out_dir / "interaction_dataset.jsonl"
    interaction_shard_max_bytes = int(source_args.get("interaction_shard_max_bytes") or 0)
    interaction_shard_dir = out_dir / "interaction_dataset_shards"
    index_path = out_dir / "dataset_index.json"
    eval_dirs = {
        "benign": out_dir / "benign_traces",
        "covert": out_dir / "covert_traces",
    }
    for eval_dir in eval_dirs.values():
        eval_dir.mkdir(parents=True, exist_ok=True)
    receiver_dir = out_dir / "receiver_traces"
    if receiver_traces:
        receiver_dir.mkdir(parents=True, exist_ok=True)

    interaction_files: List[str] = []
    interaction_file = None
    interaction_shard_index = 0
    interaction_shard_bytes = 0

    def _open_interaction_file():
        nonlocal interaction_file, interaction_shard_index, interaction_shard_bytes
        if interaction_shard_max_bytes > 0:
            interaction_shard_dir.mkdir(parents=True, exist_ok=True)
            shard_path = interaction_shard_dir / f"interaction_dataset_{interaction_shard_index:05d}.jsonl"
            interaction_files.append(shard_path.relative_to(out_dir).as_posix())
            interaction_file = shard_path.open("w", encoding="utf-8")
            interaction_shard_index += 1
            interaction_shard_bytes = 0
        else:
            interaction_files.append(interaction_path.relative_to(out_dir).as_posix())
            interaction_file = interaction_path.open("w", encoding="utf-8")

    def _write_interaction_line(line: str) -> None:
        nonlocal interaction_file, interaction_shard_bytes
        encoded_len = len(line.encode("utf-8"))
        if interaction_file is None:
            _open_interaction_file()
        elif (
            interaction_shard_max_bytes > 0
            and interaction_shard_bytes > 0
            and interaction_shard_bytes + encoded_len > interaction_shard_max_bytes
        ):
            interaction_file.close()
            _open_interaction_file()
        assert interaction_file is not None
        interaction_file.write(line)
        interaction_shard_bytes += encoded_len

    try:
        for user_index, trace in enumerate(traces):
            row: Dict[str, Any] = {
                "user_index": user_index,
                "trace_id": trace.trace_id,
                "label": trace.label,
                "events": trace.events,
            }
            split = split_assignments.get(trace.trace_id)
            if split is not None:
                row["split"] = split
            _write_interaction_line(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")

            eval_path = eval_dirs[trace.label] / f"{trace.trace_id}.jsonl"
            with eval_path.open("w", encoding="utf-8") as ef:
                for record in trace.eval_records:
                    ef.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    finally:
        if interaction_file is not None:
            interaction_file.close()

    for receiver_trace in receiver_traces:
        receiver_path = receiver_dir / f"{receiver_trace.trace_id}.jsonl"
        with receiver_path.open("w", encoding="utf-8") as rf:
            for record in receiver_trace.records:
                rf.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")

    label_counts = Counter(trace.label for trace in traces)
    split_counts = Counter(split_assignments.values())
    split_by_label: Dict[str, Dict[str, int]] = {}
    for trace in traces:
        split = split_assignments.get(trace.trace_id)
        if split is not None:
            split_by_label.setdefault(split, {})[trace.label] = split_by_label.setdefault(split, {}).get(trace.label, 0) + 1

    user_labels = {str(idx): trace.label for idx, trace in enumerate(traces)}
    trace_index = {
        trace.trace_id: {
            "user_index": idx,
            "label": trace.label,
            "num_events": len(trace.events),
            "source_file": trace.source_file,
            "research_eval_file": f"{trace.label}_traces/{trace.trace_id}.jsonl",
            **({"split": split_assignments[trace.trace_id]} if trace.trace_id in split_assignments else {}),
        }
        for idx, trace in enumerate(traces)
    }
    receiver_trace_index = {
        receiver_trace.trace_id: {
            "receiver_file": f"receiver_traces/{receiver_trace.trace_id}.jsonl",
            "receiver_source_file": receiver_trace.source_file,
            "paired_covert_trace_id": receiver_trace.paired_covert_trace_id,
            "paired_covert_source_file": receiver_trace.paired_covert_source_file,
            "num_records": len(receiver_trace.records),
            **(
                {
                    "verification_passed": receiver_trace.records[0].get("verification_passed"),
                    "payload_chunks": receiver_trace.records[0].get("payload_chunks"),
                    "decoded_secret_sha256": receiver_trace.records[0].get("decoded_secret_sha256"),
                    "decoded_secret_length": receiver_trace.records[0].get("decoded_secret_length"),
                }
                if receiver_trace.records
                else {}
            ),
        }
        for receiver_trace in receiver_traces
    }

    output_files = {
        "benign_traces": "benign_traces/*.jsonl",
        "covert_traces": "covert_traces/*.jsonl",
        "dataset_index": "dataset_index.json",
    }
    if interaction_shard_max_bytes > 0:
        output_files["interaction_dataset_shards"] = "interaction_dataset_shards/*.jsonl"
    else:
        output_files["interaction_dataset"] = "interaction_dataset.jsonl"
    if receiver_traces:
        output_files["receiver_traces"] = "receiver_traces/*.jsonl"

    index = {
        "format_version": format_version,
        "dataset_name": dataset_name,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "output_files": output_files,
        "research_evaluation_format": {
            "description": "Primary release format mirrors the research evaluation inputs: one JSONL file per trace under benign_traces/ and covert_traces/.",
            "benign_dir": "benign_traces",
            "covert_dir": "covert_traces",
            "compatible_with": [
                "scripts/adversarial_evaluation.py --benign-dir <release>/benign_traces --covert-dir <release>/covert_traces",
                "scripts/run_ablation.py --benign-dir <release>/benign_traces --covert-dir <release>/covert_traces",
            ],
            "receiver_traces": (
                "Auxiliary covert receiver-side decode records keyed by the paired covert trace id. "
                "These are not part of the detector input directories and should not be used as detector features."
            )
            if receiver_traces
            else None,
        },
        "num_users": len(traces),
        "num_traces": len(traces),
        "num_events": sum(len(trace.events) for trace in traces),
        "interaction_files": interaction_files,
        "label_counts": dict(label_counts),
        "user_labels": user_labels,
        "label_schema": LABEL_SCHEMA,
        "event_schema": {
            "evaluation_trace_files": {
                "role": "sender, receiver, or user; same field consumed by research evaluation loaders.",
                "epoch": "Integer epoch index.",
                "artifact_class": "Adversary-visible artifact class.",
                "identifier": "Stable artifact identifier suffix encoded as a JSON list.",
                "url": "Adversary-visible URL or deterministic synthetic artifact URL when absent in source traces.",
                "timestamp": "Unix seconds; synthesized deterministically only when absent in source traces.",
                "action_type": "Adversary-visible interaction/action type.",
                "semantic_text": "Textual content visible to semantic or cross-layer adversaries, when present.",
            },
            "interaction_dataset": {
                "timestamp": "Unix seconds; synthesized deterministically only when absent in source traces.",
                "action_type": "Adversary-visible interaction/action type.",
                "artifact_ids": "Stable structured artifact identifier tuple encoded as a JSON list.",
                "metadata": "Structural event metadata plus semantic_content when available.",
                "metadata.semantic_content": "Textual content visible to semantic or cross-layer adversaries, when present.",
            },
        },
        "receiver_trace_schema": {
            "description": "Auxiliary receiver-side covert decode records. Raw decoded secrets are omitted; SHA-256 hashes and lengths are provided for verification without publishing plaintext payloads.",
            "paired_covert_trace_id": "Trace id of the matching sender-side covert trace in covert_traces/.",
            "verification_passed": "Whether the receiver decoded the intended payload in the generation run.",
            "payload_chunks": "Number of payload-bearing sender events used by the receiver.",
            "decoded_secret_sha256": "SHA-256 hash of the decoded plaintext secret, when available.",
            "decoded_secret_length": "Character length of the decoded plaintext secret, when available.",
        }
        if receiver_traces
        else {},
        "trace_index": trace_index,
        "receiver_trace_index": receiver_trace_index,
        "timestamp_policy": {
            "synthesized_event_counts_by_label": timestamp_synthesized_by_label,
            "epoch_origin_unix": source_args["epoch_origin_unix"],
            "epoch_duration_seconds": source_args["epoch_duration_seconds"],
            "event_spacing_seconds": source_args["event_spacing_seconds"],
        },
        "trace_order_seed": seed,
        "source": source_args,
    }
    if split_assignments:
        index["recommended_splits"] = {
            "assignments": split_assignments,
            "counts": dict(split_counts),
            "counts_by_split_and_label": split_by_label,
        }

    with index_path.open("w", encoding="utf-8") as f:
        json.dump(index, f, indent=2, ensure_ascii=False)
        f.write("\n")


def export_open_dataset(args: argparse.Namespace) -> Dict[str, Any]:
    benign_dir = Path(args.benign_dir).resolve()
    covert_dir = Path(args.covert_dir).resolve()
    out_dir = Path(args.out_dir).resolve()
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError(
            f"release directory is not empty: {out_dir}; publish a new version instead of overwriting"
        )
    receiver_dir = Path(args.receiver_dir).resolve() if args.receiver_dir else None
    structural_parity_manifest = (
        Path(args.structural_parity_manifest).resolve()
        if args.structural_parity_manifest
        else None
    )
    research_validation_report = (
        Path(getattr(args, "research_validation_report", "")).resolve()
        if getattr(args, "research_validation_report", "")
        else None
    )
    decode_manifest = (
        Path(getattr(args, "decode_manifest", "")).resolve()
        if getattr(args, "decode_manifest", "")
        else None
    )
    decodes: Dict[str, Any] = {}
    if args.format_version >= 2:
        if research_validation_report is None or decode_manifest is None or structural_parity_manifest is None:
            raise ValueError(
                "format version 2 requires --research-validation-report, --decode-manifest, "
                "and --structural-parity-manifest"
            )
        if receiver_dir is not None:
            raise ValueError(
                "format version 2 derives public receiver summaries from --decode-manifest; "
                "do not pass raw receiver telemetry with --receiver-dir"
            )
        validation = json.loads(research_validation_report.read_text(encoding="utf-8"))
        if validation.get("status") != "valid":
            raise ValueError("research validation report is not valid")
        split_root = Path(str(validation.get("split_root") or ""))
        fresh_validation = validate_split_root(split_root)
        for key in ("split_manifest_sha256", "codebook_pool_sha256"):
            if validation.get(key) != fresh_validation.get(key):
                raise ValueError(f"research validation report is stale for {key}")
        decodes = json.loads(decode_manifest.read_text(encoding="utf-8"))
        if decodes.get("total", 0) < 1 or decodes.get("successful") != decodes.get("total"):
            raise ValueError("format version 2 requires successful independent decoding for every trace")
        parity = json.loads(structural_parity_manifest.read_text(encoding="utf-8"))
        parity_summary = parity.get("summary") if isinstance(parity, dict) else None
        if not isinstance(parity_summary, dict):
            raise ValueError("format version 2 structural parity manifest has no summary")
        if parity_summary.get("post_hoc_payload_overlay") is not False:
            raise ValueError("format version 2 forbids post-hoc payload overlay")

    traces, timestamp_synthesized_by_label = _build_traces(
        benign_dir=benign_dir,
        covert_dir=covert_dir,
        trace_glob=args.trace_glob,
        max_traces_per_label=args.max_traces_per_label,
        seed=args.seed,
        epoch_origin_unix=args.epoch_origin_unix,
        epoch_duration_seconds=args.epoch_duration_seconds,
        event_spacing_seconds=args.event_spacing_seconds,
    )

    rng = random.Random(args.seed)
    rng.shuffle(traces)
    split_assignments = _assign_splits(traces, _parse_split_fracs(args.split_fracs), args.seed)
    if args.format_version >= 2:
        decode_records = decodes.get("records")
        if not isinstance(decode_records, list) or not decode_records:
            raise ValueError("format version 2 decode manifest contains no records")
        receiver_traces = _build_v2_decode_receiver_traces(
            traces=traces,
            decode_records=decode_records,
        )
        parity_pair_ids = {
            str(pair["pair_id"])
            for pair in parity.get("pairs", [])
            if isinstance(pair, dict) and pair.get("pair_id") is not None
        }
        covert_pair_ids = {
            Path(trace.source_file).stem for trace in traces if trace.label == "covert"
        }
        if not covert_pair_ids <= parity_pair_ids:
            raise ValueError("structural parity manifest does not cover every exported covert trace")
    else:
        receiver_traces = _build_receiver_traces(
            traces=traces,
            receiver_dir=receiver_dir,
            receiver_glob=args.receiver_glob,
            structural_parity_manifest=structural_parity_manifest,
        )
        if receiver_dir is not None and not receiver_traces:
            raise ValueError(f"No receiver records could be paired from {receiver_dir}")

    public_paths = args.format_version >= 2
    source_args = {
        "benign_dir": benign_dir.name if public_paths else str(benign_dir),
        "covert_dir": covert_dir.name if public_paths else str(covert_dir),
        **(
            {"receiver_dir": receiver_dir.name if public_paths else str(receiver_dir)}
            if receiver_dir is not None
            else {}
        ),
        **(
            {
                "structural_parity_manifest": (
                    structural_parity_manifest.name
                    if public_paths
                    else str(structural_parity_manifest)
                )
            }
            if structural_parity_manifest is not None
            else {}
        ),
        **(
            {"research_validation_report": research_validation_report.name}
            if research_validation_report is not None
            else {}
        ),
        **({"decode_manifest": decode_manifest.name} if decode_manifest is not None else {}),
        "trace_glob": args.trace_glob,
        "receiver_glob": args.receiver_glob,
        "max_traces_per_label": args.max_traces_per_label,
        "epoch_origin_unix": args.epoch_origin_unix,
        "epoch_duration_seconds": args.epoch_duration_seconds,
        "event_spacing_seconds": args.event_spacing_seconds,
        "interaction_shard_max_bytes": args.interaction_shard_max_bytes,
    }
    _write_release(
        traces=traces,
        receiver_traces=receiver_traces,
        out_dir=out_dir,
        dataset_name=args.dataset_name,
        format_version=args.format_version,
        seed=args.seed,
        split_assignments=split_assignments,
        timestamp_synthesized_by_label=timestamp_synthesized_by_label,
        source_args=source_args,
    )

    return {
        "out_dir": str(out_dir),
        "num_traces": len(traces),
        "num_events": sum(len(trace.events) for trace in traces),
        "label_counts": dict(Counter(trace.label for trace in traces)),
        "num_receiver_traces": len(receiver_traces),
        "research_eval_dirs": {
            "benign_dir": str(out_dir / "benign_traces"),
            "covert_dir": str(out_dir / "covert_traces"),
            **({"receiver_dir": str(out_dir / "receiver_traces")} if receiver_traces else {}),
        },
    }


def main() -> None:
    summary = export_open_dataset(_parse_args())
    print("[OK] DeployStega-Bench dataset exported")
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
