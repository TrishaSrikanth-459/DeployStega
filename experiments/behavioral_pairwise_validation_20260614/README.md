# Behavioral And Pairwise Receiver Validation (2026-06-14)

This folder contains compact summaries for the behavioral-only follow-up experiments. Semantic/BERT results were not rerun here because the goal was to validate receiver-event generation, sender/receiver coupling risk, and generated-behavior realism.

## What Changed

- Receiver traces are now materialized as timestamped event logs, not decode-summary metadata.
- Receiver payload reads use explicit payload markers when available.
- Receiver cover traffic is generated from public benign traces, with benign-sourced decoy browsing to reduce pairwise coupling signatures.
- The independent behavioral generator now has a coherent empirical-path mode that preserves state/timing/revisit correlations while resampling artifact identities within class.
- Pairwise lag computation was optimized so large receiver-cover traces can be evaluated without quadratic blow-ups.
- The full-size pairwise validation uses 2,900 generated sender traces and 2,900 materialized receiver event logs. Receiver logs are generated from payload markers plus real public-benign background/decoy events; they are not independently observed receiver telemetry.

## Key Results

- Coherent behavioral diagnostic: all 5 seeds below AUC 0.65; max AUC 0.5246, mean AUC 0.4867.
- Pairwise receiver diagnostic, 500 traces at 16 bits/trace: AUC 0.5693, verification 1.0.
- Full-size pairwise receiver diagnostic, 2,900 traces at 32 bits/trace: AUC 0.5721, verification 1.0.
- Pairwise receiver diagnostic, 32 bits/trace with public-benign decoy cover: all 5 seeds below AUC 0.65; max AUC 0.6036, mean AUC 0.5890, verification 1.0.
- Capacity sweep with fixed public-benign receiver cover: 8, 16, and 32 bits/trace are below AUC 0.65; 64 and 128 bits/trace exceed the threshold.

## Interpretation

The behavioral generator issue was caused by iid marginal sampling that broke real trace correlations. The fix is not to claim arbitrary capacity is safe; the defensible point under the pairwise adversary is approximately 32 bits/trace with the current public-benign receiver cover policy.

## Files

- `behavioral_confirmatory_summary.json`
- `full_pairwise_2900_32bit_summary.json`
- `pairwise_500_2byte_summary.json`
- `pairwise_32bit_benign_decoy_confirmatory_summary.json`
- `capacity_pairwise_benign_decoy_sweep_summary.json`
- `combined_summary.json`
