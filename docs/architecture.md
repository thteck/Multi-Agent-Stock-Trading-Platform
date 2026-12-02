# System architecture

A single-machine deployment supports one assessor and one market. Two Python processes separate public network ingestion from user interaction. Alpaca stores the DR1 watchlist and paper account activity. The default monitor and Market signals page use disposable in-memory market data and require no local database. SQLite remains available only for the optional legacy simulation and research tools.

```mermaid
flowchart LR
 Yahoo Finance -->|Daily equity candles| Collector
 Collector -->|append shortlisted tickers| DR1[Alpaca DR1 watchlist]
 DR1 -->|saved members| Collector
 DR1 -->|shortlist| Dashboard
 Yahoo Finance -->|on-demand weekly chart and quotes| Dashboard
 Fixture --> Dashboard
 Dashboard --> Scanner --> Simulator --> Analyst --> Browser
 Dashboard -->|optional bounded intent request| Ollama
 Ollama -->|validated report name| Analyst
 TWS[Local TWS paper session] -->|optional read-only snapshot| IBKR[IBKR adapter]
 IBKR -->|account values, positions, open orders| Dashboard
 Alpaca[Alpaca paper HTTPS API] -->|account, positions, orders, executions| Dashboard
 Collector -->|fresh eligible DR1 members| Executor[Paper execution worker]
 Executor -->|validated limit brackets and unfilled-parent cancellations| Alpaca
 Alpaca -->|order recovery by client ID| Executor
```

**Physical placement.** Browser traffic binds to loopback port 8765. The monitor reserves loopback port 8766 as a process lock; it is released automatically on exit. Optional inference uses loopback port 11434. Both processes need outbound HTTPS access. Deploy the Python source together and start each process separately. Only one execution worker should run per Alpaca account, including across computers; the local process lock cannot coordinate other hosts or the legacy executor.

**Integration contracts.** `watchlist_monitor.py` reuses the weekly DR1 detector and keeps screen results and price observations in memory. `alpaca_watchlist.py` creates DR1 only when missing and appends matching symbols without replacing existing members. Membership is read every minute, including changes made directly in Alpaca. Saved members receive priority for price-history checks every 15 minutes, even outside the current entry screen. `watchlist_dashboard.py` reads broker membership and reconstructs charts on demand with a 15-minute cache. Quotes refresh every minute. An unavailable watchlist is shown explicitly; the page does not fall back to SQLite or sample tickers.

**Local simulated account.** The optional legacy `market_scan.py` worker and `monitor.py --symbol` replay retain their SQLite storage. `/simulation/orders`, `/simulation/trades` and `/simulation/history` reconstruct that saved account against a simulated cash balance. The default monitor does not update it. Research inputs such as `evaluate_signals.py --screen-db` remain available independently of the Alpaca workflow.

**Optional broker connection.** The `/ibkr` page uses a separate adapter and the optional official IBKR Python API to read a local TWS paper session, defaulting to loopback port 7497. It selects a `DU`-prefixed paper account before requesting account data and displays timestamped values with their broker-provided currencies. Connection attempts have a timeout and failures appear on the broker page. TWS handles authentication; local settings contain no login credentials. Broker snapshots do not enter the simulator ledger or analyst reports, and no order-submission path is exposed. See [connection setup](ibkr.md).

**Failure and scaling.** Failed watchlist additions remain pending for retry. A screen or watchlist outage pauses new entries while existing broker orders are reconciled. Restarting rebuilds market data and reads saved membership and orders from Alpaca. Unsent decisions are ephemeral. Session highs and lows conservatively reconstruct entry-gap invalidation so an earlier excessive gap is not forgotten after restart. The monitor terminal reports screening, sync and execution status.

**Alpaca connection.** `/orders`, `/trades`, `/history` and the legacy account link `/?source=live` retrieve broker data. The former `/alpaca` overview URL redirects to `/trades`. The standard-library client only issues GET requests to the fixed Alpaca paper HTTPS endpoint. Redirects are rejected and errors omit remote response bodies and credentials. Git-ignored local credentials or paired environment variables authenticate requests. Open orders are paginated in batches of 500, with an explicit error beyond 20 batches. The history journal groups stock executions into completed trades and weights partial fills by quantity. Its pagination follows Alpaca's `FILL` activity cursor. Monthly totals, statistics and charts use the completed trades on that page. A failed broker request displays an unavailable state, never the SQLite ledger. Account pages do not submit strategy orders. See [Alpaca setup](alpaca.md).

**Paper execution.** Rules mode and automatic paper submission are the defaults; `--no-submit-paper` selects discovery and monitoring only. `watchlist_execution.py` uses a fixed-host transport for validated brackets and cancellation of unfilled DR1 parents. It checks liquidity, the broker calendar and clock, fresh prices, available cash and exposure before submission. Deterministic account/symbol/session client IDs and broker lookup recover existing orders and suppress duplicate setup submission. An ambiguous outcome pauses entries in the running process until reconciled. After restart, the broker lookup and same client ID remain the duplicate guard. Nested bracket legs provide stop and target monitoring, and fill quantity is rechecked before cancellation. Execution is independent of the language model.

**Full-market coverage.** Exchange directories define the supported stock universe. When Nasdaq fundamentals are unavailable, the scanner fetches Yahoo quotes for every listed symbol in batches of 200 using an in-memory public session. It publishes the screen only after all requests succeed. Missing fundamentals remain ineligible. Four concurrent price requests feed the monitor; rate limits trigger a one-minute backoff while broker checks continue.
