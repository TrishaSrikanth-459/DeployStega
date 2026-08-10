# Results Summary

> **Historical version-1 artifacts:** these results are retained for audit and
> must not be used as current evidence. See `docs/claims_evidence_matrix.md`.

This repository contains frozen result artifacts rather than a live leaderboard. The main result folders are:

- `experiments/freeze_final_payload_overlay_20260604/`
- `experiments/baseline_tests_freeze_20260604_155107/`

## Historical Frozen Evaluation Snapshot

See:

```text
experiments/freeze_final_payload_overlay_20260604/metrics_summary.json
```

This folder contains compact metrics, quality reports, source diagnostics, and ablation summaries for the frozen payload-overlay evaluation.

## Invalidated Baseline Comparison Snapshot

See:

```text
experiments/baseline_tests_freeze_20260604_155107/README.md
```

The comparison used unmatched preprocessing and included a baseline-specific
semantic type in detector features. Its headline comparison is invalidated.

## Public Benchmark Dataset

See:

```text
datasets/deploystega_bench_public_20260606/
```

The release includes 500 benign traces, 500 covert traces, 500 paired receiver metadata files, and 99,084 total interaction events. The primary detector inputs are `benign_traces/` and `covert_traces/`.

## Simulation-Only Behavioral And Pairwise Snapshot

See:

```text
experiments/behavioral_pairwise_validation_20260614/README.md
```

The AUC and capacity values in this folder were produced under a synthetic
receiver policy. They are sensitivity diagnostics, not observed coordination,
operational decode, or safe-capacity evidence.
