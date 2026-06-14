# Paper Review Response Status (2026-06-14)

This note tracks the concrete fixes made in response to the paper review concerns. It is intentionally concise and points to code/result artifacts rather than duplicating raw logs.

## Addressed Issues

### Trace Count Reconciliation

The paper now distinguishes the full payload-overlay evaluation from the public benchmark release:

- Full classifier dataset: 2,900 covert overlay traces + 2,900 matched benign carrier traces = 5,800 labeled traces.
- Public DeployStega-Bench release: 500 benign sender traces + 500 covert sender traces + 500 paired receiver metadata records.

### Behavioral AUC Under Structural Parity

The paper now states that behavioral AUC = 0.50 under overlay is expected by construction and should not be read as standalone proof that the generator works.

A separate generated-behavior diagnostic was added:

- Code: `scripts/behavioral_prior_validation.py --mode coherent_markov`
- Result folder: `experiments/behavioral_pairwise_validation_20260614/`
- Result: max AUC 0.5246, mean AUC 0.4867 across five seeds.

### Sender--Receiver Pairwise Detector

A first-class joint pairwise adversary was added for dead-drop coupling risk.

- Code: `scripts/pairwise_coupling_detector.py`
- Receiver materialization: `scripts/materialize_receiver_event_logs.py`
- Features: shared artifact overlap, sender/receiver shared fractions, low-traffic shared-artifact weight, nearest sender-to-receiver timing lag.
- Full-size result: 2,900 generated sender traces paired with 2,900 materialized receiver event logs at 32 bits/trace; pairwise AUC 0.5721 and verification 1.0.
- Confirmatory seed sweep: 32 bits/trace, public-benign receiver cover, five smaller runs all below AUC 0.65; max AUC 0.6036, mean AUC 0.5890, verification 1.0.
- Validity note: receiver event logs are generated from explicit payload markers plus real public-benign background/decoy events. They are not independently observed receiver telemetry.

### Threshold-Degenerate Epsilon

The paper now reports the cross-layer SVM epsilon as `N/A` and describes it as threshold-degenerate rather than indistinguishable. AUC remains the primary threshold-free metric.

### Capacity Numbers

The paper now includes both raw benchmark capacity and a pairwise capacity-security sweep.

- Raw public benchmark median: 336 bits/trace.
- Pairwise-safe conservative operating point under current receiver-cover policy: 32 bits/trace.
- Capacity sweep: 8, 16, and 32 bits/trace remain below AUC 0.65; 64 and 128 bits/trace exceed the threshold.

### DP Analogy

The paper now frames epsilon as an empirical hypothesis-testing log-ratio, not a differential privacy guarantee. It explicitly states that there is no DP mechanism, budget, or composition theorem.

### Related Work Freshness

The related work now includes modern secure steganography and AI-control/collusion framing, including Meteor, minimum-entropy-coupling steganography, Discop, and AI-control/secret-collusion monitoring work.

## Result Artifact Map

- Main frozen payload-overlay results: `experiments/freeze_final_payload_overlay_20260604/`
- Baseline comparison results: `experiments/baseline_tests_freeze_20260604_155107/`
- Behavioral/pairwise follow-up results: `experiments/behavioral_pairwise_validation_20260614/`

## Important Validity Note

The behavioral/pairwise follow-up did not rerun semantic/BERT evaluation. It only addresses behavior generation, receiver event materialization, pairwise sender--receiver coupling, and behavioral capacity tradeoffs.
