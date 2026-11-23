# Agent behaviour and boundaries

| Role | Observation and decision | Action and memory |
|---|---|---|
| Setup scanner | Compare a completed candle with the lowest low of the preceding five. A lower low, bullish close and close above support confirm the experimental reclaim rule. | Emit time, support, close and stop. Only prior bars contribute to support. Reset at the start of each replay. |
| Paper simulator | Consume annotated bars chronologically. Maintain pending, open and closed states. Size at 1% of available equity with a cash cap and a 2R target. | Fill at next open, process stop/target, update ledger. Duplicate identical adjacent bars are ignored. |
| Analysis agent | Choose exposure or performance from the UI intent or an optional local classifier. | Read the ledger and calculate a bounded report. Empty history produces a no-trades message. |

The orchestrator runs one scan, one simulation and one report per request. The scanner and simulator autonomously advance state on market observations. These roles use explicit rules. The optional model has one decision and no execution tool. The system prompt asks for exactly one report name. The user question is a separate message, truncated to 240 characters. A five-second timeout, invalid response or unavailable model selects the default performance report. The UI records which route was taken.

Communication is synchronous. A list of time/price dictionaries becomes annotated rows and signal evidence, then a portfolio dictionary, then a textual report with its underlying ledger. Candle time links the signal to its fill. SQLite is long-term observation memory. Pending signals and trades are request-scoped working memory. No conversational memory or recursive planning is required for these two intents.

The five-bar rule is a demonstrator chosen to exercise the workflow. Course-specific sideways structure, midpoint tests and delayed confirmation patterns require labeled examples and independent validation.
