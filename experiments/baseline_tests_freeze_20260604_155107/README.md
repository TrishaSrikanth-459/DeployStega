# DeployStega Baseline Tests Freeze 20260604

This folder contains the finalized baseline-test metrics and compact artifacts from the DeployStega freeze run on the traceGenerator VM.

## Summary

| Baseline / Adversary | Classifier | Features | ROC AUC | Validation FPR | Validation TPR | Actual FPR | TPR | Epsilon |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| TS-CNN adversary | ts_cnn | semantic | 0.401323 | 0.0200 | 0.1480 | 0.3600 | 0.1890 | -0.6444 |
| NLS/Huffman-GPT2 covert baseline | rf | cross | 1.000000 | 0.0000 | 1.0000 | 0.0000 | 0.9977 | 13.8132 |

## Interpretation Notes

- The NLS/Huffman-GPT2 covert baseline was highly detectable under the cross-feature RF adversarial evaluation.
- The TS-CNN adversary ROC AUC is below 0.5, but its deployed threshold missed the target FPR badly (`target_fpr=0.05`, `actual_fpr=0.36`), so treat it as an adversary-calibration artifact rather than evidence that the baseline is robust.
- The generated NLS sender trace corpus was not committed here because it is an intermediate artifact with 2,900 JSONL files totaling about 374 MB. The compact metrics/artifacts needed to document the result are included; raw logs and fitted model pickles are intentionally omitted.

## Included Artifacts

- `ts_cnn_adversary/results.json`
- `ts_cnn_adversary/test_scores.csv`
- `ts_cnn_adversary/validation_scores.csv`
- `ts_cnn_adversary/roc_curve.png`
- `ts_cnn_adversary/split_manifest.json`
- `nls_covert/covert_baseline_summary.json`
- `nls_covert/nls_eval_cross_rf/results.json`
- `nls_covert/nls_eval_cross_rf/test_scores.csv`
- `nls_covert/nls_eval_cross_rf/validation_scores.csv`
- `nls_covert/nls_eval_cross_rf/roc_curve.png`
- `nls_covert/nls_eval_cross_rf/feature_vectors.npz`
- `nls_covert/nls_eval_cross_rf/feature_schema.json`
- `nls_covert/nls_eval_cross_rf/split_manifest.json`

## Source Run

Remote source path at capture time:

`/home/azureuser/DeployStega_freeze_20260603/experiments/baseline_tests_freeze_20260604_155107`
