# Freeze Final Payload Overlay Results - 2026-06-04

This folder is the clean freeze snapshot for the hard-negative selection full evaluation plus the corrected non-BERT payload-overlay ablation rerun.

## Source Runs

- Full evaluation run: `experiments/full_eval_hardneg_selection_20260603_204323`
- Corrected non-BERT ablation run: `experiments/full_eval_hardneg_selection_20260603_204323/ablation_payload_overlay_20260604_140957`

## Headline Metrics

- Decode verification: `2900/2900` = `1.0`
- Smoke semantic source AUC: `0.5563994351075282`
- Full semantic source AUC: `0.5253134518357102`
- BERT semantic AUC: `0.4862575`

## Corrected Non-BERT AUCs

- `behavioral_only_rf`: ROC AUC `0.5000`, actual FPR `0.0057`, TPR `0.0057`
- `semantic_only_rf`: ROC AUC `0.5726`, actual FPR `0.0345`, TPR `0.1115`
- `baseline_cross_rf`: ROC AUC `0.5785`, actual FPR `0.0379`, TPR `0.1207`
- `baseline_cross_lr`: ROC AUC `0.5681`, actual FPR `0.0690`, TPR `0.1230`
- `baseline_cross_svm`: ROC AUC `0.4275`, actual FPR `0.0000`, TPR `0.0000`

## Validity Notes

- The source diagnostic JSON files in this folder are sanitized: raw benign/covert examples and top lexical terms are omitted.
- The corrected non-BERT rerun uses `--structural-parity --parity-text-mode payload_overlay`.
- `payload_overlay` keeps the benign carrier trace intact and overlays only actual covert payload chunks onto the matched covert side, avoiding the earlier generated-pool diagnostic artifact.
