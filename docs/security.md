# AI security risk register

Severity is a qualitative estimate for a local assessment deployment. Controls marked planned require verification before external deployment.

| Risk / impact | Severity | Implemented control and evidence | Residual risk / owner |
|---|---|---|---|
| Prompt injection requests tool expansion or order placement | High | Model output accepted only for two report names. No broker tools. Malicious output unit test. | Valid but irrelevant report selection. Agent owner reviews routing cases. |
| Hallucinated returns mislead a user | High | Ledger-derived numeric templates. Empty-ledger test. | Upstream data and simulation assumptions can be wrong. Strategy owner validates fixtures. |
| Poisoned or stale venue data leads to false signals | High | OHLC validation, unique candle keys, completed-only ingestion, continuity/freshness checks. | Plausible incorrect prices survive. Data owner to compare a second source. |
| Agent loops or slow inference exhaust resources | Medium | One call per free-text request, bounded text and response size, timeout, deterministic fallback. | Concurrent local requests can overload inference. Service owner to add quotas before remote access. |
| User text leaks to logs or model | Medium | Loopback model endpoint, request status logging without query strings. | Browser history and local inference service may retain text. Operator controls retention. |
| Tampered code or model changes reports | High | Unit tests in CI and visible strategy version. | Signed releases and digest-pinned models planned. Release owner verifies provenance. |
