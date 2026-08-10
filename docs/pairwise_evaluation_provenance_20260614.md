# Historical Pairwise Evaluation Provenance

The June 14, 2026 pairwise result used 2,900 generated sender traces and 2,900
receiver traces materialized by code. Receiver payload reads, timing lags,
background activity, and decoys were synthetic. No independently observed
receiver telemetry was available.

Consequently:

- AUC 0.5721 is a simulator-policy sensitivity result.
- Verification 1.0 was not an operational receiver result.
- The 32-bit result is not a safe operating point.
- The result must not be described as observed coordination evidence.

The repaired pairwise evaluator requires explicit `simulation` or `observed`
evidence type. Observed runs require a test-owned authorization and collection
manifest and use disjoint fit/validation/test identities with repeated negative
pairings and sender-group bootstrap intervals.
