# Local Paper-Addition Experiments (2026-06-14)

These results were produced locally from files currently committed in the repository. They avoid held-out/final text inspection and do not expose raw secrets.

## Pairwise sender-receiver coupling
Status: `insufficient_data`.
Reason: no receiver event traces found in datasets/deploystega_bench_public_20260606/receiver_traces; metadata-only receiver records are insufficient for pairwise co-access/timing detection
Valid pairwise co-access/timing detection requires receiver event logs with timestamps and artifact identifiers; the public release currently contains receiver metadata only.

## Fully generated behavioral validation
Status: `complete` for a dependency-free behavior-only Markov/timing/revisit diagnostic learned from public benign traces.
Test AUC: `0.9562`; at target FPR 0.05, test FPR `0.0577` and TPR `0.7188`.
Interpretation: the lightweight generator diagnostic is highly distinguishable. This supports keeping the paper language conservative: the payload-overlay behavioral AUC=0.50 is a structural-parity control, not proof that the generator itself is behaviorally indistinguishable.

## Capacity
Verified records: `500/500`; total payload bits: `178072`; total payload bytes: `22259`.
Median bits/trace: `336.0`; IQR `264.0`-`458.0`; max `640.0`.

## Capacity-detectability sweep
Status: `complete` as a post-hoc sweep over frozen classifier scores and the public metadata overlap. It does not retrain adversaries.
- `baseline_cross_lr` overlap `144` covert traces; score-vs-bits Pearson `-0.016`; bins: 128-240 bits: AUC 0.529, 240-312 bits: AUC 0.603, 312-442 bits: AUC 0.558, 442-640 bits: AUC 0.551.
- `baseline_cross_rf` overlap `144` covert traces; score-vs-bits Pearson `-0.015`; bins: 128-240 bits: AUC 0.522, 240-312 bits: AUC 0.526, 312-442 bits: AUC 0.659, 442-640 bits: AUC 0.628.
- `baseline_cross_svm` overlap `144` covert traces; score-vs-bits Pearson `0.011`; bins: 128-240 bits: AUC 0.456, 240-312 bits: AUC 0.420, 312-442 bits: AUC 0.410, 442-640 bits: AUC 0.479.
- `behavioral_only_rf` overlap `144` covert traces; score-vs-bits Pearson `-0.051`; bins: 128-240 bits: AUC 0.495, 240-312 bits: AUC 0.515, 312-442 bits: AUC 0.495, 442-640 bits: AUC 0.487.
- `semantic_only_rf` overlap `144` covert traces; score-vs-bits Pearson `-0.040`; bins: 128-240 bits: AUC 0.608, 240-312 bits: AUC 0.530, 312-442 bits: AUC 0.561, 442-640 bits: AUC 0.570.

## Threshold audit
Status: `complete`. Epsilon is treated as null when TPR=FPR=0, because that is threshold degeneracy rather than indistinguishability.
- `baseline_cross_lr` AUC `0.5681`, threshold FPR `0.0690`, TPR `0.1230`, flags: none.
- `baseline_cross_rf` AUC `0.5785`, threshold FPR `0.0379`, TPR `0.1207`, flags: none.
- `baseline_cross_svm` AUC `0.4275`, threshold FPR `0.0000`, TPR `0.0000`, flags: operating_point_single_class, epsilon_zero_is_degenerate_not_indistinguishable, auc_below_random_check_score_orientation.
- `behavioral_only_rf` AUC `0.5000`, threshold FPR `0.0057`, TPR `0.0057`, flags: none.
- `semantic_only_rf` AUC `0.5726`, threshold FPR `0.0345`, TPR `0.1115`, flags: none.
- `semantic_bert` AUC `0.4863`, threshold FPR `0.0120`, TPR `0.0210`, flags: auc_below_random_check_score_orientation.
- `ts_cnn_adversary` AUC `0.4013`, threshold FPR `0.3600`, TPR `0.1890`, flags: auc_below_random_check_score_orientation, test_fpr_far_from_target.

## Recommended paper action
Do not claim behavioral-generator indistinguishability without receiver event logs and a stronger fully generated evaluation. The current paper should present structural parity as a controlled semantic-evaluation protocol and list pairwise coupling plus fully generated behavior as explicit future/required stress tests.
