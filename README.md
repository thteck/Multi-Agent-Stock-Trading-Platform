# DR1 paper portfolio assessment prototype

## Swing-trading policy

The market scanner and stock chart use the last 52 completed trading weeks. Each candle uses the first open, highest high, lowest low and final close, dated at the last trading session of the week. The week becomes eligible on Saturday UTC. Daily prices still supply the 20-session liquidity check and account marks. A weekly confirmation can generate an Alpaca paper entry during the next regular trading session.

The weekly long DR1 setup requires a sideways base and a majority flush below an intact swing low (LP). A weekly candle at the lowest price of the setup must close strictly below the LP. A later bullish execution formation must close back at or above the LP to confirm. At confirmation the scanner uses the course's entry range and risk worksheet to record a buy, protective stop and target on a US$0.01 paper tick.

| Order | Exact paper rule |
|---|---|
| Buy | First try one tick above the formation high. If the 2R target exceeds the pre-sweep high Y, calculate the highest whole-cent pullback limit that leaves room for 2R below or at Y. Skip the setup if that limit falls below the formation midpoint. Both order types become eligible the next session. |
| Sell stop | One tick below the lowest price from the first sweep through confirmation. Protection starts on the fill bar. |
| Sell target | For either entry type, 1R per share is the actual fill minus the protective stop. The target is the fill plus 2R. Both exits activate on the fill. A gap through an exit executes at the opening price. |

In the synthetic walkthrough, the LP is $101.00. The setup-low candle trades down to $100.01 and closes at $100.50. The next session confirms with a bullish pin closing at $103.75. The formation gives a $102.55-$105.00 entry range, a $100.00 stop and a $110.00 prior high. Paying $105.00 would leave only $5.00 of upside for $5.00 of risk. The worksheet gives a $103.33 limit. The following session fills it, and the position later sells at $109.99. A fill at $103.00 would instead set the target at $109.00.

## Reinforcement learning and validation

The scanner now defaults to DR1 rules; reinforcement learning is disabled. The legacy daily offline evaluator supports `DR1_SIGNAL_MODE=rl`. Selecting that mode pauses the weekly market strategy because its policy was trained on daily candles. It estimates the average after-cost reward for submitting a plan, grouped by breakout or pullback and by confirmation on the second or third session of the sweep. Skipping earns zero. A group must have at least 12 settled training examples and positive estimated reward. Cancelled orders contribute zero. Training excludes outcomes still open at the cutoff.

To train and test against prices fetched directly from Yahoo, choose a fixed list or sample the latest saved stock screen.

```powershell
python evaluate_signals.py --symbols AAPL MSFT NVDA
python evaluate_signals.py --screen-db market.sqlite3 --sample-size 64 --output dr1_policy.json
```

The evaluator also accepts a local CSV, directory of CSVs or scanner database in place of the online source. CSV inputs use `time` or `date`, plus `open,high,low,close`. A `symbol` column identifies the ticker in combined files. Otherwise the filename stem identifies it. The default execution cost is five basis points on both purchase and sale, configurable with `--cost-bps`.

The first 60% of shared market sessions train the policy. The final 40% test the frozen policy alongside unfiltered DR1. Both replays start flat, respect pending and open positions per symbol, and charge for entering and exiting. Remaining open positions are valued at the final close after estimated liquidation cost. Net R measures equal-risk trade outcomes across instruments. Cash competition in the shared paper portfolio can change which trades fill.

Policy export requires at least 200 held-out sessions, 50 closed policy trades, and exits in eight distinct 20-session blocks. A paired 20-session block bootstrap keeps stocks on the same dates together. Both the one-sided 95% lower bound on net R per fill and the lower bound on extra net R per candidate versus unfiltered DR1 must be positive. A failed export returns exit code 1 and preserves any existing file. Repeatedly tuning against this holdout would invalidate the confidence estimates.

For legacy daily research, the evaluator can use the saved policy. The daily selection module reads `dr1_policy.json` or the path in `DR1_RL_MODEL`. A validated policy can emit plans only for its evaluated symbols after the validation period. Without a passing policy, RL mode pauses new signals and continues tracking previously recorded paper orders. Rules mode needs no policy file. The synthetic walkthrough always uses the rules.

