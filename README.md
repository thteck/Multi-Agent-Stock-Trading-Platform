# Multi-Agent Stock Trading Platform

Market signals uses the **DR1** watchlist in Alpaca paper trading as its saved shortlist. The default dashboard and monitor need no local database. The monitor creates DR1 if it is missing, adds newly shortlisted tickers, and continues monitoring existing members. Alpaca also stores orders, positions and executions; charts and scan results are rebuilt in memory.

## Strategy review pilot

Run `python dashboard.py --port 8877` and open the [fictional example](http://127.0.0.1:8877/review-demo) or select a ticker on [Market signals](http://127.0.0.1:8877/). The example needs no broker. The comparison uses DR1 rules mode. It never submits orders or changes the separate monitor's policy.

The four independent replays compare daily, weekly, either trigger, and daily with confirmation from the most recently completed week. Each starts with separate capital for this ticker, uses daily fills and excludes costs. Either trigger allows one pending entry or open position. Simultaneous triggers use the daily bracket once. Queue means eligible for simulation, with no guarantee of a fill. Daily evidence becomes available the next UTC day and weekly evidence on Saturday. These are assumed availability dates. The replay cannot distinguish a missing session from a holiday or reconstruct data revisions. Daily and weekly DR1 are related strategies.

Set `OPENAI_API_KEY` and optionally `OPENAI_MODEL` (default `gpt-6-luna`) in the dashboard process environment. A project-root `.env` also works, including quoted values and an optional `export` prefix. Environment values take precedence. Git ignores the file, but OneDrive can still sync it. Remove the key from both locations to disable new requests.

With the dashboard open, a fresh queue or skip for the selected ticker automatically requests a review. Other states and the demo have a manual button. Each uncached team review can make three billable OpenAI Responses API calls. Only dated strategy evidence and the replay decision are sent. Tickers, account data and broker credentials are excluded. The reviewers classify the evidence and select details. Python checks their answers and renders the wording and figures locally. The optional cache lives under `%LOCALAPPDATA%/dr1` on Windows or `~/.cache/dr1`. The existing Ollama report selector is separate.

Run `python evaluate_reviews.py` to preview four fictional cases offline. Add `--paid --limit 1` to compare one team and one single-agent review without caching (up to four calls per case). For historical cases supply `--csv prices.csv --as-of 2025-05-22` with ordered daily `time,open,high,low,close` rows and ISO dates. Repeat `--as-of` for more cutoffs. The cutoff day is excluded. Inspect validation failures, elapsed time and token usage. Supply `--rates INPUT OUTPUT` in USD per million tokens for an uncached cost estimate on successful reviews. This benchmark measures explanation accuracy, not trading performance.

### OpenAI tracing

Tracing is on by default for new dashboard and paid evaluation runs. Open **View trace on OpenAI** on the review panel, or find **DR1 strategy review** in [OpenAI Traces](https://platform.openai.com/traces) under the project that owns the API key. Each step includes the request and local validation. A failure ends the run at the affected role. The single-agent evaluation has its own workflow.

The app sends a separate metadata-only trace with random IDs, workflow and role names, start and end times, and generic failure indicators. It omits prompts, answers, market and account data, and exception details. The model calls still receive the evidence described above with `store=false`. The exporter uses the OpenAI Agents SDK wire format directly and adds no dependency.

Set `OPENAI_AGENTS_DISABLE_TRACING=1` in the process environment or project `.env` to stop new OpenAI trace exports. Cached reviews reuse their original trace status. Older reviews have no trace. An upload failure leaves the review intact and never repeats a paid call. Acceptance confirms receipt only. Access depends on project permissions and retention settings. [OpenAI tracing documentation](https://openai.github.io/openai-agents-python/tracing/)

### Langfuse traces

Set both Langfuse project keys and the HTTPS origin for their region in the project-root `.env` or the dashboard process environment. For a Japan Cloud project, use the following settings with your own keys.

```dotenv
LANGFUSE_HOST=https://jp.cloud.langfuse.com
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
```

`LANGFUSE_BASE_URL` also works and takes precedence over `LANGFUSE_HOST` within the same source. Process values override file values. Set `LANGFUSE_TRACING_ENABLED=false` to disable Langfuse independently of OpenAI. Missing or invalid settings leave Langfuse off. Restart an existing dashboard after updating the code or process environment.

After an uncached review, select **View trace on Langfuse** in the panel. For a custom host, look up the displayed trace ID in your project. Paid evaluations print the ID as `langfuse_trace_id`. Cached reviews keep their original trace links and are never backfilled. Offline previews and broker operations do not generate traces.

Each review appears as one agent with a generation for each role that ran. Role timings include local validation. The trace includes the model, available input and output token counts, and generic failure indicators. It excludes prompts, answers, market and account data, and exception details. The exporter sends one [OpenTelemetry batch](https://langfuse.com/integrations/native/opentelemetry) without extra dependencies. A failed export leaves the review intact.

## Swing-trading policy

The market scanner and stock chart use the last 52 completed trading weeks. Each candle uses the first open, highest high, lowest low and final close, dated at the last trading session of the week. The week becomes eligible on Saturday UTC. Daily prices supply the 20-session liquidity check and account marks. The worker ranks confirmed watchlist entries and submits the closest eligible setups to Alpaca paper whenever a trade slot is available.

The weekly long DR1 setup requires a sideways base and a majority flush below an intact swing low (LP). A weekly candle at the lowest price of the setup must close strictly below the LP. A later bullish execution formation must close back at or above the LP to confirm. At confirmation the scanner uses the course's entry range and risk worksheet to record a buy, protective stop and target on a US$0.01 paper tick.

| Order | Local replay rule |
|---|---|
| Buy | First try one tick above the formation high. If the 2R target exceeds the pre-sweep high Y, calculate the highest whole-cent pullback limit that leaves room for 2R below or at Y. Skip the setup if that limit falls below the formation midpoint. Both order types become eligible the next session. |
| Sell stop | One tick below the lowest price from the first sweep through confirmation. Protection starts on the fill bar. |
| Sell target | For either entry type, 1R per share is the actual fill minus the protective stop. The target is the fill plus 2R. Both exits activate on the fill. A gap through an exit executes at the opening price. |

In the synthetic walkthrough, the LP is $101.00. The setup-low candle trades down to $100.01 and closes at $100.50. The next session confirms with a bullish pin closing at $103.75. The formation gives a $102.55-$105.00 entry range, a $100.00 stop and a $110.00 prior high. Paying $105.00 would leave only $5.00 of upside for $5.00 of risk. The worksheet gives a $103.33 limit. The following session fills it, and the position later sells at $109.99. A fill at $103.00 would instead set the target at $109.00.

## Reinforcement learning and validation

The scanner now defaults to DR1 rules; reinforcement learning is disabled. The legacy daily offline evaluator supports `DR1_SIGNAL_MODE=rl`. Selecting that mode pauses the weekly market strategy because its policy was trained on daily candles. It estimates the average after-cost reward for submitting a plan, grouped by breakout or pullback and by confirmation on the second or third session of the sweep. Skipping earns zero. A group must have at least 12 settled training examples and positive estimated reward. Cancelled orders contribute zero. Training excludes outcomes still open at the cutoff.

To train and test against prices fetched directly from Yahoo, choose a fixed list. The optional `--screen-db` command can sample an existing legacy stock-screen database; the default monitor no longer creates that file.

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

The default signal universe requires a market capitalisation of at least US$2 billion and a share price of at least US$10. The worker joins exchange listings with Nasdaq's bulk stock-screener snapshot daily. Both the screener price and the signal-day close must meet the price floor. New orders require complete fundamentals retrieved within the past 48 hours. A screen failure pauses new entries while existing DR1 members remain available for monitoring. Set `DR1_MIN_MARKET_CAP_USD` and `DR1_MIN_SHARE_PRICE_USD` in the monitor environment to change the cutoffs.

If Nasdaq fundamentals are unavailable, the worker requests Yahoo quotes for every supported exchange listing in batches of 200. The public quote service uses an anonymous session held in memory; no personal Yahoo login is needed. The full set is refreshed only after every batch succeeds. Missing or unsupported equity fundamentals still exclude a stock. The terminal reports screening progress, monitored symbols, watchlist sync errors and paper execution status.

Run `python monitor.py` and `python dashboard.py` in separate terminals, then open [Market signals](http://127.0.0.1:8765/). The page reads the DR1 watchlist from Alpaca and refreshes its membership and selected stock's regular-session USD price every minute. Each quote carries the provider's observation time, including after the market closes. Weekly chart data is rebuilt on demand and cached in memory for 15 minutes. An empty or unavailable watchlist has an explicit state; it does not fall back to a local shortlist.

The worker refreshes the exchange listings daily, screens supported USD equities and builds the latest 52 completed weekly candles. The worker saves confirmed setups to DR1, including those deferred by the five-trade limit. Discovery-only mode also saves qualifying setups there. The watchlist keeps previous members and reflects manual edits in Alpaca. Existing members receive priority for price-history checks every 15 minutes. Failed watchlist additions are retried.

Run from the repository root with Python 3.11 or newer. The core uses the standard library.

1. Start `python dashboard.py` and open http://127.0.0.1:8765. Select a ticker in **Market signals** to update its chart in place. The list retains its scroll position when selecting a ticker and when the page refreshes. Chart markers show the strategy replay for that stock.
2. Run `python monitor.py` for market-wide discovery, DR1 watchlist monitoring and qualifying automatic paper orders. No SQLite file is opened in this default flow. Already shortlisted symbols remain monitored if they leave the entry screen. Yahoo price history and Nasdaq listings/fundamentals remain the market data feeds.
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

The default worker refreshes listings and fundamentals, scans for weekly confirmations and submits paper brackets. To process just the saved symbols once, run `python monitor.py --once --watchlist-only` with the continuous worker stopped. Add `--max-new-orders 4` to cap that pass at four new submissions. Both paths recover orders by client ID and count an existing fill for the same setup. Use `--no-submit-paper` for discovery alone. The legacy `--symbol` replay uses its own local database.

The latest completed week's unblocked setup supplies the entry, stop and target. An eligible setup requires 20 completed sessions averaging at least $10m of daily dollar volume and room for at least 2R before the prior high. The paper account can have up to five active trade symbols. A held position or an outstanding buy reserves one slot for its symbol, including during a partial fill. With one position and no other reservations, the worker can submit four new buys.

The worker ranks eligible entries by `abs(planned entry - latest regular-session price) / latest regular-session price`, smallest first, with alphabetical ticker order breaking ties. The remaining setups can qualify in later scans when slots open. Each selected order uses whole shares, with planned risk capped at 1% of account equity and purchase value capped at 10% of equity and available funds after outstanding buy reservations.

Pullbacks submit a GTC buy limit. Breakouts request a GTC buy stop-limit with both trigger and purchase cap at the planned entry. Both requests include the original take-profit and stop-loss. Alpaca handles fills and activates the exits after the buy fully fills. The market signals page displays the latest DR1 buy status per symbol, and `/orders` displays the broker's order history. See [paper execution](docs/alpaca.md#automatic-paper-execution).

Alpaca stores the watchlist and submitted orders. Deterministic account/symbol/session client IDs and broker lookup prevent resubmitting an existing setup. Unsent decisions and market caches are ephemeral. A loopback socket on port 8766 permits one watchlist monitor on this computer and releases automatically when it exits. Run only one execution worker per account; this local lock does not coordinate other computers.

## Previous IBKR connection

The optional **IBKR paper** page at `/ibkr` reads account balances, positions and open orders from a local TWS Paper Trading session. Follow the [IBKR connection setup](docs/ibkr.md), then run `python ibkr.py` to verify access. This read-only adapter is separate from the main Alpaca account pages. The official IBKR Python API is an optional dependency.

## Assessment evidence

[Original five-bar prototype presentation](docs/DR1-assessment.pptx) · [Architecture](docs/architecture.md) · [Agent design](docs/agents.md) · [Responsible AI](docs/responsible-ai.md) · [Security register](docs/security.md) · [Delivery pipeline](docs/pipeline.md)

The optional local simulator starts with US$100,000 shared across all symbols; this is independent of the balance returned by Alpaca. Each simulated buy risks up to 1% of the previous session's marked equity, capped by available cash. When several buys trigger in one session, the earliest placed order has priority, with ticker order breaking ties. Sale proceeds become available for new buys the following session. Legacy SQLite replay and research modules remain available, but the default monitor does not update their saved account.

For legacy SQLite replay, saved plans and daily prices survive restarts. A gap longer than seven calendar days leaves a simulated outstanding order or position at its last verified state until the missing prices are recovered. The opt-in individual-stock report groups its stored daily history into the same 52-week window. Independent agreement with course-labeled charts and out-of-sample profitability remain unverified.
