# Results Summary

This repository contains frozen result artifacts rather than a live leaderboard. The main result folders are:

- `experiments/freeze_final_payload_overlay_20260604/`
- `experiments/baseline_tests_freeze_20260604_155107/`

## Final Frozen Evaluation Snapshot

See:

```text
experiments/freeze_final_payload_overlay_20260604/metrics_summary.json
```

This folder contains compact metrics, quality reports, source diagnostics, and ablation summaries for the frozen payload-overlay evaluation.

## Baseline Comparison Snapshot

See:

```text
experiments/baseline_tests_freeze_20260604_155107/README.md
```

The baseline snapshot keeps compact metrics and plots while omitting raw execution logs, intermediate trace corpora, and serialized fitted models.

## Public Benchmark Dataset

See:

```text
datasets/deploystega_bench_public_20260606/
```

The release includes 500 benign traces, 500 covert traces, 500 paired receiver metadata files, and 99,084 total interaction events. The primary detector inputs are `benign_traces/` and `covert_traces/`.

## Behavioral And Pairwise Receiver Validation

See:

```text
experiments/behavioral_pairwise_validation_20260614/README.md
```

This compact follow-up snapshot addresses generated-behavior validity, sender--receiver pairwise coupling, and capacity-vs-pairwise-AUC tradeoffs. It includes a full-size 2,900-pair behavioral pairwise validation at 32 bits/trace with AUC 0.5721 and verification 1.0. It does not rerun semantic/BERT evaluation, and the receiver event logs in this follow-up are materialized from payload markers plus real public-benign cover rather than independently observed receiver telemetry.
