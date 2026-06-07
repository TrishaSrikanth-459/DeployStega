# Reproducibility Guide

This guide documents the fastest way to inspect, test, and reuse the current DeployStega research artifact.

## 1. Set Up

```bash
git clone https://github.com/TrishaSrikanth-459/DeployStega.git
cd DeployStega
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Some semantic-adversary paths use heavyweight NLP dependencies (`torch`, `transformers`, `sentence-transformers`). Lightweight dataset export tests do not require running model inference.

## 2. Run Smoke Tests

```bash
python3 -m unittest discover tests
```

Several older test files are pytest-style function tests. They can be run directly with:

```bash
PYTHONPATH=. python3 tests/test_behavioral_feature_extractors.py
```

## 3. Inspect The Public Benchmark

```bash
python3 - <<'PY'
import json
from pathlib import Path
root = Path('datasets/deploystega_bench_public_20260606')
index = json.loads((root / 'dataset_index.json').read_text())
print(index['label_counts'])
print(index['num_events'])
print(len(index['receiver_trace_index']))
PY
```

## 4. Reconstruct Aggregate Interaction Logs

```bash
cat datasets/deploystega_bench_public_20260606/interaction_dataset_shards/*.jsonl \
  > interaction_dataset.jsonl
```

## 5. Evaluate The Public Dataset

```bash
python3 scripts/adversarial_evaluation.py \
  --benign-dir datasets/deploystega_bench_public_20260606/benign_traces \
  --covert-dir datasets/deploystega_bench_public_20260606/covert_traces \
  --features cross \
  --classifier rf \
  --output-dir results/public_cross_rf
```

## 6. Research Validity Notes

- Do not optimize generator behavior on held-out final evaluation text.
- Do not train detectors on labels, filenames, receiver verification metadata, or source/debug fields.
- Treat `receiver_traces/` as protocol/reliability metadata, not detector input.
- Use `dataset_index.json` for split assignments and trace accounting.
