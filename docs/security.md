# AI security risk register

Severity is a qualitative estimate for a local assessment deployment. Controls marked planned require verification before external deployment.

| Risk / impact | Severity | Implemented control and evidence | Residual risk / owner |
|---|---|---|---|
| Prompt injection requests tool expansion or order placement | High | Model output accepted only for two report names. The separate IBKR adapter reads account data and exposes no order-submission path to the model or dashboard. Malicious output unit test. | Valid but irrelevant report selection. Agent owner reviews routing cases. |
| Hallucinated returns mislead a user | High | Ledger-derived numeric templates. Empty-ledger test. | Upstream data and simulation assumptions can be wrong. Strategy owner validates fixtures. |
| Poisoned or stale venue data leads to false signals | High | OHLC validation, unique candle keys, completed-only ingestion, continuity/freshness checks. | Plausible incorrect prices survive. Data owner to compare a second source. |
| Agent loops or slow inference exhaust resources | Medium | One call per free-text request, bounded text and response size, timeout, deterministic fallback. | Concurrent local requests can overload inference. Service owner to add quotas before remote access. |
| User text leaks to logs or model | Medium | Loopback model endpoint, request status logging without query strings. | Browser history and local inference service may retain text. Operator controls retention. |
| Tampered code or model changes reports | High | Unit tests in CI and visible strategy version. | Signed releases and digest-pinned models planned. Release owner verifies provenance. |
| Broker session targets the wrong account | High | Optional adapter selects a standard `DU`-prefixed paper account and rejects an absent, ambiguous or mismatched selection. Setup retains TWS Read-Only API. | The account prefix is a guard, not independent authentication. Operator verifies the Paper Trading session and account. |
| Broker data leaks or is mistaken for simulated results | Medium | Separate timestamped `/ibkr` page, currency labels, HTML escaping and Git-ignored local account configuration. No credentials stored by the project. | The local browser and CLI display account information; operator controls access to the PC and captured output. |
