# AI security risk register

Severity is a qualitative estimate for a local assessment deployment. Controls marked planned require verification before external deployment.

| Risk / impact | Severity | Implemented control and evidence | Residual risk / owner |
|---|---|---|---|
| Prompt injection requests tool expansion or order placement | High | Model output accepted only for two replay report names. Alpaca and optional IBKR account views read broker data and expose no order-submission path to the model or dashboard. Malicious output unit test. | Valid but irrelevant report selection. Agent owner reviews routing cases. |
| Hallucinated returns mislead a user | High | Ledger-derived numeric templates. Empty-ledger test. | Upstream data and simulation assumptions can be wrong. Strategy owner validates fixtures. |
| Poisoned or stale venue data leads to false signals | High | OHLC validation, unique candle keys, completed-only ingestion, continuity/freshness checks. | Plausible incorrect prices survive. Data owner to compare a second source. |
| Agent loops or slow inference exhaust resources | Medium | One call per free-text request, bounded text and response size, timeout, deterministic fallback. | Concurrent local requests can overload inference. Service owner to add quotas before remote access. |
| User text leaks to logs or model | Medium | Loopback model endpoint, request status logging without query strings. | Browser history and local inference service may retain text. Operator controls retention. |
| Tampered code or model changes reports | High | Unit tests in CI and visible strategy version. | Signed releases and digest-pinned models planned. Release owner verifies provenance. |
| Broker session targets the wrong account | High | Optional adapter selects a standard `DU`-prefixed paper account and rejects an absent, ambiguous or mismatched selection. Setup retains TWS Read-Only API. | The account prefix is a guard, not independent authentication. Operator verifies the Paper Trading session and account. |
| Broker data leaks or is mistaken for simulated results | Medium | Main account pages identify Alpaca as their source and show snapshot times. Simulation is labelled under `/simulation/`; broker failures never fall back to its balances. Broker content is HTML-escaped. | The local browser and CLI display account information; operator controls access to the PC and captured output. |
| Incomplete order history is mistaken for complete performance | Medium | Open-order pagination fails explicitly at its safety limit. Historical fills and closed orders have separate older-page links. Partial fills retain their broker quantities; cancelled orders are labelled by status. | Executions do not provide complete round-trip realised P&L or win rates; users consult broker reports for performance accounting. |
| Alpaca API credentials exposed or sent to the wrong host | High | Fixed paper HTTPS endpoint, redirect rejection, GET-only adapter, redacted errors and Git-ignored local configuration. | Local JSON is plaintext and may sync with the workspace; operator can use environment credentials instead. |
