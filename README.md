# DR1 paper portfolio assessment prototype

## Swing-trading policy

The daily long DR1 setup requires a sideways base and a majority flush below an intact swing low (LP). A daily candle at the lowest price of the setup must close strictly below the LP. A later bullish execution formation must close back at or above the LP to confirm. At confirmation the scanner uses the course's entry range and risk worksheet to record a buy, protective stop and target on a US$0.01 paper tick.

| Order | Exact paper rule |
|---|---|
| Buy | First try one tick above the formation high. If that would put a 2R target above the pre-sweep high Y, use Y as the target and calculate a pullback limit. Skip the setup if that limit falls below the formation midpoint. Both order types become eligible the next session. |
| Sell stop | One tick below the lowest price from the first sweep through confirmation. Protection starts on the fill bar. |
| Sell target | For a breakout, entry + 2 × (entry − stop). For a pullback, Y. Both exits activate when the buy fills. The first executed exit cancels the other. |

In the synthetic walkthrough, the LP is $101.00. The setup-low candle trades down to $100.01 and closes at $100.50. The next session confirms with a bullish pin closing at $103.75. The formation gives a $102.55-$105.00 entry range, a $100.00 stop and a $110.00 prior high. Paying $105.00 would leave only $5.00 of upside for $5.00 of risk. The worksheet gives a $103.33 limit. The following session fills it, and the position later sells at $110.00.

The scanner and portfolio use completed daily bars and exclude the current UTC date from the feed. The original stop-only CSV format retains next-open entry and a minimum hold of three session transitions, adjustable with `DR1_MIN_HOLD_SESSIONS`. The [signal rules and replay results](docs/agents.md#daily-dr1-rules) give the source pages, exact tick rounding, confirmation deadline and daily fill assumptions.

## Market-wide opportunity scanner

The default signal universe requires a market capitalisation of at least US$2 billion and a share price of at least US$10. The worker joins exchange listings with Nasdaq's bulk stock-screener snapshot daily. Both the screener price and the signal-day close must meet the price floor. New orders require complete fundamentals retrieved within the past 48 hours. If the market screen expires, Market signals displays its last saved shortlist and chart with the screen date. Set `DR1_MIN_MARKET_CAP_USD` and `DR1_MIN_SHARE_PRICE_USD` for both the monitor and dashboard processes to change the cutoffs.

Run `python monitor.py` and `python dashboard.py` in separate terminals, then open http://127.0.0.1:8765/. The worker refreshes the Nasdaq-listed and other exchange-listed directories daily, excludes test issues and ETFs, and rotates through supported USD equities. It requests a year of daily history. A symbol appears when the latest completed session confirms a setup, fills a paper buy or closes a paper trade. Each event links to its original setup. After a strategy update, the worker rechecks older results before the dashboard counts them as current. Feed latency and sequential polling can leave opportunities between checks.

Run from the repository root with Python 3.11 or newer. The core uses the standard library.

1. Start `python dashboard.py` and open http://127.0.0.1:8765. Select a ticker in **Market signals** to update its chart in place. The list retains its scroll position when selecting a ticker and when the page refreshes. Chart markers show the strategy replay for that stock.
2. Run `python monitor.py` for market-wide discovery and the shared paper account. It records qualifying plans and subsequent completed daily bars in SQLite. Already tracked symbols continue receiving price updates if they leave the entry screen.
3. **Orders** at `/orders` lists pending buys across tickers. **Existing trades** at `/trades` shows funded fills, available cash and total account equity. When a take profit or stop loss executes, **Historical trades** at `/history` shows the symbol, exit price, reason and realised P&L. All three pages use the same account reset and refresh every minute. The synthetic walkthrough is available at `/?source=demo`.
4. For optional free-text routing, configure an installed local Ollama model via `DR1_LOCAL_MODEL` before starting the UI. Fixed report buttons work independently.
5. Run `python -m unittest -v`. To replay your own daily bars, use `python paper.py bars.csv` with the header `time,open,high,low,close` and ISO dates in chronological order. The original annotated example runs with `python paper.py sample.csv`.

## IBKR paper account

The optional **IBKR paper** page at `/ibkr` reads account balances, positions and open orders from a local TWS Paper Trading session. Follow the [IBKR connection setup](docs/ibkr.md), then run `python ibkr.py` to verify access. The connection is read-only; the scanner and existing account pages continue to show the local simulator. The official IBKR Python API is an optional dependency.

## Assessment evidence

[Original five-bar prototype presentation](docs/DR1-assessment.pptx) · [Architecture](docs/architecture.md) · [Agent design](docs/agents.md) · [Responsible AI](docs/responsible-ai.md) · [Security register](docs/security.md) · [Delivery pipeline](docs/pipeline.md)

The account starts with US$100,000 shared across all symbols. Each buy risks up to 1% of the previous session's marked equity, capped by available cash. When several buys trigger in one session, the earliest placed order has priority, with ticker order breaking ties. Sale proceeds become available for new buys the following session. The first market scan rebuilds the available post-reset window when a reset exists. A fresh scanner without a reset admits new orders starting on the latest completed session.

Saved plans and daily prices survive scanner restarts and quiet sessions. A gap longer than seven calendar days leaves an outstanding order or position at its last verified state until the missing prices are recovered. The optional individual-stock report uses the latest 300 candles. Independent agreement with course-labeled charts and out-of-sample profitability remain unverified.
