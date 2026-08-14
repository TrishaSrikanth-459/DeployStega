# Trace-permutation v3 design and failure controls

## Why protocol v2 failed

The completed v2 final evaluation was a valid negative result, not a compute
failure.  All nonsemantic paired features were identical for all 400
benign/covert carrier pairs.  Separation was semantic:

- drop-LM/length AUC was 0.9463 to 0.9760;
- raw-view AUC was 0.9875 to 0.9959;
- the leading drop-LM/length features were semantic pair-distance statistics;
- the URL/identifier retrieval anchors collapsed to highly overlapping
  candidate subsets (median Jaccard 0.961686); and
- one fit-only body was selected 5,833 times.

The mechanism imported fit-period text into chronologically held-out traces.
It therefore created a source/topic fingerprint even after length and language
model features were removed.  More tuning of that codebook cannot establish
the paper's intended claim.

## Replacement channel

Protocol v3 encodes a fixed authenticated frame in the rank of permutations
of events that already occur in the carrier.  It never imports or generates a
message.

Events are partitioned by repository, artifact class, and action.  Only events
inside an identical stratum can exchange positions.  Timestamp, actor,
repository, artifact class, action, and provenance stay fixed.  All remaining
fields of an event move together, including identifier, URL, and semantic
text.  The receiver reconstructs the rank from the observed trace, public
session parameters, and shared key.

For stratum sizes n_1 through n_k, the rank domain is:

    product(n_i!)

The encoder refuses a carrier unless that exact domain fits the ciphertext,
64-bit authentication tag, and an eight-bit excluded-tail slack.  Capacity is
not estimated from the looser total-slot factorial.

## What is preserved

Automated checks require:

1. the exact multiset of complete movable event bundles;
2. the exact fixed schedule at every row;
3. the exact repository/artifact/action sequence;
4. receiver decoding without encoder-private metadata; and
5. authentication failure for a wrong key or altered observation.

This removes the v2 fit-corpus language shift by construction.  It does not
prove that chronological order inside a stratum is exchangeable.

## Stronger adversary and mandatory development gate

The cross-layer detector retains behavioral, routing, aggregate semantic,
language-model, and length features.  V3 additionally adds chronological
adjacent-message embedding distance, token-overlap, length-delta, and
perplexity-delta features.  These features target workflow/topic coherence
that an unordered semantic summary misses.

Before any new final data is acquired, every seed, capacity, observer view,
and both the no-payload and DeployStega arms must have a 95% grouped-bootstrap
AUC interval wholly inside [0.45, 0.55].  The validator fails closed if any
run, feature, decode record, or evidence label is missing.  A failed
development gate means a new protocol version, not a relaxed criterion.

## Relationship to prior work

Permutation coding is an established route to first-order
histogram-preserving steganography, but first-order preservation alone is not
full sequence indistinguishability.  This design follows that limited
principle while adding platform-specific conditional strata and explicit
sequence adversaries:

- Félix Balado and David Haughton, “Permutation Codes and Steganography,”
  ICASSP 2013, DOI 10.1109/ICASSP.2013.6638199:
  https://doi.org/10.1109/ICASSP.2013.6638199
- Boris Ryabko and Daniil Ryabko, “Constructing Perfect Steganographic
  Systems,” arXiv:0809.1593:
  https://arxiv.org/abs/0809.1593
- Nicholas Hopper, John Langford, and Luis von Ahn, “Provably Secure
  Steganography,” CRYPTO 2002:
  https://eprint.iacr.org/2002/137

The project does not describe v3 as perfectly secure unless its platform
source assumptions are separately justified.  The empirical claim remains
the preregistered held-out equivalence result.
