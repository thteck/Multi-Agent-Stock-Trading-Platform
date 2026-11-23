# Explainable and responsible AI

**Intended use.** An assessor can inspect how an observed pattern becomes a simulated trade. Each signal exposes the previous support, observed low and close. Each filled trade carries its signal timestamp. The simulator records ambiguous stop/target bars conservatively and models gaps at the opening price.

**Bias and fairness.** A single large-cap stock and one-minute observations narrow the population represented. The synthetic walkthrough was deliberately constructed to reach a target. Its win rate measures fixture behaviour only. Before making strategy-quality claims, freeze the rules, reserve a later time interval, compare detection against human-labeled setups, and report missed signals and false positives by market, volatility and time of day. Show group counts alongside rates and flag sparse groups. No customer demographic data enters this prototype.

**Human oversight.** The assessor can reproduce the deterministic fixture, inspect losing trades and question the support rule. A strategy owner should approve labeled examples and version changes. A reviewer should sign off on observed subgroup results and cost assumptions before wider use. Evidence of those reviews has yet to be collected.

**Known limitations.** Fees and slippage are zero, sizes are whole units and history rolls with the input window. Win rates and P&L describe a simulation. A default model route can answer a different question than intended, so the UI exposes the chosen route and offers explicit report controls.
