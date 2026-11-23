# DR1 paper portfolio assessment prototype

## Swing-trading policy

Paper trades must span three trading-session transitions before either a stop or a target can execute. Set DR1_MIN_HOLD_SESSIONS to another positive integer before starting the dashboard or CSV replay. Session counting follows observed trading dates. The scanner and portfolio exclude the current UTC date to avoid incomplete daily bars. During the hold, losses can exceed the initial stop distance. The S&P 500 chart remains an intraday market reference.

## Market-wide opportunity scanner

The default signal universe requires a market capitalisation of at least US$2 billion and a share price of at least US$10. The worker joins exchange listings with Nasdaq's bulk stock-screener snapshot daily. Both the screener price and the signal-day close must meet the price floor. Missing values and snapshots retrieved more than 48 hours ago are excluded. Set `DR1_MIN_MARKET_CAP_USD` and `DR1_MIN_SHARE_PRICE_USD` for both the monitor and dashboard processes to change the cutoffs.

Run `python monitor.py` and `python dashboard.py` in separate terminals, then open http://127.0.0.1:8765/. No ticker is required. The worker refreshes the Nasdaq-listed and other exchange-listed directories daily, excludes test issues and ETFs, and rotates through supported symbol formats. Only USD equity feeds are evaluated. Each symbol's latest six completed daily bars are tested for a flush and reclaim. The dashboard orders matches by recency and distinguishes historical signals, feed failures, missing bars and unscanned listings. The public feed is sequential: even before network latency a full pass takes at least one second per listing. Opportunities between checks can be missed. Single-stock portfolio replay remains available separately.

Run from the repository root with Python 3.11 or newer. The core uses the standard library.

1. Start `python dashboard.py` and open http://127.0.0.1:8765. **Market signals** opens the most recent match. Select any matched symbol to see its daily candles through the signal date, Left Precedence (LP), stop and projected 2R target. The scanner saves the OHLC snapshot with the signal.
2. Run `python monitor.py` for market-wide discovery. Run `python monitor.py --symbol AAPL` in a separate terminal for the paper account. Start all processes from the repository root.
3. **Existing trades** at `/trades` shows open AAPL paper positions and the S&P 500 reference. **Historical trades** at `/history` shows completed AAPL paper trades after the account reset. The synthetic walkthrough is available at `/?source=demo`.
4. For optional free-text routing, configure an installed local Ollama model via `DR1_LOCAL_MODEL` before starting the UI. Fixed report buttons work independently.
5. Run `python -m unittest -v`. The original annotated-file entry point remains `python paper.py sample.csv`.

## Assessment evidence

[Presentation](docs/DR1-assessment.pptx) · [Architecture](docs/architecture.md) · [Agent design](docs/agents.md) · [Responsible AI](docs/responsible-ai.md) · [Security register](docs/security.md) · [Delivery pipeline](docs/pipeline.md)

The live view reconstructs a bounded historical portfolio on each request. Its results can change as older candles leave the window. Continuous ingestion is implemented. A durable live order ledger and a course-validated DR1 detector remain development work.
