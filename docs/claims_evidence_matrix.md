# Claims-to-Evidence Ledger

The June 2026 paper numbers are preserved for auditability but are not valid
protocol-v2 evidence. Update this ledger only after producing immutable result
artifacts.

| Claim | Version-1 evidence | Current status | Required version-2 evidence |
|---|---|---|---|
| Operational receiver decoding | Same-process decoder received original slot queries and encoder metadata | Invalidated | Independent receiver process using only key, codebook, public session, and observations |
| DeployStega vs Huffman-GPT-2 | Different datasets/features; NLS type tag entered features | Invalidated | Complete `run_matched_baselines.py` matrix with identical schemas and paired payloads |
| Generated behavior near chance | Empirical state/timing paths replayed from benign templates | Control only | Fit-only learned independent generator evaluated on source-disjoint test traces |
| Pairwise coordination AUC | Receiver reads and timing lags materialized by simulator | Simulation sensitivity only | Authorized test-owned observation manifest and held-out identity detector |
| 336 bits/trace operational capacity | Raw selection capacity without operational decoding | Unsupported | Prospectively generated and decoded capacity matrix |
| 32-bit safe operating point | Post-hoc simulation sweep under one receiver policy | Invalidated | Prespecified multi-seed capacity experiment; avoid universal “safe” wording |
| Cross RF AUC 0.578 is near chance | CI approximately 0.552–0.603 | Misstated | Report point estimate, group CI, PR-AUC, and TPR at fixed FPR without “chance” wording |
| Selection encoder novelty | Selection mapping itself predates this work | Withdraw | Frame contribution as platform trace threat model, protocol, and matched evaluation |
