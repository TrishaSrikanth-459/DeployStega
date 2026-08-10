# DeployStega-Bench

> The committed `deploystega_bench_public_20260606` release is a historical
> format-version-1 dataset. Its receiver files are metadata summaries, its
> construction predates protocol v2, and it must not be presented as current
> operational-receiver evidence. Publish repaired data as a new format-version-2
> directory; do not overwrite this release.
**Specification and Research Usage Guide**

---

## 1. Purpose and Scope

The **DeployStega-Bench** is a log-faithful interaction dataset designed to support empirical research on **covert communication mediated by large language models (LLMs)** under **behavioral, routing, and semantic adversaries**.

The dataset is motivated by the observation that, in realistic enterprise and platform deployments, adversaries primarily observe **application- and platform-level logs** (e.g., audit logs, access telemetry, routing metadata). Accordingly, the dataset represents **adversary-visible interaction traces**, capturing *when*, *how*, and *which artifacts* users interact with, while embedding **semantic content directly within interaction metadata** when available.

The dataset enables rigorous evaluation of:

- **Behavioral-only adversaries** operating exclusively on interaction logs,
- **Semantic-only adversaries** operating on textual content embedded in events, and
- **Cross-layer adversaries** combining behavioral and semantic information.

The core research contribution is to demonstrate that **semantic-only steganalysis is suboptimal in realistic logging regimes**, and that **behavioral filtering can significantly reduce the cost of semantic inspection** by narrowing attention to a small subset of suspicious interactions.

---

## 2. Dataset Delivery Model

### 2.1 What external researchers receive

External researchers are provided with a **complete, static dataset release**. They are **not required to run any code** from the DeployStega repository.

The released dataset consists of **fully materialized JSON files** that can be loaded using standard data-processing tools. All information required for behavioral, semantic, and cross-layer analysis is contained within the release.

---

## 3. Released Files and Directory Structure

A dataset release has the following structure:
```
deploystega_open_dataset/
├── benign_traces/
│   ├── benign_000000.jsonl
│   └── ...
├── covert_traces/
│   ├── covert_000000.jsonl
│   └── ...
├── receiver_traces/
│   ├── covert_000000.jsonl
│   └── ...
├── interaction_dataset_shards/
│   ├── interaction_dataset_00000.jsonl
│   └── ...
└── dataset_index.json
```

The primary research-evaluation format is `benign_traces/*.jsonl` plus `covert_traces/*.jsonl`, matching the format consumed by the DeployStega adversarial evaluation scripts. The aggregate interaction view is provided as `interaction_dataset_shards/*.jsonl` for researchers who prefer one line per user trace. Concatenate shards in lexical order to reconstruct a single `interaction_dataset.jsonl`.

`receiver_traces/*.jsonl` is auxiliary protocol metadata for the receiver side of covert traces. It is keyed by covert trace id and is **not** detector input. Raw decoded payload text is not published; receiver files expose verification status plus a SHA-256 hash and character length so researchers can audit decode reliability without training detectors on plaintext secrets.

No additional semantic artifact files are required or provided. Semantic content, when present, is embedded directly within interaction events in the aggregate view and stored as top-level `semantic_text` in the evaluation-compatible trace files.

---

## 4. Evaluation-Compatible Trace Directories

### 4.1 File semantics

- `benign_traces/*.jsonl` contains one JSONL file per benign user trace.
- `covert_traces/*.jsonl` contains one JSONL file per covert user trace.
- Each line is one adversary-visible interaction event.
- Labels are determined by the containing directory, matching the research evaluation pipeline.
- This format can be passed directly to `scripts/adversarial_evaluation.py` or `scripts/run_ablation.py` using `--benign-dir` and `--covert-dir`.
- Receiver-side records are distributed separately under `receiver_traces/` and should not be included in detector feature extraction.

### 4.2 Event structure

```json
{
  "role": "sender",
  "epoch": 0,
  "artifact_class": "IssueComment",
  "identifier": ["repo_owner", "repo_name", 42],
  "url": "https://github.com/repo_owner/repo_name/issues/42",
  "timestamp": 1713456123.0,
  "action_type": "route_access",
  "metadata": [],
  "semantic_text": "This is placeholder semantic text. THIS WILL BE REPLACED.",
  "semantic_content_type": "IssueComment:route_access"
}
```

`semantic_text` is optional and appears only when text is visible to semantic or cross-layer adversaries.

---

## 5. Receiver Traces

`receiver_traces/*.jsonl` contains one auxiliary receiver record file per covert sender trace when receiver metadata is available. File names match the paired covert trace id, for example `receiver_traces/covert_000000.jsonl` pairs with `covert_traces/covert_000000.jsonl`.

Example receiver record:

```json
{
  "paired_covert_trace_id": "covert_000000",
  "paired_covert_source_file": "parity_000000.jsonl",
  "role": "receiver",
  "user_key": "covert_000000",
  "experiment_id": "selection_000000",
  "secret_id": "000000",
  "encoding": "hard-negative_selection_v1",
  "verification_passed": true,
  "payload_chunks": 48,
  "decoded_secret_sha256": "0f00000000000000000000000000000000000000000000000000000000000000",
  "decoded_secret_length": 42
}
```

