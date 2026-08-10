# Protocol-v2 Reproducibility Guide

These are suggested commands. Run them only on authorized, test-owned data and
after reviewing every path. The repaired unit suite and pinned MEC round trip
have been executed; a fresh environment must still repeat the test and
static-validation gate before producing paper evidence.

## 1. Environment and tests

Use Python 3.11, matching CI.

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements-dev.txt
python3 -m compileall -q .
python3 -m pytest
```

After a successful dependency resolution, freeze the exact environment used by
the paper:

```bash
python3 -m pip freeze --all > requirements.lock
```

Commit that lock file before producing final experiment artifacts.

## 2. Build splits before codebooks or covert traces

For a public-corpus experiment, stream bounded GH Archive hours directly into
pseudonymized shards. Raw `.json.gz` archives are hashed while streaming and
are not retained. Use windows from one GitHub event-payload regime; do not span
the October 2025 payload reduction without a separate instrumentation stratum.

```bash
python3 scripts/collect_gharchive_corpus.py \
  --window codebook_train=2025-04-15=0 \
  --window development=2025-07-15=0 \
  --window evaluation=2025-08-15=0 \
  --output-root research_runs/gharchive_corpus_v1 \
  --minimum-events-per-trace 2 \
  --target-traces-per-window 500 \
  --seed 20260810

python3 scripts/audit_corpus_adequacy.py \
  --input-dir research_runs/gharchive_corpus_v1 \
  --codebook-end 2025-06-01T00:00:00Z \
  --development-end 2025-08-01T00:00:00Z \
  --minimum-traces-per-split 300 \
  --minimum-actors-per-split 300 \
  --minimum-repositories-per-split 300 \
  --report research_runs/gharchive_corpus_v1/corpus_adequacy.json
```

The audit exits with status 2 when a minimum is missed. Only then build the
portable split, including copied fit carriers and a fit-only codebook:

```bash
python3 scripts/build_research_splits.py \
  --input-dir research_runs/gharchive_corpus_v1 \
  --output-root research_runs/splits_v2 \
  --codebook-end 2025-06-01T00:00:00Z \
  --development-end 2025-08-01T00:00:00Z \
  --minimum-traces-per-split 300 \
  --minimum-actors-per-split 300 \
  --minimum-repositories-per-split 300

python3 scripts/validate_research_splits.py \
  --split-root research_runs/splits_v2 \
  --require-source-provenance \
  --report research_runs/splits_v2/validation_report.json
```

Stop if any actor, repository, text, manifest hash, or time-boundary check
fails. Do not weaken the validator to retain more samples.

## 3. Configure a controlled channel key

Set a fresh high-entropy value in the current shell or a local uncommitted
`.env`. Do not put the value in a command-line argument or result file.

```bash
export DEPLOYSTEGA_CHANNEL_KEY='replace-with-a-random-32-byte-or-longer-experiment-key'
export DEPLOYSTEGA_SEMANTIC_LM_REVISION='exact-40-character-gpt2-model-commit'
export DEPLOYSTEGA_SEMANTIC_EMBEDDING_REVISION='exact-40-character-embedding-model-commit'
```

Resolve and freeze those model commits before looking at evaluation outcomes.
They are passed explicitly to every raw semantic observer run and recorded in
the results; branch names such as `main` are rejected.

## 4. Generate sender traces without decoding them

Start with the development split:

```bash
python3 scripts/generate_selection_traces.py \
  --codebook-dir research_runs/splits_v2/codebook_train \
  --carrier-dir research_runs/splits_v2/development/carriers \
  --secrets-dir path/to/test_secrets \
  --output-dir research_runs/development_selection_v2 \
  --channel-id development-v2 \
  --split-validation-report research_runs/splits_v2/validation_report.json \
  --num-traces 25 \
  --max-secret-bytes 32 \
  --artifact-class PullRequest \
  --retrieval-mode hard-negative \
  --hard-negative-candidates 256
```

This command must report `decode_performed: false`. It writes receiver-allowed
session manifests separately from sender-private expected hashes.

## 5. Collect receiver observations

For operational evidence, use authorized test-owned accounts/repositories and
write exactly one receiver-observed JSONL event per scheduled slot, in session
order. Each observation needs timestamp, artifact class, identifier or URL, and
the observed semantic text.

Do not copy sender events and describe them as observed telemetry. To run an
explicit simulator sensitivity analysis instead:

```bash
python3 scripts/materialize_receiver_event_logs.py \
  --sender-dir research_runs/development_selection_v2/sender \
  --benign-dir research_runs/splits_v2/development/carriers \
  --session-manifest-dir research_runs/development_selection_v2/receiver_session_manifests \
  --output-dir research_runs/simulated_receiver_observations \
  --report research_runs/simulated_receiver_observations/report.json
