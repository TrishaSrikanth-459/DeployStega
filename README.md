# DeployStega

DeployStega is a research framework for studying **covert communication in GitHub-like activity traces** under behavioral, routing, semantic, and cross-layer adversaries. The project models adversary-visible platform logs, generates benign and covert traces, and evaluates whether detectors can distinguish covert activity from ordinary developer behavior.

The repository now also includes **DeployStega-Bench**, a static benchmark dataset of benign/covert traces that other researchers can use without running the generation pipeline.

## What This Repo Contains

- `routing/` — dead-drop routing, semantic encoding/decoding, namespace, feasibility logic, and routing priors.
- `dataset/` — interaction trace schemas and conversion utilities.
- `semantic_reference/` — semantic feature reference implementation used by semantic adversaries.
- `features/` — behavioral and routing feature extractors used by adversarial detectors.
- `scripts/` — trace generation, ablation, full evaluation, baseline, and dataset export entrypoints.
- `docs/` — threat model, architecture, evaluation notes, benchmark specification, and freeze documentation.
- `datasets/deploystega_bench_public_20260606/` — public DeployStega-Bench release.
- `experiments/freeze_final_payload_overlay_20260604/` — final frozen evaluation summary artifacts.
- `experiments/baseline_tests_freeze_20260604_155107/` — baseline comparison artifacts.
- `tests/` — unit tests for dataset conversion, feature extraction, and benchmark export.
- `behavioral_priors.json` — empirical behavioral prior artifact used by generation scripts.

## DeployStega-Bench

The public benchmark release is at:

```text
datasets/deploystega_bench_public_20260606/
```

It contains:

- `benign_traces/*.jsonl` — one benign sender-side trace per file.
- `covert_traces/*.jsonl` — one covert sender-side trace per file.
- `receiver_traces/*.jsonl` — auxiliary receiver-side verification metadata paired by covert trace id.
- `interaction_dataset_shards/*.jsonl` — one-line-per-user aggregate view, sharded for GitHub-friendly storage.
- `dataset_index.json` — label counts, split assignments, schema, file index, and receiver pairing metadata.

The primary evaluation-compatible inputs are `benign_traces/` and `covert_traces/`. Receiver traces are provided for protocol/reliability analysis and should not be used as detector features.

See `docs/DeployStega-Bench.md` for the full dataset specification.

## Reconstruct The Aggregate View

The aggregate interaction dataset is sharded. To reconstruct a single JSONL file locally:

```bash
cat datasets/deploystega_bench_public_20260606/interaction_dataset_shards/*.jsonl \
  > interaction_dataset.jsonl
```

## Run Tests

```bash
python3 -m unittest discover tests
```

## Run Adversarial Evaluation On The Public Dataset

```bash
python3 scripts/adversarial_evaluation.py \
  --benign-dir datasets/deploystega_bench_public_20260606/benign_traces \
  --covert-dir datasets/deploystega_bench_public_20260606/covert_traces \
  --features cross \
  --classifier rf \
  --output-dir results/public_cross_rf
```

## Generate A New Benchmark Release

```bash
python3 scripts/export_open_dataset.py \
  --benign-dir path/to/benign_traces \
  --covert-dir path/to/covert_traces \
  --receiver-dir path/to/receiver_traces \
  --structural-parity-manifest path/to/manifest.json \
  --out-dir datasets/deploystega_bench_public_YYYYMMDD \
  --interaction-shard-max-bytes 5000000 \
  --split-fracs 0.7,0.15,0.15
```

## Research Validity Notes

- Do not tune generator or detector behavior on held-out final evaluation text.
- Keep public benchmark data separate from private final evaluation splits.
- Treat labels, receiver verification metadata, filenames, and source/debug metadata as non-feature fields.
- Use `dataset_index.json` for auditability and split assignments.

## Legacy Runtime Notes

Older interactive dead-drop resolver experiments are still supported through:

```bash
python3 -m scripts.build_snapshot
python3 -m scripts.interactive_dead_drop
```

Those scripts require a GitHub account and token with access to the target repository. DeployStega is a research artifact, not a production messaging system, and does not guarantee delivery.

## License

Research use only. See repository license information for details.
