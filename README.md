# DR1 paper portfolio assessment prototype

## Swing-trading policy

The daily long DR1 setup requires a sideways base, a majority flush below an intact swing low and a completed bullish execution formation that closes back at or above that low. At confirmation the scanner uses the course's entry range and risk worksheet to record a buy, protective stop and target on a US$0.01 paper tick.

| Order | Exact paper rule |
|---|---|
| Buy | First try one tick above the formation high. If that would put a 2R target above the pre-sweep high Y, use Y as the target and calculate a pullback limit. Skip the setup if that limit falls below the formation midpoint. Both order types become eligible the next session. |
| Sell stop | One tick below the lowest price from the first sweep through confirmation. Protection starts on the fill bar. |
| Sell target | For a breakout, entry + 2 × (entry − stop). For a pullback, Y. Both exits activate when the buy fills. The first executed exit cancels the other. |

The dashboard distinguishes the planned order from the executed buy and sell. In the synthetic walkthrough, the formation gives a $102.50–$105.00 entry range, a $100.00 stop and a $110.00 prior high. Paying $105.00 would leave only $5.00 of upside for $5.00 of risk. The worksheet gives a $103.33 limit. The next session fills it, and the position later sells at $110.00.

The scanner and portfolio use completed daily bars and exclude the current UTC date from the feed. The original stop-only CSV format retains next-open entry and a minimum hold of three session transitions, adjustable with `DR1_MIN_HOLD_SESSIONS`. The [signal rules and replay results](docs/agents.md#daily-dr1-rules) give the source pages, exact tick rounding, confirmation deadline and daily fill assumptions.

## Market-wide opportunity scanner

The default signal universe requires a market capitalisation of at least US$2 billion and a share price of at least US$10. The worker joins exchange listings with Nasdaq's bulk stock-screener snapshot daily. Both the screener price and the signal-day close must meet the price floor. Missing values and snapshots retrieved more than 48 hours ago are excluded. Set `DR1_MIN_MARKET_CAP_USD` and `DR1_MIN_SHARE_PRICE_USD` for both the monitor and dashboard processes to change the cutoffs.

Run `python monitor.py` and `python dashboard.py` in separate terminals, then open http://127.0.0.1:8765/. The worker refreshes the Nasdaq-listed and other exchange-listed directories daily, excludes test issues and ETFs, and rotates through supported USD equities. It requests a year of daily history. A symbol appears when the latest completed session confirms a setup, fills a paper buy or closes a paper trade. Each event links to its original setup. After a strategy update, the worker rechecks older results before the dashboard counts them as current. Feed latency and sequential polling can leave opportunities between checks.

Run from the repository root with Python 3.11 or newer. The core uses the standard library.

1. Start `python dashboard.py` and open http://127.0.0.1:8765. **Market signals** opens the most recent session with activity. Select a symbol to see the plan and the chart through that event. Filled trades have buy and sell markers at the simulated execution prices as each becomes observable.
2. Run `python monitor.py` for market-wide discovery. Run `python monitor.py --symbol AAPL` in a separate terminal for the paper account. Start all processes from the repository root.
3. **Existing trades** at `/trades` shows open AAPL paper positions and the S&P 500 reference. **Historical trades** at `/history` shows completed AAPL paper trades after the account reset. The synthetic walkthrough is available at `/?source=demo`.
4. For optional free-text routing, configure an installed local Ollama model via `DR1_LOCAL_MODEL` before starting the UI. Fixed report buttons work independently.
5. Run `python -m unittest -v`. To replay your own daily bars, use `python paper.py bars.csv` with the header `time,open,high,low,close` and ISO dates in chronological order. The original annotated example runs with `python paper.py sample.csv`.

## Assessment evidence

[Original five-bar prototype presentation](docs/DR1-assessment.pptx) · [Architecture](docs/architecture.md) · [Agent design](docs/agents.md) · [Responsible AI](docs/responsible-ai.md) · [Security register](docs/security.md) · [Delivery pipeline](docs/pipeline.md)

The live view reconstructs a paper portfolio from the available candle window. Results can change as older candles leave that window. Independent agreement with course-labeled charts and out-of-sample profitability remain unverified.