```

That report is machine-labeled `simulation_sensitivity_only`.

## 6. Decode in an independent process

Single trace:

```bash
python3 scripts/decode_selection_trace.py \
  --codebook-dir research_runs/splits_v2/codebook_train \
  --observation-trace path/to/receiver_observations/trace_000000.jsonl \
  --session-manifest research_runs/development_selection_v2/receiver_session_manifests/trace_000000.session.json \
  --output research_runs/decoded/trace_000000.bin
```

Batch scoring, with expected hashes used only after each decoder call:

```bash
python3 scripts/score_selection_decodes.py \
  --codebook-dir research_runs/splits_v2/codebook_train \
  --observation-dir path/to/receiver_observations \
  --session-manifest-dir research_runs/development_selection_v2/receiver_session_manifests \
  --expectations research_runs/development_selection_v2/sender_private_expectations.json \
  --output research_runs/development_selection_v2/payload_manifest.json
```

## 7. Build exact carrier pairs

```bash
python3 scripts/build_structural_parity_dataset.py \
  --carrier-dir research_runs/splits_v2/development/carriers \
  --covert-dir research_runs/development_selection_v2/sender \
  --generation-summary research_runs/development_selection_v2/generation_summary.json \
  --session-manifest-dir research_runs/development_selection_v2/receiver_session_manifests \
  --out-root research_runs/development_selection_v2/paired
```

The builder fails if structure changes or text changes outside a scheduled
payload slot. It never performs post-hoc payload overlay.

## 8. Prepare and run the matched baseline matrix

Create every arm on the same carrier files, payload hashes, useful bit counts,
and slot budgets. Required primary arms are:

- no-payload control;
- random real-cover selection;
- DeployStega protocol v2;
- historical Huffman-GPT-2; and
- an executable minimum-entropy-coupling baseline.

Each payload arm must provide a `payload_manifest.json` with:

```json
{
  "records": [
    {
      "pair_id": "trace_000000",
      "payload_sha256": "...",
      "useful_payload_bits": 256,
      "payload_slots": 40,
      "decode_success": true
    }
  ]
}
```

Install the immutable MEC reference revision and produce the MEC arm with a
separate encode/decode process:

```bash
python3 -m pip install -r requirements-mec.txt
export DEPLOYSTEGA_MEC_KEY='replace-with-a-fresh-random-32-byte-or-longer-key'

python3 scripts/mec_baseline.py encode \
  --carrier-dir research_runs/splits_v2/development/carriers \
  --codebook research_runs/splits_v2/codebook_train/codebook_pool.jsonl \
  --payload-dir path/to/capacity_matched_payloads \
  --output-dir research_runs/mec/sender \
  --expectations research_runs/mec/sender_private_expectations.json \
  --slots 40 \
  --payload-bytes 32 \
  --seed 42

python3 scripts/mec_baseline.py decode \
  --covert-dir research_runs/mec/sender \
  --codebook research_runs/splits_v2/codebook_train/codebook_pool.jsonl \
  --expectations research_runs/mec/sender_private_expectations.json \
  --output research_runs/mec/payload_manifest.json \
  --seed 42
```

The MEC key stays out of manifests. The matrix accepts only the independent
decode manifest, and rejects any failed payload hash, unequal useful bits, or
unequal slot count.

Copy `experiments/matched_matrix.example.json`, replace every path and exact
implementation version, then run:

```bash
python3 scripts/run_matched_baselines.py \
  --matrix path/to/matched_matrix.json \
  --output-root research_runs/matched_baselines \
  --observer-views raw,drop_lm_length \
  --seeds 42,43,44,45,46 \
  --features cross \
  --classifier rf \
  --semantic-lm-revision "$DEPLOYSTEGA_SEMANTIC_LM_REVISION" \
  --semantic-embedding-revision "$DEPLOYSTEGA_SEMANTIC_EMBEDDING_REVISION"
```

The runner refuses missing primary arms, decode failures, unequal payloads,
unequal slot budgets, carrier differences, feature-schema differences, and
unmatched test observations.

## 9. Prospective capacity sweep

Create a complete matched matrix independently for every capacity. Then create:

```json
{
  "schema_version": 1,
  "settings": [
    {"useful_payload_bits": 32, "matrix": "matrices/32_bits.json"},
    {"useful_payload_bits": 64, "matrix": "matrices/64_bits.json"}
  ]
}
```

Run:

```bash
python3 scripts/run_capacity_matrix.py \
  --capacity-manifest path/to/capacity_manifest.json \
  --output-root research_runs/capacity \
  --seeds 42,43,44,45,46 \
  --semantic-lm-revision "$DEPLOYSTEGA_SEMANTIC_LM_REVISION" \
  --semantic-embedding-revision "$DEPLOYSTEGA_SEMANTIC_EMBEDDING_REVISION"
