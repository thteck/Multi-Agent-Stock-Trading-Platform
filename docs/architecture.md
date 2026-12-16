# System architecture

A single-machine deployment runs the monitor and dashboard as separate Python processes. The monitor owns two local analyst watchlists and the only order-submission path. The dashboard reads a local JSON snapshot and queries Alpaca for account activity. SQLite remains available for legacy simulations and research.

```mermaid
flowchart LR
 Yahoo Finance -->|Daily equity candles| Collector
 Collector --> Daily[Daily Analyst]
 Collector --> Weekly[Weekly Analyst]
 Daily -->|daily plans| Executor[Trade Selector]
 Weekly -->|weekly plans| Executor
 Executor -->|entry, stop and reconciled account| Risk[Risk Agent]
 Risk -->|whole shares and available slots| Executor
 Executor -->|atomic write| Lists[Local watchlists and removals]
 Lists --> Dashboard
 Daily -->|scan observations| Langfuse
 Weekly -->|scan observations| Langfuse
 Risk -->|sizing and capacity observations| Langfuse
 Executor -->|tool calls and decisions| Langfuse
 DR1[Alpaca DR1 watchlist] -->|optional universe filter| Collector
 DR1 -->|read-only list| Dashboard
 Yahoo Finance -->|on-demand weekly chart and quotes| Dashboard
 Fixture --> Dashboard
 Dashboard --> Scanner --> Simulator --> Analyst --> Browser
 Dashboard -->|optional bounded intent request| Ollama
 Ollama -->|validated report name| Analyst
 TWS[Local TWS paper session] -->|optional read-only snapshot| IBKR[IBKR adapter]
 IBKR -->|account values, positions, open orders| Dashboard
 Alpaca[Alpaca paper HTTPS API] -->|account, positions, orders, executions| Dashboard
 Dashboard -->|optional replay explanation| OpenAI
 Dashboard -->|replay and review observations| Langfuse
 Executor -->|paper mode only| Alpaca
 Alpaca -->|order recovery by client ID| Executor
```

The dashboard binds to loopback port 8765. Paper and shadow mode share a process lock on port 8766, released on exit. Optional Ollama inference uses loopback port 11434. Both Python processes need outbound HTTPS access. Run one monitor per Alpaca account. The local lock cannot coordinate other hosts.

`selector_monitor.py` schedules price and screen updates through `watchlist_monitor.py`. `market_scan.inspect_frames` runs daily and weekly DR1 rules on one feed. `selector_store.py` writes both lists and 30 days of removals to a project-specific JSON file. `watchlist_dashboard.py` and `selector_panel.py` show the saved decisions and confirmation charts. The regular-session quote refreshes separately. `--watchlist-only` uses existing Alpaca DR1 members as a read-only filter.

**Local simulated account.** The optional legacy `market_scan.py` worker and `monitor.py --symbol` replay retain their SQLite storage. `/simulation/orders`, `/simulation/trades` and `/simulation/history` reconstruct that saved account against a simulated cash balance. The default monitor does not update it. Research inputs such as `evaluate_signals.py --screen-db` remain available independently of the Alpaca workflow.

**Optional broker connection.** The `/ibkr` page uses a separate adapter and the optional official IBKR Python API to read a local TWS paper session, defaulting to loopback port 7497. It selects a `DU`-prefixed paper account before requesting account data and displays timestamped values with their broker-provided currencies. Connection attempts have a timeout and failures appear on the broker page. TWS handles authentication; local settings contain no login credentials. Broker snapshots do not enter the simulator ledger or analyst reports, and no order-submission path is exposed. See [connection setup](ibkr.md).

A screen or required watchlist outage pauses new submissions. Missing fresh quotes defer affected plans. With a valid quote strictly more than 2% above entry, the selector retires that plan. On restart, active plans need fresh scans and retired confirmation IDs persist. Alpaca holds accepted orders across worker outages. The paper selector cancels verified, fully unfilled DR1 buys for retired confirmations. It keeps the slot reserved pending broker confirmation. Optional Langfuse traces use opaque plan IDs. Trace failure never changes the selector decision.

**Alpaca connection.** `/orders`, `/trades`, `/history` and the legacy account link `/?source=live` retrieve broker data. The former `/alpaca` overview URL redirects to `/trades`. The standard-library client only issues GET requests to the fixed Alpaca paper HTTPS endpoint. Redirects are rejected and errors omit remote response bodies and credentials. Git-ignored local credentials or paired environment variables authenticate requests. Open orders are paginated in batches of 500, with an explicit error beyond 20 batches. The history journal groups stock executions into completed trades and weights partial fills by quantity. Its pagination follows Alpaca's `FILL` activity cursor. Monthly totals, statistics and charts use the completed trades on that page. A failed broker request displays an unavailable state, never the SQLite ledger. Account pages do not submit strategy orders. See [Alpaca setup](alpaca.md).

`python monitor.py` enables automatic paper submission. `--selector shadow` or `--no-submit-paper` disables it. The selector compares eligible plans by absolute price gap divided by entry. Ties favor earlier availability, then ticker and timeframe. A position or working buy occupies one of five slots. The selector rechecks price and account before sending one complete bracket per selected ticker. Stable, timeframe-specific IDs allow broker order lookup across restarts. The dashboard, optional model reviews and SQLite simulation cannot submit orders. See [paper execution](alpaca.md#automatic-paper-execution).

Exchange directories define the supported stock universe. If Nasdaq fundamentals are unavailable, the scanner requests Yahoo quotes in batches of 200. It publishes the screen after all requests succeed. Missing fundamentals remain ineligible. Rate limits can delay checks.
