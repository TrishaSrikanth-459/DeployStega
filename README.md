# DeployStega

DeployStega is a research framework for studying **covert communication in GitHub-like activity traces** under behavioral, routing, semantic, and cross-layer adversaries. The project models adversary-visible platform logs, generates benign and covert traces, and evaluates whether detectors can distinguish covert activity from ordinary developer behavior.

The repository also includes **DeployStega-Bench**, a static benchmark dataset of benign/covert traces that other researchers can use without running the generation pipeline.

## Highlights

- End-to-end trace generation and adversarial evaluation pipeline.
- Behavioral, routing, semantic, and cross-layer detector support.
- Public benchmark release with 1,000 labeled traces and paired receiver metadata.
- Frozen experiment summaries, baseline comparisons, and behavioral/pairwise validation summaries for reproducibility.
- Unit tests and documentation for dataset export and feature extraction.

## What This Repo Contains

- `routing/` — dead-drop routing, semantic encoding/decoding, namespace, feasibility logic, and routing priors.
- `dataset/` — interaction trace schemas and conversion utilities.
- `semantic_reference/` — semantic feature reference implementation used by semantic adversaries.
- `features/` — behavioral and routing feature extractors used by adversarial detectors.
- `scripts/` — trace generation, ablation, full evaluation, baseline, and dataset export entrypoints.
- `docs/` — threat model, architecture, evaluation notes, reproducibility guide, benchmark specification, and freeze documentation.
- `datasets/deploystega_bench_public_20260606/` — public DeployStega-Bench release.
- `experiments/freeze_final_payload_overlay_20260604/` — final frozen evaluation summary artifacts.
- `experiments/baseline_tests_freeze_20260604_155107/` — baseline comparison artifacts.
- `experiments/behavioral_pairwise_validation_20260614/` — behavioral generator, sender--receiver pairwise, and capacity tradeoff summaries.
- `tests/` — unit tests for dataset conversion, feature extraction, and benchmark export.
- `behavioral_priors.json` — empirical behavioral prior artifact used by generation scripts.

## Installation

```bash
git clone https://github.com/TrishaSrikanth-459/DeployStega.git
cd DeployStega
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

For a shorter setup path focused only on dataset inspection, the standard library is enough to read the JSON/JSONL release files. Full semantic evaluation requires the NLP dependencies listed in `requirements.txt`.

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

## Documentation

- `docs/DeployStega-Bench.md` — benchmark dataset specification.
- `docs/reproducibility.md` — setup, validation, and reuse guide.
- `docs/results_summary.md` — frozen result artifact map.
- `docs/paper_review_response_20260614.md` — concise map from paper-review concerns to code/results fixes.
- `docs/threat_model.md` — adversary assumptions and security framing.
- `docs/architecture_overview.md` — system architecture.
- `SECURITY.md` — responsible-use and security reporting guidance.
- `CONTRIBUTING.md` — contribution and research-validity expectations.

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

## Responsible Use

DeployStega is intended for controlled research and educational use. Do not use it to deploy covert communication systems in production or to conduct unauthorized activity. See `SECURITY.md` for responsible-use guidance.

## Citation

If you use DeployStega or DeployStega-Bench in research, cite the repository metadata in `CITATION.cff`.

## License

Research use only. See `LICENSE` for details.
