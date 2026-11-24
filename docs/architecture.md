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
```

**Physical placement.** The collector and dashboard share a local disk. Browser traffic binds to loopback port 8765. Optional inference uses loopback port 11434. Only the collector needs market network access. Deploy the Python source together, start each process separately and retain the SQLite file across restarts. Restarting the UI rebuilds the portfolio from candles. Avoid multiple collectors or synchronising an open database between machines.

**Integration contracts.** The monitor stores daily OHLCV by symbol and timestamp. Both market scanning and watchlist replay use the same DR1 detector. The scanner stores the strategy version, formation range and a snapshot ending at confirmation. The simulator receives the order type, lower entry bound, planned buy, stop and target. It checks the next and later bars for eligible fills and activates both exits on a buy. Each closed trade records its signal time, fill time, size, planned and actual entry, stop, target, exit time and price, exit reason, P&L and realised R. The market chart uses the original plan and appends observed candles through the selected fill.

**Failure and scaling.** Collection retries after transient network errors. Daily histories restart after a duplicated session or a gap longer than seven calendar days. The local UI is a teaching prototype. For persistent portfolios, introduce an append-only fills ledger and transactional checkpoint per symbol before increasing worker count. PostgreSQL and separate worker services become appropriate when concurrent portfolios require durable shared state. Kubernetes is optional at that stage.
