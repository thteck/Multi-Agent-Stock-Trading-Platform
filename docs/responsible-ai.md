# Explainable and responsible AI

**Intended use.** An assessor can trace a simulated trade to its LP, flush origin, pre-sweep high, full execution formation, entry range and three order prices. A fill records its signal timestamp and actual simulated price. The simulator resolves competing exits stop first. For an intraday pullback buy it credits a target on the same daily bar only if the close proves the target was reached after entry. Later gaps through protective or profitable exits use the observed open.

**Bias and fairness.** The market screen selects US equities above price and capitalisation thresholds. The default paper account models AAPL on daily bars. The synthetic walkthrough was deliberately constructed to reach a target. Its win rate measures fixture behaviour only. Assess signal fidelity on independently labeled setups and evaluate outcomes on later, unseen periods. Report missed setups, false positives and trade counts by market and volatility regime.

**Human oversight.** The assessor can reproduce the deterministic fixture, inspect losing trades and question the support rule. A strategy owner should approve labeled examples and version changes. A reviewer should sign off on observed subgroup results and cost assumptions before wider use. Evidence of those reviews has yet to be collected.

**Known limitations.** Fees and slippage are zero, sizes are whole units and history rolls with the input window. Win rates and P&L describe a simulation. A default model route can answer a different question than intended, so the UI exposes the chosen route and offers explicit report controls.
