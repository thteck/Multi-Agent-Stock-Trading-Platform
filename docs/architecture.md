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
```

**Physical placement.** The collector and dashboard share a local disk. Browser traffic binds to loopback port 8765. Optional inference uses loopback port 11434. Only the collector needs market network access. Deploy the Python source together, start each process separately and retain the SQLite file across restarts. Restarting the UI rebuilds the portfolio from candles. Avoid multiple collectors or synchronising an open database between machines.

**Integration contracts.** The monitor stores daily OHLCV by symbol and timestamp. Both market scanning and watchlist replay use the same DR1 detector. The scanner stores the strategy version, formation range and a snapshot ending at confirmation. The simulator receives the order type, lower entry bound, planned buy, stop and target. It checks the next and later bars for eligible fills and activates both exits on a buy. Each closed trade records its signal time, fill time, size, planned and actual entry, stop, target, exit time and price, exit reason, P&L and realised R. The market chart uses the original plan and appends observed candles through the selected fill.

**Shared paper account.** The market worker records completed session prices and entry plans in `paper_account_bars`, keyed by symbol and trading day. It commits the per-symbol checkpoint and scanner result in the same transaction. The account pages read one SQLite snapshot and replay it chronologically against a single cash balance. The first upgrade recovers published plans from current-strategy scanner snapshots and stored daily candles.

**Optional broker connection.** The `/ibkr` page uses a separate adapter and the optional official IBKR Python API to read a local TWS paper session, defaulting to loopback port 7497. It selects a `DU`-prefixed paper account before requesting account data and displays timestamped values with their broker-provided currencies. Connection attempts have a timeout and failures appear on the broker page. TWS handles authentication; local settings contain no login credentials. Broker snapshots do not enter the simulator ledger or analyst reports, and no order-submission path is exposed. See [connection setup](ibkr.md).

**Failure and scaling.** Collection retries after transient network errors. A long gap holds an outstanding trade at its last verified state until prices are backfilled. A quiet day advances valuations and exits from the stored plan. Repeated polls reuse the same observation. The local UI is a teaching prototype. A larger deployment could persist finalised fills and move account processing into a separate worker.