The receiver files are meant for reproducibility and protocol analysis only. They should not be mixed into `benign_traces/` or `covert_traces/` when training behavioral, semantic, or cross-layer detectors.

---

## 6. interaction_dataset_shards/*.jsonl (Aggregate Convenience View)

### 6.1 File semantics

- Each line corresponds to **exactly one user**
- Each line contains a **complete interaction trace**
- Events are **strictly time-ordered**
- Each trace has a **mandatory label** (`benign` or `covert`)
- Semantic content, if present, is embedded in event metadata

This file represents exactly what a behavioral adversary observes, augmented with semantic fields where available.

---

### 6.2 Event structure

Each event corresponds to a single interaction, analogous to an application log entry.
```json
{
  "timestamp": 1713456123.0,
  "action_type": "route_access",
  "artifact_ids": ["IssueComment", "repo_owner", "repo_name", 42],
  "metadata": {
    "artifact_class": "IssueComment",
    "role": "sender",
    "semantic_content": "This is placeholder semantic text. THIS WILL BE REPLACED."
  }
}
```

**Interpretation of artifact_ids:**

- `artifact_ids` is a structured, stable identifier tuple
- The first element is the artifact class
- Remaining elements uniquely identify the artifact instance
- Example: `["IssueComment", "repo_owner", "repo_name", 42]` uniquely identifies Issue #42 in the repository

---

### 6.3 Example trace with multiple events

Each line in `interaction_dataset.jsonl` represents a single user trace:
```json
{
  "label": "covert",
  "events": [
    {
      "timestamp": 1713456000,
      "action_type": "route_access",
      "artifact_ids": ["IssueComment", "repo", "example", 42],
      "metadata": {
        "artifact_class": "IssueComment",
        "role": "sender",
        "semantic_content": "Covert placeholder payload. TO BE REPLACED."
      }
    },
    {
      "timestamp": 1713456120,
      "action_type": "route_access",
      "artifact_ids": ["IssueComment", "repo", "example", 42],
      "metadata": {
        "artifact_class": "IssueComment",
        "role": "receiver",
        "semantic_content": "Same artifact viewed by receiver."
      }
    }
  ]
}
```

This structure mirrors realistic application logs while preserving sufficient structure for behavioral and semantic analysis.

---

## 7. Semantic Content: Representation and Rationale

### 7.1 Embedded semantic content

Semantic content is embedded directly within the `metadata` field of interaction events, under the key `semantic_content`.

This design reflects scenarios in which adversaries may observe textual content (e.g., comments, commit messages, issue bodies) through logs, snapshots, or audit trails.

---

## 8. dataset_index.json (Dataset Metadata)

The `dataset_index.json` file provides dataset-level metadata required for reproducibility and evaluation.

**Example:**
```json
{
  "format_version": 1,
  "output_files": {
    "interaction_dataset": "interaction_dataset.jsonl",
    "dataset_index": "dataset_index.json"
  },
  "num_users": 2,
  "num_events": 5,
  "user_labels": {
    "0": "covert",
    "1": "benign"
  },
  "label_counts": {
    "benign": 1,
    "covert": 1
  },
  "label_schema": {
    "benign": "No covert communication is present in this user's trace.",
    "covert": "This user's trace contains covert activity by design (ground truth)."
  }
}
```

Labels are explicit, mandatory, and unambiguous.

---

## 9. Prescribed Research Use

External researchers should proceed as follows:

1. Load `interaction_dataset_shards/*.jsonl` in lexical order and treat each line as a single user trace.

2. Compute behavioral and routing features using interaction logs.

3. Train or evaluate behavioral detectors to flag suspicious traces or events.

4. Apply semantic analysis to embedded semantic fields only for behaviorally flagged interactions.

5. Measure detection performance and semantic inspection cost reduction.

This workflow directly supports the dataset's intended contribution: **behavioral filtering as a principled cost-reduction mechanism for semantic steganalysis**.
---

## 10. Release Generation

The static release is produced from already-materialized benign and covert trace directories using:

```bash
python scripts/export_open_dataset.py \
  --benign-dir path/to/benign_traces \
  --covert-dir path/to/covert_traces \
  --receiver-dir path/to/receiver_traces \
  --structural-parity-manifest path/to/structural_parity_manifest.json \
  --out-dir deploystega_open_dataset \
  --interaction-shard-max-bytes 5000000 \
  --split-fracs 0.7,0.15,0.15
```

Researchers can run the same evaluation-style code path on the release with:

```bash
python scripts/adversarial_evaluation.py \
  --benign-dir deploystega_open_dataset/benign_traces \
  --covert-dir deploystega_open_dataset/covert_traces \
  --features cross \
  --classifier rf \
  --output-dir results/cross_rf
```

The exporter writes only researcher-facing benchmark fields into `interaction_dataset.jsonl`. It intentionally does not copy generator/debug fields such as model identifiers, per-event source labels, or raw trace filenames into event metadata, because those would create trivial label leakage. Source filenames are retained only in `dataset_index.json` for auditability and should not be used as detector features.

The release should be generated from a designated public benchmark split, not from a held-out final evaluation split, once the project needs both public reuse and private final evaluation validity.
