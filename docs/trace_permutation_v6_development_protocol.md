# Trace-permutation v6 leakage-safe development protocol

Status: locked before the first v6 development rerun. This protocol does not
change or replace the observed v5 development results from GitHub Actions run
`31915191847`.

The machine-checked record is
`docs/preregistration_trace_permutation_v6_leakage_safe_development.json`.

## Purpose

The v5 leakage audit found two prospective detector-boundary defects:

1. detector files were grouped by actor only, allowing one repository to cross
   fit/validation/test in some seeds; and
2. the engineered feature schema was constructed from fit plus validation.

V6 changes only those evaluation mechanics. It does not filter observations,
change the encoder, alter payloads, weaken the capacity budget, change seeds,
or reinterpret the locked v5 equivalence decision.

## Frozen v6 development analysis

- Inputs: immutable v5 development release
  `trace-permutation-v3-development-v5-31901613640`.
- Input archive SHA-256:
  `0164f83cce6f74ca6273108b84613896db3c04e2726fb850a145f658db74e507`.
- Capacities: 32, 64, 128, and 256 useful payload bits.
- Arms: `no_payload` and `deploystega` only. This remains an explicitly
  incomplete development diagnostic and is not the final five-arm experiment.
- Observer views: `raw` and `drop_lm_length`.
- Seeds: 42, 43, 44, 45, and 46.
- Detector: cross-feature random forest with the existing frozen
  hyperparameters and immutable GPT-2/MiniLM revisions.
- Equivalence region: the existing locked AUC interval `[0.45, 0.55]`; it is
  not modified after observing v5.

## Leakage controls

- Split groups are connected components in the actor-repository bipartite
  graph. Benign/covert rows with the same carrier filename are forcibly joined
  into the same component.
- Actor, repository, source-event, and carrier intersections across
  fit/validation/test are fatal.
- Exact normalized-text intersections are recorded but are not fatal inside
  this paired experiment. Their file-presence counts must be exactly balanced
  between labels inside every partition or the evaluation fails. Each
  benign/covert carrier pair has the same text multiset, so recurrent public
  phrases cannot identify a label. Cross-window corpus text separation remains
  enforced by the locked five-token-shingle Jaccard rule.
- All data-dependent feature coordinates are learned from fit only.
  Validation calibrates thresholds; test is evaluated once.
- Paired score comparisons use carrier filename as the observation identity
  and connected component as the bootstrap group, preventing collisions when
  one component contains multiple actors.

## Evidence labels

All v6 outputs must state `development_only`, `paper_claim_eligible=false`, and
`final_partition_acquired=false`. The new final corpus must not be acquired
until this development repair passes its audits and the complete five-arm
capacity-matched matrix exists.
