# NeurIPS repair status — 2026-08-10

## Outcome

The code-level design defects are repaired, a new public corpus was acquired,
and the behavioral generator was evaluated under a preregistered untouched
final test. The new generator is much less detectable than the original
first-order Markov generator, but equivalence to real benign behavior is **not
demonstrated**. Observed pairwise deployment evidence is also not available.
Neither result may be described as solved in the paper.

## New final corpus

The corpus was streamed from GH Archive without persisting raw hourly archives.
The acquisition manifest binds each source URL to its HTTP metadata, compressed
byte count, and SHA-256. Actor and repository numeric IDs are pseudonymized.

| Partition | UTC source hour | Traces after text exclusions | Actors | Repositories |
|---|---:|---:|---:|---:|
| Fit/codebook | 2025-04-15 00:00 | 381 | 381 | 466 |
| Development | 2025-07-15 00:00 | 412 | 412 | 615 |
| Final test | 2025-08-15 00:00 | 500 | 500 | 631 |

The builder removed 119 fit traces and 88 development traces with exact or
near text overlap at token-shingle Jaccard threshold 0.80. Actor and repository
sets are disjoint, all traces have explicit identities, the windows are
strictly chronological, and independent validation rehashed every copied file.

The selected dates precede GitHub's September 2025 brownout and October 2025
event-payload reduction. A discarded diagnostic corpus crossed that change and
showed a severe instrumentation shift, so it is not headline evidence.

## Behavioral generator

`hierarchical_semi_markov_random_effects_v3` jointly models sessions, workflow
phases, state run lengths, session-conditional timing, trace-level state-mixture
random effects, revisits, and class-conditioned artifact selection. It learns
only from the fit partition and independently samples new paths; replay and
template-bootstrap modes remain labeled controls.

Profile strength 0.8, seeds 42–46, minimum 300 final-test groups, 2,000
source-group bootstrap samples, and the closed AUC equivalence region
`[0.45, 0.55]` were locked in
`docs/preregistration_behavioral_generator_v3.json` before the August final
archive was downloaded.

| Seed | Final-test AUC | 95% group-bootstrap CI | Equivalence |
|---:|---:|---:|---|
| 42 | 0.6007 | [0.5643, 0.6367] | Not demonstrated |
| 43 | 0.6195 | [0.5836, 0.6537] | Not demonstrated |
| 44 | 0.5958 | [0.5610, 0.6285] | Not demonstrated |
| 45 | 0.5867 | [0.5496, 0.6196] | Not demonstrated |
| 46 | 0.6184 | [0.5834, 0.6505] | Not demonstrated |

Mean AUC is 0.6042. This is a substantial reduction from the earlier reported
mean 0.9473, but the preregistered all-seeds rule fails. The August partition is
now spent and must not be used for further generator tuning.

## Pairwise endpoint

The primary code no longer labels correct receiver pairings positive and
arbitrary receiver mismatches negative. `matched_pairwise_detector.py` instead
requires covert dyads versus legitimate benign collaborator dyads matched on:

- repository and time window;
- sender/receiver permissions;
- activity volume; and
- fit-reference artifact popularity.

It performs all-feature, group-only, and leave-one-group-out evaluations for
activity volume, artifact overlap, timing, and rare-artifact weighting. A
synthetic end-to-end test confirms all nine configurations execute. Synthetic
results remain `simulation_sensitivity_only`.

No authorized, test-owned observed receiver export or permission-audited benign
collaborator ledger was available. The code fails closed instead of fabricating
either. These are external evidence blockers, not missing implementation.

The observed endpoint now additionally requires a schema-v2 matched-dyad
manifest built from a hash-bound permission-audit ledger. Every evaluated trace
must reside inside the separately validated telemetry directories, every event
must fall inside the declared common window, the fit-only popularity reference
is byte-bound, and repositories/identities may not cross split groups. Exact
input templates and a manifest builder are provided; they do not replace the
required human authorization and collaborator audit.

The resulting codebase passes all 32 tests, including the pinned independent
MEC round trip and the observed-evidence fail-closed regression.

## Capacity-matched baselines

The matrix requires no-payload, random-selection, DeployStega, Huffman-GPT-2,
and MEC arms with identical carrier files, structures, decoded payload hashes,
useful bits, and slot budgets. `mec_baseline.py` wraps the upstream FIMEC
reference implementation at immutable revision
`e56ad6619498914fe289d91516febb1fa3be050f`, uses fit-codebook empirical
marginals, and has separate encode/decode commands. Its independent pinned
round-trip test passes.

## Claim discipline

- A nonsignificant difference is never evidence of equivalence.
- Behavioral equivalence requires the full 95% group-bootstrap AUC CI inside
  `[0.45, 0.55]` and the independent-group minimum.
- Pairwise simulation cannot be called observed deployment telemetry.
- Authorization attestations are provenance records and still require human
  review.
- No result should be promoted until its source, corpus, environment, outputs,
  and hashes are stored together in the verified Drive bundle.

## Primary external references

- [GH Archive](https://www.gharchive.org/)
- [GitHub event types](https://docs.github.com/en/rest/using-the-rest-api/github-event-types)
- [GitHub event-payload change notice](https://github.blog/changelog/2025-08-08-upcoming-changes-to-github-events-api-payloads/)
- [Minimum-entropy coupling paper](https://arxiv.org/abs/2210.14889)
- [Pinned MEC reference implementation](https://github.com/ssokota/mec)
