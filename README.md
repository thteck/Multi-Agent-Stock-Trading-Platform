# Multi-Agent Stock Trading Platform

The **Daily Analyst** scans completed sessions and the **Weekly Analyst** scans completed weeks. The **Trade Selector** ranks plans from their watchlists and asks the **Risk Agent** how many shares it can buy and how many trade slots remain. Only the selector can submit Alpaca paper orders. These decisions run locally.

**`python monitor.py` enables automatic paper orders by default.** To see what the selector would choose without placing orders, run `python monitor.py --selector shadow` or `python monitor.py --no-submit-paper`. Both modes need [Alpaca paper access](docs/alpaca.md) to check the account and calendar. Run `python dashboard.py` separately and open [Market signals](http://127.0.0.1:8765/).

## Strategy review pilot

Run `python dashboard.py --port 8877` and open the [fictional example](http://127.0.0.1:8877/review-demo) or select a ticker on [Market signals](http://127.0.0.1:8877/). The example needs no broker. The comparison uses DR1 rules mode. It never submits orders or changes the separate monitor's policy.

The four independent replays compare daily, weekly, either trigger, and daily with confirmation from the most recently completed week. Each starts with separate capital for this ticker, uses daily fills and excludes costs. Either trigger allows one pending entry or open position. Simultaneous triggers use the daily bracket once. Queue means eligible for simulation, with no guarantee of a fill. Daily evidence becomes available the next UTC day and weekly evidence on Saturday. These are assumed availability dates. The replay cannot distinguish a missing session from a holiday or reconstruct data revisions. Daily and weekly DR1 are related strategies.

Set `OPENAI_API_KEY` and optionally `OPENAI_MODEL` (default `gpt-6-luna`) in the dashboard process environment. A project-root `.env` also works, including quoted values and an optional `export` prefix. Environment values take precedence. Git ignores the file, but OneDrive can still sync it. Remove the key from both locations to disable new requests.

The selector shows one short summary beside the chart. Opening a plan with a recognized decision reason automatically requests a billable OpenAI summary when a key is configured. The model receives only the timeframe, decision state and standardized reason. The dashboard immediately displays a local summary while it waits, and reuses completed summaries in memory. The fictional demo offers a separate, click-to-run strategy review. In the original read-only Alpaca DR1 view, a fresh simulated queue or skip can automatically request a review. Each timeframe analyst calls a read-only tool for its own completed bar. The Strategy Reviewer calls a tool that returns both bars, the analysts’ findings and the replay decision. Tickers, account data and broker credentials stay local. Each role makes one OpenAI Responses API request for its tool and one for its answer, up to six billable requests per uncached team review. Python validates the answers and renders the wording locally. The review cache lives under `%LOCALAPPDATA%/dr1` or `~/.cache/dr1`.

Run `python evaluate_reviews.py` to preview four fictional cases offline. Add `--paid --limit 1` to compare one team and one single-agent review without caching (up to eight calls per case). For historical cases supply `--csv prices.csv --as-of 2025-05-22` with ordered daily `time,open,high,low,close` rows and ISO dates. Repeat `--as-of` for more cutoffs. The cutoff day is excluded. Inspect validation failures, elapsed time and token usage. Supply `--rates INPUT OUTPUT` in USD per million tokens for an uncached cost estimate on successful reviews. This benchmark measures explanation accuracy, not trading performance.

### OpenAI tracing

Tracing is on by default for new dashboard and paid evaluation runs. Open **View trace on OpenAI** on the review panel, or find **DR1 strategy review** in [OpenAI Traces](https://platform.openai.com/traces) under the project that owns the API key. Each step includes the request and local validation. A failure ends the run at the affected role. The single-agent evaluation has its own workflow.

The app sends a separate metadata-only trace with random IDs, workflow, role and tool names, start and end times, and generic failure indicators. It omits prompts, answers, market and account data, and exception details. The model calls still receive the evidence described above with `store=false`. The exporter uses the OpenAI Agents SDK wire format directly and adds no dependency.

Set `OPENAI_AGENTS_DISABLE_TRACING=1` in the process environment or project `.env` to stop new OpenAI trace exports. Cached reviews reuse their original trace status. Older reviews have no trace. An upload failure leaves the review intact and never repeats a paid call. Acceptance confirms receipt only. Access depends on project permissions and retention settings. [OpenAI tracing documentation](https://openai.github.io/openai-agents-python/tracing/)

### Langfuse traces

Set both Langfuse project keys and the HTTPS origin for their region in the project-root `.env` or the relevant process environment. The monitor traces market scans and trade selection. The dashboard traces replays, risk checks and optional model reviews. For a Japan Cloud project, use the following settings with your own keys.

```dotenv
LANGFUSE_HOST=https://jp.cloud.langfuse.com
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
```

`LANGFUSE_BASE_URL` also works and takes precedence over `LANGFUSE_HOST` within the same source. Process values override file values. Set `LANGFUSE_TRACING_ENABLED=false` to disable Langfuse independently of OpenAI. Missing or invalid settings leave Langfuse off. Restart existing dashboard and monitor processes to load code updates.

Open **View selector trace on Langfuse** to inspect a selection pass. Expand **Trade Selector** to follow quote retrieval, ranking, broker checks and candidate evaluation. Expand **Risk Agent** to see the actual capacity and sizing calls. A submission appears only when the selector invokes the paper broker. Repeated checks have their own observations even when the decision stays the same.

In Langfuse, **DR1 market scan** groups parallel daily and weekly analyst work for one batch of stocks. A confirmed plan's **Publish plan to Trade Selector** event carries the same opaque plan reference used in later selection passes. Scan traces export in the background. Dashboard replay traces show the analysts, paper simulator, report planner and report tool when each runs. The account trade capacity view records the Risk Agent’s slot check.

In new traces, **Total Tool Calls** and **Top 20 Called Tools** count each invocation, including repeated calls and calls that fail during execution. The step that invokes a tool records its name and execution span ID. In an AI review, the generation that requested the tool records the call after validation. Tool arguments are redacted. Earlier traces retain their original counts.

After an uncached AI review, select **View trace on Langfuse** in the review panel. For a custom host, look up the displayed trace ID in your project. Paid evaluations print `langfuse_trace_id`. Cached reviews keep their original links. Offline previews do not generate traces.

Expand an agent in a review trace to see the model request for evidence, the validated tool call, the model’s answer and local validation in execution order. The Strategy Reviewer also records the handoff from the analysts. Each generation carries its own available token counts. Failed steps show a generic error. Prompts, tool arguments and results, tickers, prices, balances, credentials and exception text stay out of the trace. The exporter sends metadata using [Langfuse’s OpenTelemetry endpoint](https://langfuse.com/integrations/native/opentelemetry).

## Swing-trading policy

Both analysts use the same daily price feed. The Daily Analyst checks completed sessions from the next UTC day. The Weekly Analyst groups sessions into up to 52 completed weeks, eligible from Saturday UTC. A weekly candle uses the first open, highest high, lowest low and last close, dated at the final trading session of the week. The selector checks the broker calendar, including holiday weeks.

On either timeframe, the long DR1 setup requires a sideways base and a V-shaped swing low (LP). Price must rebound once, then return near the original low without breaking it. The majority flush below LP can begin on the very next bar. See the [rule definitions](docs/agents.md) for the range-based thresholds. In the walkthrough, price tests $101 twice. A candle at the lowest price of the setup must close strictly below the LP. A later bullish formation must close back at or above the LP to confirm. Each plan keeps its own entry, protective stop and target. The following fill rules apply to local replay.

| Order | Local replay rule |
|---|---|
| Buy | First try one tick above the formation high. If the 2R target exceeds the pre-sweep high Y, calculate the highest whole-cent pullback limit that leaves room for 2R below or at Y. Skip the setup if that limit falls below the formation midpoint. Both order types become eligible the next session. |
| Sell stop | One tick below the lowest price from the first sweep through confirmation. Protection starts on the fill bar. |
| Sell target | For either entry type, 1R per share is the actual fill minus the protective stop. The target is the fill plus 2R. Both exits activate on the fill. A gap through an exit executes at the opening price. |

In the synthetic walkthrough, the LP is $101.00. The setup-low candle trades down to $100.01 and closes at $100.50. The next session confirms with a bullish pin closing at $103.75. The formation gives a $102.55-$105.00 entry range, a $100.00 stop and a $110.00 prior high. Paying $105.00 would leave only $5.00 of upside for $5.00 of risk. The worksheet gives a $103.33 limit. The following session fills it, and the position later sells at $109.99. A fill at $103.00 would instead set the target at $109.00.

## Reinforcement learning and validation

The selector requires DR1 rules mode. Setting `DR1_SIGNAL_MODE=rl` pauses new selections on both timeframes. The optional policy used for legacy daily research estimates after-cost reward by entry type and confirmation timing. Skipping earns zero. Each group needs at least 12 settled training examples and positive estimated reward. Cancelled orders contribute zero. Training excludes outcomes still open at the cutoff.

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

The default universe requires market capitalisation of at least US$2 billion and a share price of at least US$10. The monitor checks exchange listings against a Nasdaq screen daily. Both the screener price and the confirmation close must meet the price floor. New orders require fundamentals retrieved within the past 48 hours. A screen failure pauses new entries. Set `DR1_MIN_MARKET_CAP_USD` and `DR1_MIN_SHARE_PRICE_USD` in the monitor environment to change the cutoffs.

If Nasdaq fundamentals are unavailable, the worker requests Yahoo quotes for supported listings in batches of 200. It refreshes the full set only after every batch succeeds. Missing or unsupported fundamentals exclude a stock. The terminal reports screening and selector status.

[Market signals](http://127.0.0.1:8765/) shows **All**, **Daily** and **Weekly**. All shows a ticker once and keeps both plans separate. Select a ticker to see its saved confirmation chart, decision and reason. The quote at decision may differ from the latest displayed regular-session quote. Check the mode and update time. The page refreshes every minute and warns when a snapshot is over three minutes old.

The monitor writes both lists, decisions and 30 days of removals to `selector.json` under `%LOCALAPPDATA%/dr1/<project-id>/` or `~/.cache/dr1/<project-id>/`. This file contains symbols, prices and chart evidence. On restart, active plans need a fresh scan. A removed confirmation cannot return when the price retreats. The [original Alpaca DR1 list](http://127.0.0.1:8765/?frame=legacy) is available separately.

**Sharing watchlists between computers.** Each market-wide monitor automatically updates the **DR1 Daily** and **DR1 Weekly** watchlists in its configured Alpaca paper account. Use the same paper account on both computers and open [Cloud watchlists](http://127.0.0.1:8765/?frame=cloud) to see their shared ticker membership. The dashboard opens this view automatically on a machine without a selector snapshot. Prices, charts and decision summaries use each computer's local snapshot.

Run `python monitor.py --selector shadow` on a computer used only to scan and publish. Both computers may publish. Use at most one paper-order worker for the account. The scanners reconcile individual tickers so an update for one symbol preserves the other computer's updates for different symbols. If they disagree about the same ticker and timeframe, the latest membership change at Alpaca takes effect.

Run from the repository root with Python 3.11 or newer. The core uses the standard library.

1. Start `python dashboard.py`. The dashboard displays results and cannot submit orders.
2. Start `python monitor.py --selector shadow` for a preview or `python monitor.py` for automatic paper orders. Stop the worker before switching modes. No SQLite database is required for the selector.
3. **Orders & trades** at `/orders` or `/trades` shows account balances, current positions and all Alpaca orders, with links to older orders. **Trade history** at `/history` shows an expandable journal of completed stock trades, monthly results, win/loss statistics and P&L charts. Use the links inside the journal to browse older execution pages or return to the newest page. These pages refresh every minute and require the [Alpaca connection](docs/alpaca.md). The local simulator has its own orders, positions and trade journal at `/simulation/orders`, `/simulation/trades` and `/simulation/history`. The synthetic walkthrough is at `/?source=demo`.
4. For optional free-text routing, configure an installed local Ollama model via `DR1_LOCAL_MODEL` before starting the UI. Fixed report buttons work independently.
5. Run `python -m unittest -v`. To replay your own daily bars, use `python paper.py bars.csv` with the header `time,open,high,low,close` and ISO dates in chronological order. The original annotated example runs with `python paper.py sample.csv`.

## Alpaca paper account

The account pages use Alpaca paper data. Open `/orders` or `/trades` for balances, positions and orders together. Open `/history` for the trade journal. The combined page shows one list of all broker orders, including pending entries, held bracket legs, filled buys and canceled orders. The legacy account link `/?source=live` also opens Alpaca data. Follow the [Alpaca setup](docs/alpaca.md) to add paper credentials locally. Connection failures show an unavailable state rather than simulated balances. TWS is not needed.

To scan and automatically submit qualifying paper orders, run the following commands in separate terminals from the repository root.

```powershell
$env:DR1_SIGNAL_MODE = "rules"
.\.venv\Scripts\python.exe monitor.py
```

```powershell
$env:DR1_SIGNAL_MODE = "rules"
.\.venv\Scripts\python.exe dashboard.py
```

`--selector paper` explicitly selects the default. `--selector shadow` and `--no-submit-paper` each disable submission. `--watchlist-only` restricts discovery and order eligibility to members of the existing Alpaca DR1 list. It never creates or edits that list. `python monitor.py --once --watchlist-only --max-new-orders 4` can submit up to four new paper orders in one pass. The legacy `--symbol` option is a local replay.

Each plan must come from the latest eligible candle on its timeframe. It needs 20 completed sessions averaging at least $10m of daily dollar volume and room for 2R before the prior high. Positions and working buys reserve up to five symbols, counting a partially filled buy and its position once.

A fresh quote **strictly more than 2% above entry** removes just that plan, even if no slots are free. At a $100 entry, $102.00 stays and $102.01 removes it. A drop never triggers this rule. A newer candle or loss of eligibility can retire a plan separately. Removal never cancels a working order or closes a position.

The selector ranks eligible plans by `100 × abs(price − entry) / entry`. Smaller gaps win. Ties favor the earlier confirmation availability time, then ticker and timeframe. At most one plan per ticker wins. Stale quotes and unmet entry conditions defer a plan. The selector rechecks the price and account before submission. Proximity does not predict profitability.

The Risk Agent rounds the buy quantity down to whole shares. It caps planned loss at the stop at 1% of equity and purchase value at the smaller of 10% of equity or available funds after reservations. An assessed watchlist plan shows its share count, dollar value, planned stop loss and remaining slots. Shadow selections reserve capacity for that pass. The trade history page shows current unoccupied portfolio slots even when there are no qualifying setups. [Account trade capacity](http://127.0.0.1:8765/history#risk-capacity)

Pullbacks use a GTC buy limit. Breakouts use a GTC stop-limit capped at the trigger. Each request includes that plan’s original target and stop. Alpaca activates exits after the buy fills completely. See [paper execution](docs/alpaca.md#automatic-paper-execution).

Stable client IDs distinguish daily and weekly confirmations and preserve compatibility with existing weekly orders. The worker checks Alpaca before submission. Both modes share a loopback lock on port 8766, released on exit. Run only one paper-order worker per account across computers. Existing broker orders can still fill while the worker is stopped or in shadow mode.

## Previous IBKR connection

The optional **IBKR paper** page at `/ibkr` reads account balances, positions and open orders from a local TWS Paper Trading session. Follow the [IBKR connection setup](docs/ibkr.md), then run `python ibkr.py` to verify access. This read-only adapter is separate from the main Alpaca account pages. The official IBKR Python API is an optional dependency.

## Assessment evidence

[Original five-bar prototype presentation](docs/DR1-assessment.pptx) · [Architecture](docs/architecture.md) · [Agent design](docs/agents.md) · [Responsible AI](docs/responsible-ai.md) · [Security register](docs/security.md) · [Delivery pipeline](docs/pipeline.md)

The optional local simulator starts with US$100,000 shared across all symbols; this is independent of the balance returned by Alpaca. Each simulated buy risks up to 1% of the previous session's marked equity, capped by available cash. When several buys trigger in one session, the earliest placed order has priority, with ticker order breaking ties. Sale proceeds become available for new buys the following session. Legacy SQLite replay and research modules remain available, but the default monitor does not update their saved account.

For legacy SQLite replay, saved plans and daily prices survive restarts. A gap longer than seven calendar days leaves a simulated outstanding order or position at its last verified state until the missing prices are recovered. The opt-in individual-stock report groups its stored daily history into the same 52-week window. Independent agreement with course-labeled charts and out-of-sample profitability remain unverified.
