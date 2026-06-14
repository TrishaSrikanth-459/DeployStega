# Paper Experiment Plan

This plan lists the fastest experiments that most directly address current paper
review risks.  The goal is to strengthen the submission without changing the
research question or optimizing on held-out evaluation text.

## Priority 1: Pairwise Sender--Receiver Coupling

Question: can a platform adversary detect the dead-drop by looking at a sender
and receiver jointly rather than classifying one trace at a time?

Features:

- Shared artifact count and Jaccard overlap.
- Sender-shared and receiver-shared artifact fractions.
- Median sender-to-receiver absolute lag on shared artifacts.
- Median positive sender-to-receiver lag.
- Weight for repeated co-access to low-frequency artifacts.

Expected runtime: minutes once receiver event logs are available.

Current blocker: the public benchmark only contains receiver metadata records,
not receiver event logs, so a real pairwise timing/co-access adversary cannot be
run from the public release alone.

Code: `scripts/pairwise_coupling_detector.py`.

## Priority 2: Fully Generated Behavioral Validation

Question: does the Markov/timing generator itself produce behaviorally
indistinguishable traces, independent of payload overlay?

Protocol:

- Generate sender traces from behavioral priors without reusing benign carrier
  structure.
- Compare generated traces against held-out benign traces using behavioral-only
  features.
- Report AUC, TPR at 5% FPR, and calibration behavior.

Expected runtime: hours to a few days depending on generation count.

Reason this matters: the current payload-overlay behavioral AUC of 0.50 is a
valid confound-control result, but it is not evidence that the generator itself
works.

## Priority 3: Capacity--Detectability Sweep

Question: how much payload can be carried before semantic/cross-layer detection
becomes unacceptable?

Protocol:

- Sweep secret length or payload slots per trace.
- Rebuild structurally matched overlay inputs for each capacity level.
- Run semantic-only and cross-layer adversaries.
- Plot bits/trace versus AUC and operating-point epsilon.

Expected runtime: one to several days for a compact sweep.

Code support added: `scripts/capacity_report.py` computes current public-release
capacity from receiver metadata without exposing raw decoded secrets.

## Priority 4: Threshold-Robust Reporting

Question: are conclusions stable to threshold choice?

Protocol:

- Keep ROC-AUC as the threshold-free primary metric.
- Report operating-point epsilon only when both TPR and FPR are non-degenerate.
- Mark degenerate cases such as SVM TPR=FPR=0 as threshold-degenerate rather
  than indistinguishable.

Expected runtime: minutes; mostly table/reporting cleanup.
