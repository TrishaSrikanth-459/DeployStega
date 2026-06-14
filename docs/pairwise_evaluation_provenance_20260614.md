# Pairwise Evaluation Provenance (2026-06-14)

This note records exactly what data was used for the pairwise sender--receiver behavioral validation.

## Verdict

- Dummy feature values: no. The pairwise detector computes co-access and timing features from JSONL event logs.
- Sender traces: real public benign GitHub trace skeletons with real benign GitHub edit bodies selected by the hard-negative codebook.
- Receiver traces: materialized event logs generated from explicit sender payload markers plus real public-benign background and decoy events.
- Independent observed receiver telemetry: no. No archived real receiver event-log table or full receiver telemetry export was found locally, in the GitHub repo, in BigQuery, or in the accessible GCS bucket.
- Full-size run: yes. The corrected run used 2,900 generated sender traces and 2,900 materialized receiver event logs, not the earlier smoke-sized 200/500-trace checks.

## Full-Size Result

- Result summary: `experiments/behavioral_pairwise_validation_20260614/full_pairwise_2900_32bit_summary.json`
- Scratch artifacts: `experiments/local_fix_loop_20260614/full_pairwise_2900_32bit_20260614_161957/`
- Capacity: 32 bits/trace
- Sender traces: 2,900
- Receiver event logs: 2,900
- Verification success rate: 1.0
- Pairwise AUC: 0.5721
- Positive pairs: 2,900
- Negative shuffled pairs: 2,900

## Data Audit

Checked locations:

- Local tracked datasets and experiment summaries in the repo.
- `experiments/freeze_final_payload_overlay_20260604/` compact freeze summary.
- BigQuery project `deploystega` accessible datasets.
- GCS bucket `gs://deploystegabucket/` accessible object names.

No independently observed receiver telemetry or full archived receiver event-log corpus was present. The accessible GCS objects are BigQuery result shards, and the visible BigQuery table is empty.

## Validity Wording

Use: "materialized receiver event logs" or "generated receiver protocol traces."

Do not use: "observed receiver telemetry" unless a real receiver event-log export is later recovered.
