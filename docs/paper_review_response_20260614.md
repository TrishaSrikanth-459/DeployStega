# Paper Review Repair Status

The earlier version of this file overstated what had been fixed. This status is
the authoritative replacement.

## Implemented in code, awaiting execution

- receiver-reconstructible selection protocol v2;
- separate sender generation and receiver decoding commands;
- time-, actor-, repository-, and text-disjoint split builder/validator;
- exact final-carrier structural pairing without payload overlay;
- explicit observer normalization and feature input allowlist;
- baseline-specific semantic-type leakage removal;
- complete matched-baseline matrix contract requiring an executable MEC arm;
- source-grouped behavioral controls;
- explicit simulation/observed pairwise evidence types and held-out detector;
- prospective per-capacity retraining runner; and
- pytest/CI and version-2 release gates.

## Not yet evidence

No new scripts, tests, models, data generation, decodes, baseline arms, capacity
settings, or receiver studies have been run for this repair. Therefore none of
the paper's numerical claims should be updated from this code alone.

## Remaining external research work

- produce authorized test-owned receiver observations;
- integrate and version the executable MEC baseline and any Meteor/Discop arms;
- run the full multi-seed matrix under both observer views;
- produce prospective capacity datasets;
- publish a new format-version-2 dataset; and
- rewrite the paper, related work, ethics, limitations, and all result tables.

See `docs/claims_evidence_matrix.md` and `docs/reproducibility.md`.