**Observed on 30 November 2026.** The 64-stock sample from the 23 November stock screen produced 319 settled training setups and 368 held-out candidates from 24 February 2016 through 27 November 2026. The policy closed 18 trades with +0.086R per fill after costs. Its one-sided 95% lower bound was −0.515R. Unfiltered DR1 closed 226 trades and had two marked open positions, averaging +0.078R per fill. Applying the filter reduced total net R by 0.044R per candidate. The policy failed validation. This retrospective sample uses the constituents of a later screen and split-adjusted prices, so its results are conditional on that universe and price history.

The scanner and local simulator use completed daily bars and exclude the current UTC date from the feed. The original stop-only CSV format retains next-open entry and a minimum hold of three session transitions, adjustable with `DR1_MIN_HOLD_SESSIONS`. The [signal rules and replay results](docs/agents.md#daily-dr1-rules) give the source pages, exact tick rounding, confirmation deadline and daily fill assumptions. Account pages retrieve balances and trading activity from Alpaca instead of this replay.

## Market-wide opportunity scanner

The default signal universe requires a market capitalisation of at least US$2 billion and a share price of at least US$10. The worker joins exchange listings with Nasdaq's bulk stock-screener snapshot daily. Both the screener price and the signal-day close must meet the price floor. New orders require complete fundamentals retrieved within the past 48 hours. If the market screen expires, Market signals displays its last saved shortlist and chart with the screen date. Set `DR1_MIN_MARKET_CAP_USD` and `DR1_MIN_SHARE_PRICE_USD` for both the monitor and dashboard processes to change the cutoffs.

If Nasdaq fundamentals are unavailable, the worker requests Yahoo quotes for every supported exchange listing in batches of 200. The public quote service uses an anonymous session held in memory; no personal Yahoo login is needed. The full set is refreshed atomically only after every batch succeeds. Missing or unsupported equity fundamentals still exclude a stock. Market coverage shows the number of exchange listings screened, complete fundamentals and eligible stocks checked. Provider details remain in the worker log and database.

Run `python monitor.py` and `python dashboard.py` in separate terminals, then open http://127.0.0.1:8765/. The dashboard fetches the selected stock’s latest regular-session USD price from Yahoo every minute. With an empty shortlist it shows AAPL, MSFT and NVDA. Each quote carries the provider’s observation time, including after the market closes. When a request fails, the dashboard can display the worker’s timestamped saved observation.

The worker refreshes the Nasdaq-listed and other exchange-listed directories daily, excludes test issues and ETFs, and screens all supported USD equities against the market-cap and price filters. It fetches daily history in four concurrent requests and builds the latest 52 completed weekly candles before running DR1. Each stock is checked at most once per 15 minutes; HTTP 429 responses trigger a one-minute backoff. A symbol appears when the latest completed week confirms an accepted setup, fills a paper buy or closes a paper trade. Each event links to its original setup. After a strategy or policy update, the worker rechecks older results before the dashboard counts them as current. Feed latency and polling can leave opportunities between checks. An OS lock prevents a second market scanner from starting against the same database.

Run from the repository root with Python 3.11 or newer. The core uses the standard library.

1. Start `python dashboard.py` and open http://127.0.0.1:8765. Select a ticker in **Market signals** to update its chart in place. The list retains its scroll position when selecting a ticker and when the page refreshes. Chart markers show the strategy replay for that stock.
2. Run `python monitor.py` for market-wide discovery and local strategy replay. It records qualifying plans and subsequent completed daily bars in SQLite. Already tracked symbols continue receiving price updates if they leave the entry screen. The scanner continues to use Yahoo price history and Nasdaq listings/fundamentals.
3. **Orders** at `/orders` shows all Alpaca orders, including filled buys and bracket legs, including pending entries, with links to older orders. **Existing trades** at `/trades` shows Alpaca positions, cash, buying power and account equity. **Historical trades** at `/history` shows an expandable journal of completed stock trades, monthly results, win/loss statistics and P&L charts. Use the links inside the journal to browse older execution pages or return to the newest page. These pages refresh every minute and require the [Alpaca connection](docs/alpaca.md). The local simulator has its own orders, positions and trade journal at `/simulation/orders`, `/simulation/trades` and `/simulation/history`. The synthetic walkthrough is at `/?source=demo`.
4. For optional free-text routing, configure an installed local Ollama model via `DR1_LOCAL_MODEL` before starting the UI. Fixed report buttons work independently.
5. Run `python -m unittest -v`. To replay your own daily bars, use `python paper.py bars.csv` with the header `time,open,high,low,close` and ISO dates in chronological order. The original annotated example runs with `python paper.py sample.csv`.

## Alpaca paper account

The account pages use Alpaca paper data. Open `/trades` for balances and positions, `/orders` for all broker orders, and `/history` for the trade journal. The Orders page shows one list of all broker orders, including pending entries, held bracket legs, filled buys and canceled orders. The legacy account link `/?source=live` also opens Alpaca data. Follow the [Alpaca setup](docs/alpaca.md) to add paper credentials locally. Connection failures show an unavailable state rather than simulated balances. TWS is not needed.

To scan and automatically submit qualifying paper orders, run these in separate terminals from the repository root:

```powershell
$env:DR1_SIGNAL_MODE = "rules"
.\.venv\Scripts\python.exe monitor.py
```

```powershell
$env:DR1_SIGNAL_MODE = "rules"
.\.venv\Scripts\python.exe dashboard.py
```

Every launch of `monitor.py` refreshes the exchange listings and fundamentals, rescreens every eligible stock even if it was checked recently, and enables Alpaca paper submission by default. Saved scan results cannot trigger a new entry until rescanned. A failed market-screen refresh pauses new entries while existing orders are reconciled. The worker checks execution about every 30 seconds between requests and immediately after discovering setups. `--once` finishes a complete scan and a final execution check before exiting. Use `--no-submit-paper` for scanning and simulation only; `--submit-paper` remains a compatible explicit option. An individual `--symbol` replay never enables trading by default.

Only an unblocked setup confirmed on the preceding exchange session can open a new order. It must have 20 completed sessions averaging at least $10m of daily dollar volume, a fresh regular-session quote, a valid entry range, and at least 2R before the prior high. The absolute gap between entry and current price, divided by current price, must be **at most 1%**. A larger gap permanently invalidates that setup; a later price recovery does not resubmit it. `DR1_MAX_ENTRY_GAP_PCT` configures this percentage and defaults to `1`. Orders are capped at 1% planned equity risk, 10% equity notional and available cash, with at most five held/ordered symbols. These are quality and exposure gates, not proof of profitability.

The worker submits whole-share GTC limit brackets to the fixed Alpaca paper endpoint. A qualifying pullback signal submits its buy limit immediately, even while the market price is above entry within the 1% gap. Alpaca holds the unfilled limit until it can execute at the entry price or better; a fill is not guaranteed. Breakout entries still require their trigger. The worker never bids above the planned entry. The stop and target accompany the entry. Entirely unfilled entries are canceled if their gap exceeds the limit; partial and filled entries retain their protection. The dashboard's **Alpaca paper execution** panel shows waiting, invalidated, skipped and broker statuses. See [execution behavior and limitations](docs/alpaca.md#automatic-paper-execution) before comparing paper broker fills with the local daily simulation.

## Previous IBKR connection

The optional **IBKR paper** page at `/ibkr` reads account balances, positions and open orders from a local TWS Paper Trading session. Follow the [IBKR connection setup](docs/ibkr.md), then run `python ibkr.py` to verify access. This read-only adapter is separate from the main Alpaca account pages. The official IBKR Python API is an optional dependency.

## Assessment evidence

[Original five-bar prototype presentation](docs/DR1-assessment.pptx) · [Architecture](docs/architecture.md) · [Agent design](docs/agents.md) · [Responsible AI](docs/responsible-ai.md) · [Security register](docs/security.md) · [Delivery pipeline](docs/pipeline.md)

The local simulator starts with US$100,000 shared across all symbols; this is independent of the balance returned by Alpaca. Each simulated buy risks up to 1% of the previous session's marked equity, capped by available cash. When several buys trigger in one session, the earliest placed order has priority, with ticker order breaking ties. Sale proceeds become available for new buys the following session. The first market scan rebuilds the available post-reset window when a reset exists. A fresh scanner without a reset admits new orders starting on the latest completed session.

Saved plans and daily prices survive scanner restarts and quiet sessions. A gap longer than seven calendar days leaves an outstanding order or position at its last verified state until the missing prices are recovered. The individual-stock report groups its stored daily history into the same 52-week window. Independent agreement with course-labeled charts and out-of-sample profitability remain unverified.
