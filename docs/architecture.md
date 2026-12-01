# System architecture

A single-machine deployment supports one assessor and one market. Two Python processes separate public network ingestion from user interaction. SQLite provides durable candles and transaction-level deduplication without an external database service. In-process calls keep the assessment trace simple to inspect and replay.

```mermaid
flowchart LR
 Yahoo Finance -->|Daily equity candles| Collector
 Collector -->|transaction| SQLite
 SQLite -->|read only| Dashboard
 Fixture --> Dashboard
 Dashboard --> Scanner --> Simulator --> Analyst --> Browser
 Dashboard -->|optional bounded intent request| Ollama
 Ollama -->|validated report name| Analyst
 TWS[Local TWS paper session] -->|optional read-only snapshot| IBKR[IBKR adapter]
 IBKR -->|account values, positions, open orders| Dashboard
 Alpaca[Alpaca paper HTTPS API] -->|account, positions, orders, executions| Dashboard
 Collector -->|fresh DR1 setups, explicit submit flag| Executor[Paper execution worker]
 Executor -->|validated limit brackets and unfilled-parent cancellations| Alpaca
 Executor -->|durable claims and broker statuses| SQLite
```

**Physical placement.** The collector and dashboard share a local disk. Browser traffic binds to loopback port 8765. Optional inference uses loopback port 11434. The collector needs market network access; Alpaca account pages need outbound HTTPS access. Deploy the Python source together, start each process separately and retain the SQLite file across restarts. Local simulation pages reconstruct their portfolio from candles; broker pages retrieve Alpaca snapshots. Avoid multiple collectors or synchronising an open database between machines.

**Integration contracts.** The monitor stores daily OHLCV by symbol and timestamp. Both market scanning and watchlist replay use the same DR1 detector. The scanner stores the strategy version, formation range and a snapshot ending at confirmation. The simulator receives the order type, lower entry bound, planned buy, stop and target. It checks the next and later bars for eligible fills and activates both exits on a buy. Each closed trade records its signal time, fill time, size, planned and actual entry, stop, target, exit time and price, exit reason, P&L and realised R. The market chart uses the original plan and appends observed candles through the selected fill.

**Local simulated account.** The market worker records completed session prices and entry plans in `paper_account_bars`, keyed by symbol and trading day. It commits the per-symbol checkpoint and scanner result in the same transaction. Only `/simulation/orders`, `/simulation/trades` and `/simulation/history` read a SQLite account snapshot and replay it chronologically against a simulated cash balance. The first upgrade recovers published plans from current-strategy scanner snapshots and stored daily candles. The scanner retains its Yahoo price and Nasdaq listing/fundamental feeds.

**Optional broker connection.** The `/ibkr` page uses a separate adapter and the optional official IBKR Python API to read a local TWS paper session, defaulting to loopback port 7497. It selects a `DU`-prefixed paper account before requesting account data and displays timestamped values with their broker-provided currencies. Connection attempts have a timeout and failures appear on the broker page. TWS handles authentication; local settings contain no login credentials. Broker snapshots do not enter the simulator ledger or analyst reports, and no order-submission path is exposed. See [connection setup](ibkr.md).

**Failure and scaling.** Collection retries after transient network errors. A long gap holds an outstanding trade at its last verified state until prices are backfilled. A quiet day advances valuations and exits from the stored plan. Repeated polls reuse the same observation. The local UI is a teaching prototype. A larger deployment could persist finalised fills and move account processing into a separate worker.

**Alpaca connection.** `/orders`, `/trades`, `/history` and the legacy account link `/?source=live` retrieve broker data. The former `/alpaca` overview URL redirects to `/trades`. The standard-library client only issues GET requests to the fixed Alpaca paper HTTPS endpoint. Redirects are rejected and errors omit remote response bodies and credentials. Git-ignored local credentials or paired environment variables authenticate requests. Open orders are paginated in batches of 500, with an explicit error beyond 20 batches. The history journal groups stock executions into completed trades and weights partial fills by quantity. Its pagination follows Alpaca's `FILL` activity cursor. Monthly totals, statistics and charts use the completed trades on that page. A failed broker request displays an unavailable state, never the SQLite ledger. Account pages do not submit strategy orders. See [Alpaca setup](alpaca.md).

**Paper execution.** Rules mode is the default. The worker's `--submit-paper` flag enables a separate fixed-host transport for validated brackets and cancellation of unfilled DR1 parents. It checks liquidity, the broker calendar and clock, fresh prices, available cash and exposure before submission. Durable client IDs, a pre-transmission claim and a database lease prevent duplicate submissions and competing sizing. Unknown submission outcomes pause entries until reconciled. Execution is independent of the language model.

**Full-market coverage.** The exchange directories define the supported stock universe. When Nasdaq fundamentals are unavailable, the scanner fetches Yahoo quotes for every listed symbol in batches of 200 using an in-memory public session. It publishes the screen only after all requests succeed. Missing fundamentals remain ineligible. Four concurrent price requests feed one SQLite writer; requests back off after rate limits. An OS-owned lock prevents multiple market workers against one database and releases on process exit. The dashboard shows coverage counts and operational errors without provider or replay banners.