```

`capacity_detectability_sweep.py` remains available only for post-hoc
diagnostics and labels its output as unsuitable for capacity claims.

## 10. Behavioral and pairwise diagnostics

Primary independent hierarchical behavioral sampler using the three locked
chronological partitions directly:

```bash
python3 scripts/behavioral_prior_validation.py \
  --fit-dir research_runs/splits_v2/codebook_train/carriers \
  --validation-dir research_runs/splits_v2/development/carriers \
  --test-dir research_runs/splits_v2/evaluation/carriers \
  --mode hierarchical_semi_markov \
  --profile-strength 0.8 \
  --equivalence-margin 0.05 \
  --minimum-test-groups 300 \
  --out-dir research_runs/behavior_hierarchical_v3
```

Replay controls may be run with `empirical_path_replay_control` or
`template_bootstrap_control`, but their reports explicitly reject generator
claims.

The report calls equivalence only when the 95% source-group bootstrap AUC CI
is wholly inside `[0.45, 0.55]` and the independent-group minimum is met.
Nonsignificance is never substituted for equivalence.

The corrected pairwise endpoint consumes a provenance-bound matched-dyad
manifest. Each match set must contain one covert dyad and one legitimate benign
collaborator dyad from the same repository, time window, permission profile,
activity-volume tolerance, and artifact-popularity tolerance:

```bash
python3 scripts/matched_pairwise_detector.py \
  --manifest path/to/matched_dyads.json \
  --activity-ratio-tolerance 1.25 \
  --popularity-ratio-tolerance 1.25 \
  --minimum-test-match-sets 30 \
  --out research_runs/matched_pairwise.json
```

It reports all features, each feature group alone, and leave-one-group-out
ablations for activity, artifact overlap, timing, and rare-artifact weighting.
The legacy correct-versus-random-receiver endpoint is diagnostic only.

For observed evidence, first build a schema-v2 authorization manifest bound to
the exact trace directories. Build it only after collection is complete (later
file changes invalidate its hashes):

```bash
python3 scripts/build_observation_manifest.py \
  --sender-dir path/to/observed_sender_traces \
  --receiver-dir path/to/observed_receiver_traces \
  --output research_runs/observed_receiver_manifest.json \
  --owner 'test-account owner' \
  --authorization-basis 'controlled, test-owned research' \
  --scope 'named test-owned repositories and accounts' \
  --approval-reference 'reviewed authorization record' \
  --collector 'collector name' \
  --collector-version 'exact version or commit' \
  --collector-sha256 '64-character lowercase SHA-256' \
  --collection-window 'start/end timestamps' \
  --clock-source 'platform UTC' \
  --export-method 'authenticated audit export' \
  --attest-no-copied-sender-events \
  --attest-no-simulator-outputs

python3 scripts/matched_pairwise_detector.py \
  --manifest path/to/observed_matched_dyads.json \
  --out research_runs/pairwise_observed.json
```

Schema 2 records structured authorization/collection metadata, a collector
hash, per-file hashes/timestamps/event counts, directory hashes, and explicit
anti-simulation attestations. It documents an assertion; it does not
independently prove that the assertion is truthful.

Observed matched-dyad evaluation has an additional fail-closed gate. Start
from `docs/templates/permission_audit_v1.example.json` and
`docs/templates/matched_dyad_plan_v1.example.json`. A human reviewer must bind
the permission ledger to an authenticated collaborator/permission export and
confirm that the benign dyads are legitimate collaborators—not simulated
receivers. Then build the byte-bound evaluator manifest:

```bash
python3 scripts/build_matched_dyad_manifest.py \
  --plan path/to/matched_dyad_plan.json \
  --permission-audit path/to/permission_audit.json \
  --observation-manifest research_runs/observed_receiver_manifest.json \
  --sender-dir path/to/observed_sender_traces \
  --receiver-dir path/to/observed_receiver_traces \
  --popularity-reference-dir path/to/fit_only_popularity_reference \
  --output research_runs/observed_matched_dyads.json
```

The builder and evaluator both reject dyad traces outside the validated
telemetry directories, events outside the common time window, an unbound
popularity reference, repository or identity leakage across split groups, and
any mismatch between the plan and permission ledger. They cannot obtain or
truthfully sign the human authorization record on the researcher's behalf.

If optional BERT ablations are enabled, also pass an immutable Hugging Face
commit through `--bert-model-revision`; the runner refuses a moving default
revision.

## 11. Final release gate

After committing the exact code/configuration and finishing the runs, bind the
result directories to that clean commit and installed environment:

```bash
python3 scripts/write_research_run_manifest.py \
  --artifact research_runs/splits_v2/validation_report.json \
  --artifact research_runs/matched_baselines \
  --artifact research_runs/capacity \
  --output research_runs/research_run_manifest.json
```

Do not use `--allow-dirty` for paper results.

Do not update paper tables until all of these pass:

- full pytest suite and static compilation;
- split validation with zero prohibited overlap;
- independent no-loss decoder tests;
- actual receiver decode scoring;
- complete matched baseline matrix under both observer views;
- prospective capacity matrices;
- five or more frozen seeds;
- group-level confidence intervals and paired AUC differences; and
- a versioned dataset release that does not overwrite the historical v1 data.
