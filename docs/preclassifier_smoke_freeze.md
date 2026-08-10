# Preclassifier-Normalized Selection Smoke Freeze (2026-06-03)

> Historical version-1 diagnostic. Protocol-v2 evaluation selects the observer
> view explicitly with `--preclassifier-normalization`; environment-gated
> normalization must not be used for matched comparisons.

This freeze captures the selection-based semantic smoke path plus an env-gated pre-classifier normalization diagnostic.

Run mode:

```bash
STEGO_PRECLASSIFIER_NORMALIZATION=drop_lm_length \
  python scripts/run_selection_smoke.py \
  --benign-eval-dir experiments/_compat_inputs/issue_only_benign_traces \
  --output-root experiments/<run_id> \
  --num-traces 16 \
  --max-eval-files 40 \
  --normalized-events-per-file 2 \
  --length-tolerance 0.30 \
  --max-chunks-per-source 4
```

Confirmed valid smoke passes on the traceGenerator VM:

| Seed | AUC | Permutation p-value | Matched pairs | Fair eval | Length confounded |
| --- | ---: | ---: | ---: | --- | --- |
| 42 | 0.572265625 | 0.4995004995004995 | 40 | true | false |
| 44 | 0.5625 | 0.5814185814185814 | 40 | true | false |
| 50 | 0.646484375 | 0.13386613386613386 | 40 | true | false |

The normalization is intentionally env-gated. Without `STEGO_PRECLASSIFIER_NORMALIZATION=drop_lm_length`, raw semantic LM/length features remained strongly distinguishable in smoke tests.

The normalizer drops raw LM/length/count source-tell columns before RF training: `ppl_*`, `kl_*`, character/token/count columns, and pair-count features. Remaining evaluation uses pair-embedding geometry features only.
