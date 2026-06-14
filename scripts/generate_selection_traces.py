#!/usr/bin/env python3
"""Generate Shivank-style selection covert traces.

This path does not ask an LLM to write carrier text. It encodes payload bits by
selecting real benign GitHub edit bodies from a shared codebook, then places
those bodies into benign trace skeletons. The point is to keep semantic text in
distribution while still carrying a decodable payload.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from runtime_env import apply_memory_limit, load_env_file  # noqa: E402
from routing.semantic.selection_encoder import (  # noqa: E402
    SelectionDecoder,
    SelectionEncoder,
    _bitlist_to_bytes,
    _bitlist_to_int,
    _bytes_to_bitlist,
    _int_to_bitlist,
    _xor_stream,
    load_codebooks_from_traces,
)
from sklearn.feature_extraction.text import TfidfVectorizer  # noqa: E402
from sklearn.metrics.pairwise import linear_kernel  # noqa: E402

load_env_file(PROJECT_ROOT)
apply_memory_limit()

TEXT_KEYS = ("semantic_text", "text", "body", "message", "content", "title")


def event_text(event: Dict[str, Any]) -> str:
    for key in TEXT_KEYS:
        value = event.get(key)
        if value is not None and str(value).strip():
            return str(value).replace("\x00", "").strip()
    return ""


def set_event_text(event: Dict[str, Any], text: str) -> None:
    # Keep semantic_text canonical for the project while avoiding stale aliases.
    event["semantic_text"] = text
    for key in ("text", "body", "message", "content", "title"):
        if key in event:
            event[key] = text


def load_trace_templates(
    benign_dir: Path,
    *,
    artifact_class: str,
    min_slots: int,
) -> List[Tuple[Path, List[Dict[str, Any]], List[int]]]:
    templates: List[Tuple[Path, List[Dict[str, Any]], List[int]]] = []
    for path in sorted(benign_dir.glob("*.jsonl")):
        rows: List[Dict[str, Any]] = []
        slots: List[int] = []
        try:
            with path.open("r", encoding="utf-8", errors="ignore") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        continue
                    idx = len(rows)
                    rows.append(obj)
                    action = str(obj.get("action") or obj.get("action_type") or "").strip().lower()
                    cls = str(obj.get("artifact_class") or obj.get("artifactClass") or "")
                    if cls == artifact_class and action == "edit" and event_text(obj):
                        slots.append(idx)
        except Exception:
            continue
        if len(slots) >= min_slots:
            templates.append((path, rows, slots))
    return templates


def load_secrets(secrets_dir: Path, *, max_secret_bytes: int) -> List[Tuple[str, str]]:
    secrets: List[Tuple[str, str]] = []
    for path in sorted(secrets_dir.glob("*.txt")):
        text = path.read_text(encoding="utf-8", errors="ignore").strip()
        if not text:
            continue
        if len(text.encode("utf-8")) > max_secret_bytes:
            continue
        stem = path.stem.replace("secret_", "")
        secrets.append((stem, text))
    return secrets


class HardNegativeIndex:
    """Retrieve same-distribution candidate bodies near a public artifact body."""

    def __init__(self, bodies: Sequence[str], *, candidates: int):
        if candidates < 2 or candidates & (candidates - 1):
            raise ValueError("hard-negative candidate count must be a power of two >= 2")
        if len(bodies) < candidates + 1:
            raise ValueError("not enough bodies for hard-negative candidate pool")
        self.bodies = list(bodies)
        self.candidates = int(candidates)
        self.bits_per_selection = int(math.log2(self.candidates))
        self.vectorizer = TfidfVectorizer(
            lowercase=True,
            strip_accents="unicode",
            ngram_range=(1, 2),
            min_df=1,
            max_features=50000,
        )
        self.matrix = self.vectorizer.fit_transform(self.bodies)
        self._cache: Dict[str, Tuple[int, ...]] = {}

    def candidates_for(self, query: str) -> Tuple[int, ...]:
        key = query.strip()[:4000]
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        q = self.vectorizer.transform([key])
        sims = linear_kernel(q, self.matrix).ravel()
        order = sims.argsort()[::-1]
        chosen: List[int] = []
        query_norm = " ".join(key.lower().split())
        for idx in order:
            body = self.bodies[int(idx)]
            if " ".join(body.lower().split()) == query_norm:
                continue
            chosen.append(int(idx))
            if len(chosen) >= self.candidates:
                break
        if len(chosen) < self.candidates:
            raise RuntimeError("hard-negative retrieval produced too few candidates")
        result = tuple(chosen)
        self._cache[key] = result
        return result


def encode_hard_negative(
    secret: str,
    *,
    slot_queries: Sequence[str],
    index: HardNegativeIndex,
    nonce: str,
) -> Tuple[List[str], Dict[str, Any]]:
    raw = secret.encode("utf-8")
    bits = _bytes_to_bitlist(_xor_stream(raw, nonce=nonce))
    k = index.bits_per_selection
    needed = (len(bits) + k - 1) // k
    if needed > len(slot_queries):
        raise ValueError(f"secret needs {needed} slots but template has {len(slot_queries)}")
    bodies: List[str] = []
    selected_values: List[int] = []
    for offset in range(needed):
        chunk = bits[offset * k:(offset + 1) * k]
        if len(chunk) < k:
            chunk = chunk + [0] * (k - len(chunk))
        value = _bitlist_to_int(chunk)
        cand = index.candidates_for(slot_queries[offset])
        bodies.append(index.bodies[cand[value]])
        selected_values.append(value)
    return bodies, {
        "encoding": "hard_negative_selection_v1",
        "nonce": nonce,
        "message_bytes": len(raw),
        "bits_per_selection": k,
        "selected_values": selected_values,
    }


def decode_hard_negative(
    bodies: Sequence[str],
    *,
    slot_queries: Sequence[str],
    index: HardNegativeIndex,
    metadata: Dict[str, Any],
) -> Optional[str]:
    k = int(metadata["bits_per_selection"])
    bits: List[int] = []
    body_to_index = {body: i for i, body in enumerate(index.bodies)}
    for body, query in zip(bodies, slot_queries):
        global_idx = body_to_index.get(body)
        if global_idx is None:
            return None
        cand = index.candidates_for(query)
        try:
            value = cand.index(global_idx)
        except ValueError:
            return None
        bits.extend(_int_to_bitlist(value, k))
    message_bytes = int(metadata["message_bytes"])
    bits = bits[:message_bytes * 8]
    raw = _xor_stream(_bitlist_to_bytes(bits), nonce=str(metadata["nonce"]))[:message_bytes]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def write_jsonl(path: Path, rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def make_receiver_events(
    rows: Sequence[Dict[str, Any]],
    *,
    payload_slots: Sequence[int],
    rng: random.Random,
) -> List[Dict[str, Any]]:
    """Receiver trace used for pairwise coupling diagnostics.

    Receiver logs are event logs, not decode summaries: the receiver reads the
    payload-bearing artifacts after a plausible delay. Reliability metadata is
    still recorded in the generation summary.
    """
    receiver_rows: List[Dict[str, Any]] = []
    for out_idx, row_idx in enumerate(payload_slots):
        source = rows[row_idx]
        receiver = dict(source)
        receiver["role"] = "receiver"
        receiver["epoch"] = out_idx
        receiver["action_type"] = "view"
        receiver["timestamp"] = float(source.get("timestamp") or 0.0) + rng.randint(600, 24 * 3600)
        receiver["semantic_content_type"] = f"{receiver.get('artifact_class', 'unknown')}:view"
        receiver["paired_sender_timestamp"] = source.get("timestamp")
        receiver["paired_sender_action_type"] = source.get("action_type") or source.get("action")
        receiver.pop("payload_chunk_index", None)
        receiver.pop("payload_bits", None)
        receiver_rows.append(receiver)
    receiver_rows.sort(key=lambda event: float(event.get("timestamp") or 0.0))
    return receiver_rows


def generate_selection_traces(
    *,
    benign_dir: Path,
    secrets_dir: Path,
    output_dir: Path,
    num_traces: int,
    seed: int,
    max_secret_bytes: int,
    artifact_class: str,
    codebook_key: str,
    min_body_chars: int,
    max_body_chars: int,
    retrieval_mode: str,
    hard_negative_candidates: int,
) -> Dict[str, Any]:
    rng = random.Random(seed)
    if output_dir.exists():
        shutil.rmtree(output_dir)
    sender_dir = output_dir / "sender"
    receiver_dir = output_dir / "receiver"
    sender_dir.mkdir(parents=True, exist_ok=True)
    receiver_dir.mkdir(parents=True, exist_ok=True)

    codebooks = load_codebooks_from_traces(
        str(benign_dir),
        key=codebook_key,
        artifact_classes=(artifact_class,),
        min_chars=min_body_chars,
        max_chars=max_body_chars,
        max_bodies_per_class=65536,
    )
    if artifact_class not in codebooks:
        raise SystemExit(f"No selection codebook available for {artifact_class}")
    encoder = SelectionEncoder(codebooks, default_artifact_class=artifact_class)
    decoder = SelectionDecoder(codebooks)
    hard_index: Optional[HardNegativeIndex] = None
    if retrieval_mode == "hard-negative":
        hard_index = HardNegativeIndex(codebooks[artifact_class].bodies, candidates=hard_negative_candidates)
        bits_per_selection = hard_index.bits_per_selection
    else:
        bits_per_selection = codebooks[artifact_class].bits_per_selection

    # We preserve one benign trace skeleton per covert trace. Capacity is bounded
    # by the number of same-class edit slots available in that skeleton.
    max_chunks = (max_secret_bytes * 8 + bits_per_selection - 1) // bits_per_selection
    templates = load_trace_templates(benign_dir, artifact_class=artifact_class, min_slots=max_chunks)
    if not templates:
        raise SystemExit(
            f"No benign trace skeletons with at least {max_chunks} {artifact_class}:edit slots"
        )

    secrets = load_secrets(secrets_dir, max_secret_bytes=max_secret_bytes)
    if not secrets:
        raise SystemExit(f"No secrets <= {max_secret_bytes} bytes found in {secrets_dir}")
    rng.shuffle(secrets)

    generated = 0
    skipped_capacity = 0
    verification_passed = 0
    trace_reports: List[Dict[str, Any]] = []

    for secret_id, secret_text in secrets:
        if generated >= num_traces:
            break
        if retrieval_mode == "hard-negative":
            assert hard_index is not None
            needed = (len(secret_text.encode("utf-8")) * 8 + hard_index.bits_per_selection - 1) // hard_index.bits_per_selection
        else:
            encoding = encoder.encode(secret_text, artifact_class_sequence=[artifact_class] * 10000)
            needed = len(encoding.chunks)
        viable = [tpl for tpl in templates if len(tpl[2]) >= needed]
        if not viable:
            skipped_capacity += 1
            continue

        template_path, template_rows, slots = rng.choice(viable)
        rows = [dict(row) for row in template_rows]
        experiment_id = f"selection_{secret_id}"
        user_key = f"covert_{secret_id}"

        for event_idx, row in enumerate(rows):
            row["role"] = "sender"
            row["user_key"] = user_key
            row["experiment_id"] = experiment_id
            if "epoch" not in row:
                row["epoch"] = event_idx

        payload_bodies: List[str] = []
        payload_metadata: Dict[str, Any]
        slot_queries = [event_text(rows[idx]) for idx in slots[:needed]]
        if retrieval_mode == "hard-negative":
            assert hard_index is not None
            nonce = hashlib.sha256(f"{codebook_key}:{seed}:{secret_id}".encode()).hexdigest()[:16]
            payload_bodies, payload_metadata = encode_hard_negative(
                secret_text,
                slot_queries=slot_queries,
                index=hard_index,
                nonce=nonce,
            )
            decoded = decode_hard_negative(
                payload_bodies,
                slot_queries=slot_queries,
                index=hard_index,
                metadata=payload_metadata,
            )
        else:
            payload_bodies = [chunk.body for chunk in encoding.chunks]
            payload_metadata = encoding.to_metadata()
            decoded = decoder.decode(payload_bodies, payload_metadata)

        for chunk_index, (body, row_idx) in enumerate(zip(payload_bodies, slots)):
            row = rows[row_idx]
            set_event_text(row, body)
            row["semantic_content_type"] = f"{artifact_class}:edit"
            row["payload_chunk_index"] = chunk_index
            row["payload_bits"] = bits_per_selection

        ok = decoded == secret_text
        verification_passed += int(ok)

        out_name = f"trace_{generated:06d}.jsonl"
        recv_name = out_name
        write_jsonl(sender_dir / out_name, rows)
        write_jsonl(receiver_dir / recv_name, make_receiver_events(rows, payload_slots=slots[:needed], rng=rng))
        trace_reports.append({
            "trace": out_name,
            "receiver_trace": recv_name,
            "secret_id": secret_id,
            "secret_bytes": len(secret_text.encode("utf-8")),
            "payload_chunks": len(payload_bodies),
            "source_template": template_path.name,
            "verification_passed": ok,
        })
        generated += 1

    success_rate = verification_passed / generated if generated else 0.0
    summary = {
        "encoding": retrieval_mode + "_selection_v1",
        "generator": "generate_selection_traces.py",
        "semantic_text_source": "real benign GitHub edit bodies selected from keyed codebook",
        "retrieval_mode": retrieval_mode,
        "hard_negative_candidates": hard_negative_candidates if retrieval_mode == "hard-negative" else None,
        "trace_skeleton_source": "benign trace skeletons; event timing/action structure preserved",
        "artifact_class": artifact_class,
        "seed": seed,
        "requested_traces": num_traces,
        "generated_traces": generated,
        "sender_traces": generated,
        "receiver_traces": generated,
        "skipped_capacity": skipped_capacity,
        "available_secrets_after_length_cap": len(secrets),
        "max_secret_bytes": max_secret_bytes,
        "codebooks": {
            cls: {"size": cb.size, "bits_per_selection": bits_per_selection}
            for cls, cb in sorted(codebooks.items())
        },
        "templates_available": len(templates),
        "verification_metrics": {
            "verification_success_rate": success_rate,
            "verified": verification_passed,
            "total": generated,
        },
        "traces": trace_reports[:200],
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "generation_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benign-dir", type=Path, required=True)
    parser.add_argument("--secrets-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--num-traces", type=int, default=25)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--max-secret-bytes", type=int, default=137)
    parser.add_argument("--artifact-class", default="PullRequest")
    parser.add_argument("--codebook-key", default="deploystega-selection-v1")
    parser.add_argument("--min-body-chars", type=int, default=5)
    parser.add_argument("--max-body-chars", type=int, default=4000)
    parser.add_argument("--retrieval-mode", choices=("hard-negative", "global"), default="hard-negative")
    parser.add_argument("--hard-negative-candidates", type=int, default=256)
    args = parser.parse_args()

    summary = generate_selection_traces(
        benign_dir=args.benign_dir,
        secrets_dir=args.secrets_dir,
        output_dir=args.output_dir,
        num_traces=args.num_traces,
        seed=args.seed,
        max_secret_bytes=args.max_secret_bytes,
        artifact_class=args.artifact_class,
        codebook_key=args.codebook_key,
        min_body_chars=args.min_body_chars,
        max_body_chars=args.max_body_chars,
        retrieval_mode=args.retrieval_mode,
        hard_negative_candidates=args.hard_negative_candidates,
    )
    print(json.dumps(summary, indent=2)[:4000])


if __name__ == "__main__":
    main()
