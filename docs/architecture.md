# System architecture

A single-machine deployment supports one assessor and one market. Two Python processes separate public network ingestion from user interaction. SQLite provides durable candles and transaction-level deduplication without an external database service. In-process calls keep the assessment trace simple to inspect and replay.

```mermaid
flowchart LR
 Yahoo Finance -->|HTTPS minute candles| Collector
 Collector -->|transaction| SQLite
 SQLite -->|read only| Dashboard
 Fixture --> Dashboard
 Dashboard --> Scanner --> Simulator --> Analyst --> Browser
 Dashboard -->|optional bounded intent request| Ollama
 Ollama -->|validated report name| Analyst
```

**Physical placement.** The collector and dashboard share a local disk. Browser traffic binds to loopback port 8765. Optional inference uses loopback port 11434. Only the collector needs market network access. Deploy the Python source together, start each process separately and retain the SQLite file across restarts. Restarting the UI rebuilds the portfolio from candles. Avoid multiple collectors or synchronising an open database between machines.

**Integration contracts.** The monitor maps venue bucket time and OHLCV into a table keyed by symbol and UTC bucket start. The dashboard reads at most 300 AAPL minute rows, checks freshness and continuity, sorts oldest first and converts prices to decimal strings. The scanner adds a stop at confirmation. The simulator executes at the following open and resolves exits before analysing another signal. A closed trade includes signal time, entry, quantity, stop, target, exit reason, P&L and realised R.

**Failure and scaling.** Collection retries after transient network errors. Stale windows are labeled historical. Missing minutes within the selected session block simulation. The local UI is a teaching prototype. For persistent portfolios, introduce an append-only fills ledger and transactional checkpoint per symbol before increasing worker count. PostgreSQL and separate worker services become appropriate when concurrent portfolios require durable shared state. Kubernetes is optional at that stage.
