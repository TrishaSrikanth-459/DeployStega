# Ethics and Dual Use

DeployStega studies detection and measurement of covert channels. The same
techniques could be misused to conceal unauthorized coordination. Repository
code and paper claims must therefore follow these boundaries:

- use only test-owned accounts, repositories, payloads, and receiver state;
- obtain explicit authorization before collecting platform telemetry;
- avoid production deployment, third-party data modification, or messaging;
- keep test rates low and comply with platform terms and research review;
- never publish credentials, plaintext payloads, private repository content, or
  identifying actor/repository data;
- label simulated receiver behavior as simulation;
- report failed decoding and detectable configurations, not only successful or
  favorable results; and
- provide mitigations: cross-account co-access monitoring, rate/sequence
  analysis, semantic selection anomaly detection, and authorization controls.

The research contribution is measurement methodology and defensive insight,
not a claim that covert deployment is safe or appropriate.
