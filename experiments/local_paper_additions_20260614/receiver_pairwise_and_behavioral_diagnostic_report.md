# Receiver Pairwise and Behavioral Generator Diagnostics

## BigQuery/GCP receiver log check

Authenticated to project `deploystega` and inspected BigQuery job history plus the project GCS export bucket. Inventory saved at `experiments/local_paper_additions_20260614/gcp_receiver_log_inventory.json`. The project contains historical GH Archive extraction jobs and exported corpus shards, but no persistent BigQuery table containing DeployStega receiver event logs. The receiver-side gap was in the DeployStega generator/release format: receiver JSONL files contained decode metadata only, not timestamped receiver events.

## Receiver event materialization

Materialized receiver event logs from the public covert sender traces so the pairwise detector can run on actual timestamped events. Receiver traces include benign-style background receiver activity plus reads of sender payload-bearing artifacts.

- Receiver event logs: `experiments/local_paper_additions_20260614/pairwise_receiver_events_from_public/receiver_events/`
- Materialization report: `experiments/local_paper_additions_20260614/pairwise_receiver_events_from_public/materialize_receiver_events_report.json`
- Pairwise detector results: `experiments/local_paper_additions_20260614/pairwise_receiver_events_from_public/pairwise_results.json`

## Pairwise detector result

The pairwise sender/receiver detector is now running. On the materialized receiver traces, it finds strong sender-receiver coupling:

- Positive pairs: 500
- Negative shuffled pairs: 500
- Pairwise AUC: 0.946204

Main signal: true sender/receiver pairs share far more artifacts and have much tighter sender-to-receiver timing lags than shuffled pairs.

## Behavioral generator diagnosis

The previous AUC=0.9562 was not the same thing as the structural-parity evaluation. It measured an independent Markov/timing/revisit sampler that breaks whole-trace correlations.

Independent Markov diagnostic:

- Test AUC: 0.95623
- Root causes: median inter-event gaps too short, action/class entropy too high, max revisit and same-artifact-step fractions too low.

Template-bootstrap structural parity diagnostic:

- Test AUC: 0.51646
- Interpretation: this matches why earlier behavioral AUC was near 0.50; the evaluation preserves coherent benign trace skeletons rather than relying on the independent sampler.

## Code changes made

- `scripts/materialize_receiver_event_logs.py`: builds receiver-side event logs from sender traces.
- `scripts/pairwise_coupling_detector.py`: supports trace-envelope JSONL, filename normalization, and feature summaries.
- `scripts/generate_selection_traces.py`: future generated receiver traces are event logs rather than metadata-only summaries.
- `scripts/behavioral_prior_validation.py`: compares independent Markov vs structural template-bootstrap modes and records feature diagnostics.
