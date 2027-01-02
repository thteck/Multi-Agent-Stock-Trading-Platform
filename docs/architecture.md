# DR1 system architecture

The Multi-Agent Stock Trading Platform scans US equities for a price pattern called **DR1**, ranks possible entries, and can send bracket orders to an Alpaca paper account. Each bracket combines a buy order with a protective stop and a profit target. The same pattern detector supports historical simulations and offline learning. These workflows share Python code but keep separate records and make different decisions.

**Only the Trade Selector in paper mode can submit or cancel orders.** The Daily Analyst, Weekly Analyst, Trade Selector and Risk Agent are deterministic Python components. Language models explain recorded decisions or select reports. A trained policy can become the default for Backtesting only.

[Runtime](#runtime-and-authority) · [Market data](#from-market-data-to-a-plan) · [Orders](#from-a-plan-to-a-paper-order) · [Dashboard](#dashboard-and-account-views) · [Simulations](#historical-replay) · [Learning](#offline-learning) · [AI](#model-access-and-tracing) · [Storage](#state-and-recovery) · [Verification](#delivery-and-verification)

## System diagram

The [agent and service map](system-architecture.html) connects each workflow to a searchable [function index](system-architecture.html#functions). It covers named Python definitions, browser functions and the PostgreSQL functions in the Supabase migration. [Print the one-page map](../output/pdf/dr1-agents-and-services.pdf).

[Open the diagram](architecture.svg) · [Print the A4 PDF](../output/pdf/dr1-architecture.pdf) · [Open the local explorer](architecture-map.html)

![Daily and weekly analysts send plans to the Trade Selector, which checks the account and asks the Risk Agent for a share count before sending a paper order to Alpaca. The dashboard combines local decisions, broker fills and backtest results.](architecture.svg)

In the [local explorer](architecture-map.html), select a component to see what it reads, what it decides and which files implement it. Follow the two paths into the dashboard to compare a saved decision in `selector.json` with actual fills at Alpaca. The analysts set a **2R target**, which means the planned gain is twice the planned loss at the stop.

Choose **Detailed map** and then **Trace** to highlight a workflow across the individual agents, stores and services. Matching letter badges identify shared services and stores. The full map is also available as an [SVG](architecture-detailed.svg) or [A2 PDF](../output/pdf/dr1-architecture-detailed.pdf).

## Runtime and authority

The normal deployment runs a monitor and a dashboard as separate processes on one computer. The operator starts each independently. Within a process, agents call Python functions and exchange dictionaries. Between processes, the dashboard reads the monitor's saved snapshot and queries the broker independently. No message queue, shared application server or running model is required for selection.

```mermaid
flowchart TB
    Feed["Nasdaq and Yahoo Finance"] -->|Market data| Monitor["Monitor"]
    Monitor <-->|Watchlists and orders| Broker["Alpaca paper API"]
    Monitor -->|Save decisions| Plans[("selector.json")]
    Trainer["Offline trainer"] --> Runs[("experiments.sqlite3")]
    Collector["Legacy feeds"] --> Legacy[("market.sqlite3")]
    Broker -->|Account and lists| UI["Dashboard"]
    Plans -->|Plan evidence| UI
    Runs -->|Tested policy| UI
    Legacy -->|Local replay| UI
    UI -->|HTTP on loopback| Browser["Local browser"]
```

Arrows show the main data transfers. The dashboard also fetches chart and backtest data directly. The trainer can run in the dashboard process or separately. Optional review, tracing, IBKR and backup connections are described below.

| Entry point | Work it owns | External effects |
|---|---|---|
| [`python monitor.py`](../monitor.py) | Runs the two analysts, selector and account reconciliation. **Paper is the default**, including with `--once`. | Reads market and account data, publishes watchlist membership, submits qualifying buys and requests cancellation of eligible retired orders. |
| `python monitor.py --selector shadow` | Runs the same discovery and ranking. Reserves hypothetical orders for one pass. `--no-submit-paper` also selects shadow mode. | Reads broker data and can publish watchlists. Cannot submit or cancel orders. |
| [`python dashboard.py`](../dashboard.py) | Serves the browser, reads snapshots, reconstructs journals, runs backtests and controls prepared training runs. | Reads market and broker data. Configured reviews and tracing can send outbound requests. Has no order endpoint. |
| [`python learning.py <action>`](../learning.py) | The `prepare`, `train`, `status` and `test` commands manage experiments and evaluate policies. | Preparation can download prices. Training replays frozen inputs locally. Cloud replication runs separately. |
| `python monitor.py --symbol AAPL` | Collects one of `AAPL`, `MSFT` or `NVDA` for the older SQLite replay. | Downloads market data and updates the selected local database. Bypasses the selector. |

**Independent controls.** `--watchlist-only` restricts discovery to the separate Alpaca **DR1** list. It still permits order submission in paper mode. `--once --max-new-orders N` caps submission attempts in a single paper pass at 1–5. `python -m selector_monitor sync-off` disables publication of **DR1 Daily** and **DR1 Weekly** for this checkout. `sync-on` restores it. Neither publishing setting changes order authority.

The [monitor lock](../watchlist_monitor.py) binds `127.0.0.1:8766` for both modes. The socket provides local exclusion and serves no requests. Run one paper worker per account across machines. The lock cannot coordinate another computer, and manual trades may change exposure between broker reads.

## From market data to a plan

[`run_selector`](../selector_monitor.py) owns the loop. [`WatchlistMonitor`](../watchlist_monitor.py) schedules work, a four-thread pool downloads histories, and the monitor applies completed results to its in-memory watchlists. The intervals are scheduling targets. Network calls and rate limits can delay them.

| Stage | Input and decision | Timing and failure behavior |
|---|---|---|
| Discover | [`market_scan.universe`](../market_scan.py) merges Nasdaq Trader's Nasdaq and other-listed directories. It excludes test issues, ETFs and unsupported symbols. The [watchlist adapter](../alpaca_watchlist.py) translates class shares between `BRK-B` and `BRK.B`. | Full scans prioritize shared Daily and Weekly members plus locally active plans. A shared ticker still needs local confirmation. Restricted scans require the legacy list to be available. Membership refresh is due every 60 seconds. |
| Screen | Nasdaq supplies capitalization and last price. If that request fails, [Yahoo fundamentals](../market_fundamentals.py) checks batches of up to 200. Defaults are **at least $2 billion** and **at least $10** per share, set by `DR1_MIN_MARKET_CAP_USD` and `DR1_MIN_SHARE_PRICE_USD`. | Refresh after 24 hours on success or retry after 10 minutes on failure. Missing values cannot qualify. A failed screen blocks new orders. |
| Inspect | `market_scan.inspect_frames` fetches one two-year Yahoo daily history per symbol. [`monitor.stock_chart`](../monitor.py) checks symbol, instrument and USD currency. The scanner excludes the current UTC date, rejects weekend sessions and cuts history at duplicate days or gaps over seven days. | Symbols become due again after 15 minutes or a strategy version change. A throttled batch triggers a 60-second wait. An unavailable observation counts as an attempt but cannot validate a plan. |
| Select | `SelectorMonitor._select_and_save` checks screen readiness, the required membership source and DR1 rules mode. Initial ranking waits until every eligible ticker has been attempted. | Selection is due every 60 seconds. A one-pass run forces a final check. Completed confirmations can publish earlier, at the end of a scan batch. |

### What the analysts share

Both analysts use [`dr1.scan`](../dr1.py). The daily path uses a 252-session pivot lookback. Daily candles become available the next UTC day. [`weekly.released_weeks`](../weekly.py) combines Monday–Friday sessions into a candle dated at the last trading session and releases it on Saturday UTC. The weekly analyst uses up to 52 completed weeks. The broker calendar later checks which session actually closed the week, including holidays.

1. The detector finds a swing low, a rebound and a retest that holds support. It requires a sideways base of at least five bars and a qualifying sweep below support.
2. A candle at the setup low must close below support. A later bullish formation must reclaim it on bar two or three, counting the sweep as bar one.
3. `long_plan` sets the stop one cent below the setup low. It tries a breakout one cent above the formation high. If a target at twice the entry-to-stop distance would exceed the prior peak, it tries a lower pullback entry inside the allowed range. An infeasible plan is discarded.
4. `latest_event` runs a local [paper replay](../paper.py) to identify blocked setups. The selector receives only an unblocked confirmation on the latest bar, with chart candles, pattern evidence, prices and trailing daily dollar volume. See the [full DR1 rules](agents.md#daily-dr1-rules).

### Three different records for one ticker

| Record | Identity | Meaning |
|---|---|---|
| Analyst plan | `(frame, symbol)` for the current plan, `(frame, symbol, bar)` for a confirmation | [`Watchlists.observe`](../selector_store.py) can hold a daily and weekly plan simultaneously. A random `plan_id` links the local evidence to a trace. |
| Shared membership | Watchlist name and ticker | The monitor synchronizes only the symbols and timeframes it assessed. Membership carries no chart, risk decision or order instruction. A failed publish stays pending for retry. |
| Broker order | Stable `client_order_id` plus Alpaca's order ID | [`execution.identifier`](../execution.py) hashes the account, symbol and confirmation timestamp. Daily timestamps have a `daily:` prefix to distinguish the timeframe while preserving earlier weekly IDs. Strategy upgrades leave this key unchanged. |

## From a plan to a paper order

[`PaperExecutor.select`](../watchlist_execution.py) serializes a selection pass. It fetches quotes concurrently, then evaluates orders one at a time so each accepted or hypothetical buy affects the next decision. The sequence shows a candidate that reaches ranking.

```mermaid
sequenceDiagram
    participant M as Monitor
    participant S as Trade Selector
    participant Q as Yahoo
    participant A as Alpaca paper
    participant R as Risk Agent
    M->>S: Eligible candidates
    S->>Q: Session quotes
    S->>A: Read clock and trading calendar
    S->>S: Filter and rank
    S->>A: Read account, positions and open orders
    S->>A: Reconcile by client ID
    S->>R: Check occupied symbols and available slots
    S->>A: Check asset eligibility
    opt Paper mode
        S->>Q: Refresh quote
        S->>A: Refresh account, clock and sessions
        S->>S: Recheck priority
    end
    S->>R: Validate funding and size the bracket
    R-->>S: Whole shares or blocking reason
    alt Blocked
        S-->>M: Defer or skip
    else Shadow
        S-->>M: Reserve for this pass
    else Paper
        S->>A: Submit validated bracket
        A-->>S: Order status or uncertain outcome
        S-->>M: Record or pause
    end
    M->>M: Save snapshot
```

### Eligibility, ranking and sizing

- **Time and price.** The confirmation must match the latest eligible session. The plan check must be less than 15 minutes old and the screen no more than two days old. The regular-session USD quote must be within 120 seconds of the broker clock when open or the latest session close when closed. A qualifying closing quote can support an order outside market hours.
- **Retire or defer.** A superseded confirmation, a clear scan or a known screen disqualification can retire a plan. A fresh quote **strictly above 102% of entry** also retires it, even with no free slots. Exactly 102% does not. Stale quotes, a breached pullback floor, or a breakout already at its trigger defer entry. The selector uses this cutoff independently of the older `DR1_MAX_ENTRY_GAP_PCT` check.
- **Rank.** Sort by `abs(price − entry) / entry`, then earliest availability, ticker and timeframe. Agreement between analysts adds no priority. A changed price that alters the ordering can postpone the remaining candidates until the next ranking.
- **Validate.** The account must be active, unblocked and denominated in USD. The asset must be a tradable US equity. [`order_plan`](../execution.py) checks 20 sessions averaging at least $10 million in daily dollar volume, cent prices, the entry range and an exact 2R target at or below the prior peak. Here **1R** means the planned loss at the stop.
- **Reserve.** [`RiskAgent`](../risk_agent.py) counts up to five distinct symbols across nonzero holdings, all working orders including exits, and acknowledged buys still missing from the account snapshot. A partial position and its working order occupy one slot. It subtracts reported outstanding buys from cash, takes the smaller of that amount and buying power, then subtracts unreported commitments. A buy without a reliable price cap can block sizing.
- **Size.** Divide a fixed $1,000 by the planned entry minus stop and round down to whole shares. Insufficient funds defer the entire order. The current account equity must be positive but does not resize the budget.

**Worked example.** A $103.33 pullback with a $100.00 stop gives 300.3003 model shares. The paper bracket requests 300 shares, commits $30,999 and targets $109.99. The planned loss at the stop is $999. With four held symbols, an acknowledged buy for this fifth ticker leaves zero slots even before it appears in the orders response. A later cancellation request alone does not free the slot.

### Submission and reconciliation

[`alpaca_execution.submit`](../alpaca_execution.py) accepts only a whole-share, good-till-canceled buy bracket with extended hours disabled, a protective stop and a take-profit limit. A pullback uses a limit buy. A breakout uses a stop-limit buy with trigger and cap both at entry. The transport uses the fixed Alpaca paper host. The dashboard has no route to this operation.

| Event | Selector behavior |
|---|---|
| Order already exists for this confirmation | Verify the identity and skip a duplicate. A 422 response also triggers a client-ID lookup before the worker classifies it as rejected. |
| Response lost or account reconciliation incomplete | Pause further entries and look up uncertain submissions on subsequent passes. Pending records are in memory. Stable IDs and broker reads help recover after restart, but the broker write and local file update are separate operations. |
| Primary snapshot cannot be saved | After [short file-access retries](../selector_store.py), the [continuous monitor](../selector_monitor.py) holds the pending snapshot, pauses scans and order changes, and retries only the save. A one-pass run reports failure. A later failure saving optional trace metadata leaves the primary snapshot intact. |
| Fill precedes the position snapshot | Keep the exposure reserved. If the parent has fills but the account shows no exposure, inspect nested sell legs for evidence that the trade closed. |
| Plan retired | On a subsequent eligible paper pass, verify the matching DR1 buy parent again. Only a `new` or `accepted`, completely unfilled, good-till-canceled opening buy for an unheld symbol qualifies for cancellation. Keep its reservation until reconciliation. Restricted scans limit cancellations to current members. |
| Worker stops or switches to shadow | Existing orders remain at Alpaca. A fill can race a cancellation. The worker leaves partial fills, protective exits and manual orders alone. |

The plan states `deferred`, `skipped`, `selected` (shadow), `submitted` and `removed` describe selector decisions. Use broker orders and fills to establish what executed. See [paper execution and operational limits](alpaca.md#automatic-paper-execution).

## Dashboard and account views

[`DashboardServer` and `Handler`](../dashboard.py) use Python's `ThreadingHTTPServer` at `127.0.0.1:8765` by default. `--port` changes the dashboard port. Python renders HTML, tables and charts. Small JavaScript files refresh page sections, request summaries and update training controls. The browser never receives a broker credential.

| Browser request | Source and behavior |
|---|---|
| `GET /`, `/?frame=daily`, `/?frame=weekly` | [Market signals](../watchlist_dashboard.py) combines Alpaca membership with [local plan details](../selector_panel.py). A ticker from another machine may lack local evidence. On a membership read error the page labels its local fallback when available. |
| `GET /?frame=cloud`, `/?frame=legacy` | The cloud page lists the two shared watchlists. The legacy page reads **DR1**, shows recent DR1 orders and reconstructs a weekly chart and a four-rule comparison from Yahoo history. |
| `GET /market-quote?symbol=AAPL` | [Quote refresh](../market_quotes.js) runs about once a minute. The server caches feed responses by minute and can return a labeled saved price. This display cache never supplies the pre-submission quote. |
| `GET /orders`, `/trades`, `/history` | [Alpaca account views](../alpaca_dashboard.py) show the combined orders and positions page or the [fill-based journal](../trade_journal.py). `/alpaca` redirects to `/trades`. `/?source=live` without a symbol also reads the paper account. |
| `GET /ibkr` | [IBKR adapter](../ibkr.py) uses optional `ibapi` and the local TWS or IB Gateway socket, normally 7497 or 4002. It requires a unique or explicitly selected `DU` paper account. It reads account values, currencies, positions and open orders, then disconnects. [Connection setup](ibkr.md). |
| `GET /simulation/orders`, `/simulation/trades`, `/simulation/history` | Reconstruct the local account from SQLite. `/?source=live&symbol=AAPL` replays completed **weekly** bars from stored daily candles. `/?source=demo` uses a synthetic fixture. |
| `GET /backtest`, `/review-demo` | Both open with fictional data. Backtesting accepts a scope, date range and model. The review demo exposes a reproducible strategy comparison. |
| `GET /learning`, `/learning/status`, `POST /learning` | [Learning dashboard](../learning_dashboard.py) polls status every five seconds. Start prepares or trains a run. Pause and Resume operate on its checkpoints. Test requires an eligible candidate, a matching run and cycle, and an idle worker. The browser requests confirmation before submitting Test. |
| `POST /selector-summary`, `/strategy-review` | A decision digest or expiring handle identifies evidence already held by the server. The response contains explanatory content or status. |

**Request boundaries.** All three POST handlers check the local host, fetch site and matching HTTP origin. The root, backtest, review demo and learning GET handlers also check the local host and fetch site. These checks cover selected routes. The application has no user login or per-user account isolation and assumes a trusted local machine. Request logs record status codes without query strings.

**Account consistency.** [`alpaca.py`](../alpaca.py) provides read-only calls to `https://paper-api.alpaca.markets`. The account dashboard can reuse successful reads for 30 seconds. Execution uses fresh snapshots, fetching open orders in pages of 500 and failing if 20 pages are insufficient. Broker failures appear as unavailable account data. The dashboard never substitutes the simulated balance. The separate watchlist and execution transports share the paper host and reject redirects.

**Journal limits.** The orders view requests up to 100 orders of all statuses per page. The journal groups up to 100 fill activities per page into complete stock trades and weights partial fills by quantity. The newest page uses current positions as an anchor. The oldest can start flat. An intermediate page with neither boundary known cannot reliably reconstruct closed trades. Totals cover the trades reconstructed on that page and exclude fees. [Broker views and pagination](alpaca.md).

## Historical replay

[`backtest_dashboard.backtest_page`](../backtest_dashboard.py) pins one compatible tested model for the entire request. If none qualifies, the default is **Either signal**. Users can always choose one of the four original DR1 rules. An obsolete tested model ID returns HTTP 409 so a request cannot silently switch policies.

```mermaid
flowchart TD
    Symbols["Selected tickers"] --> History["Daily history plus warm-up"]
    History --> Events["Daily and weekly signals"]
    Events --> Rules["Entry rule"]
    Rules --> Sessions["Dated order instructions"]
    Model["Tested policy and costs"] -.-> Engine["Replay"]
    Sessions --> Engine
    Engine --> Single["One account per stock"]
    Engine --> Shared["Shared portfolio"]
    Single --> Stock["Per-stock trade details"]
    Shared --> Total["Equity, returns and journal"]
```

1. **Fix the universe.** A market run uses today's listing identifiers without today's price, capitalization or signal filters. A watchlist run fixes the requested membership once. Four workers can fetch Yahoo histories, each including up to 400 calendar days of context. Full-market progress streams on the original HTTP response. There is no persistent backtest job.
2. **Build time-ordered instructions.** [`strategy_review.backtest_window` and `instructions`](../strategy_review.py) keep warm-up bars out of the trading period. The rules accept a daily signal, a weekly signal, either signal with daily priority on a tie, or a daily signal with confirmation from the latest completed week.
3. **Replay the orders.** A setup queues an order that can first fill on a later session. A symbol can have one pending order or position. [`paper.py`](../paper.py) handles fills, cancellations and exits. If an ambiguous bar permits both exits, the stop wins. On an intraday pullback fill, a high alone cannot prove the target was reached after entry.
4. **Recompute the portfolio.** [`PortfolioBacktest`](../strategy_review.py) replays the underlying instructions across one $100,000 balance, including setups skipped by an independent account. Earlier signals have priority, then ticker. Today's sale proceeds can fund purchases next session. Individual stock results therefore cannot be added to obtain the portfolio result.
5. **Mark the end date.** Open positions use the last available close. Pending orders remain pending. ROI includes open positions, while realized R uses closed trades before fees. Annualized Sharpe uses daily equity returns including cash days, sample standard deviation, a zero risk-free rate and a √252 multiplier. A zero-variance series has no defined Sharpe.

### Why the same setup can produce different results

| Path | Sizing | Execution and costs |
|---|---|---|
| Paper selector | $1,000 planned risk at entry, whole shares, five-symbol capacity | The broker reports the actual fills. The selector checks quotes, eligibility, liquidity, reservations and buying power. |
| Original DR1 backtest | $1,000 risk at the actual simulated fill, fractional shares | Full funding required. Gaps through an exit settle at the bracket price. No simulated fees. |
| Tested policy backtest | Saved policy can skip, size or change the target. Fractional shares at fill. | [`Replay.run`](../learning_replay.py) recomputes decisions with portfolio cash and drawdown. Enhanced runs reserve slots and planned risk, charge saved costs including slippage and settle gap stops at the open. |
| Local account and strategy comparison | 1% of current equity at fill, whole shares capped by cash | [`portfolio.replay_days`](../portfolio.py) or `paper.replay` uses the opening price for gaps beyond an exit. No simulated fees. |

The standard selector does not write `market.sqlite3`. [`monitor.collect`](../monitor.py) maintains the optional single-symbol feed. [`market_scan.run_market`](../market_scan.py) is a legacy Python function for weekly scanning and local account observations. It has no standalone command-line entry point. [`execute_pending`](../execution.py) explicitly rejects SQLite order submission.

Original DR1 and classic backtests omit slippage. All backtests omit dividends. Current directories can omit delisted stocks, and later downloads can revise prices. A historical replay does not reproduce the selector's intraday checks. See [backtest assumptions](../README.md#how-the-replay-works).

## Offline learning

The learning workflow searches for a policy using stored observations. Its only automatic effect on the trading application is a possible change to the **Backtesting** default.

```mermaid
flowchart TD
    Source["Yahoo, CSV or SQLite"] --> Prep["Prepare DR1 instructions"]
    Prep --> Dev["First 80% of sessions"]
    Prep --> Hold["Reserved last 20%"]
    Dev --> Search["Grid, REINFORCE, PPO, Bayesian, hierarchical PPO and ensemble search"]
    Search --> Score["Four validation windows by default"]
    Score -->|Save each cycle| Save[("Experiment archive")]
    Save -->|Resume optimizer| Search
    Save -->|Selected policy| Test["One final comparison"]
    Hold --> Test
    Test -->|All criteria pass| Winner["New Backtesting default"]
    Test -->|Otherwise| Previous["Keep previous default"]
```

### Data, training and promotion

- **Prepare.** [`learning_data.py`](../learning_data.py) caches listing snapshots and histories by date range. It also accepts local CSV or SQLite input. Up to four processes compile replay instructions and retain the full calendar, including days without trades. Market preparation requires at least 80% coverage. The run records accepted and excluded tickers.
- **Split.** [`learning_experiment.split`](../learning_experiment.py) requires at least 100 distinct sessions. Each evaluation starts flat. Four expanding training windows start with 40%, 50%, 60% and 70% of sessions by default. Validation chains the next 10% from each. The last 20% is reserved for testing. Classic mode retains the original two windows and optional gross benchmark.
- **Search.** The grid compares 60 combinations of four rules, three risk sizes and five targets. [`learning_algorithms.py`](../learning_algorithms.py) rotates REINFORCE, [PPO](../learning_ppo.py), Bayesian optimization, [hierarchical PPO](../learning_hierarchy.py) and ensemble voting. Each rule, seed and window has independent state. Policies see [technical indicators and market regimes](../learning_features.py), [dated context](../learning_context.py), open exposure, pending risk and available cash. The [ranking and exit logic](../learning_selection.py) uses frozen training estimates for later windows. The trainer schedules 100 updates per optimizer, rule and seed by default and collects [diagnostics](../learning_diagnostics.py) every five updates.
- **Select.** The [training objective](../learning_objective.py) penalizes peak drawdown, time underwater, exposure, turnover and uneven returns. The default execution cost is five basis points plus two basis points of slippage per side. An eligible challenger must beat the retained validation Sharpe. The default **0.52** validation milestone only affects reporting. Training can continue past it.
- **Freeze and compare.** After at least one cycle and an eligible improvement, [`learning.final_test`](../learning.py) evaluates the selected latest-window policy once against DR1 and any compatible incumbent using the same dates, stocks and costs. Promotion requires a strictly higher defined net Sharpe than every comparison, a positive net return, at least 10 closed trades and at most 15% drawdown by default. A completed test freezes the run even when promotion fails.
- **Serve.** `learning.backtest_model` reads the latest promoted, completed run with a matching implementation hash. Starting another experiment leaves the previous compatible winner available. Read errors leave the original rules available. [Training and recovery guide](learning.md).

**Separate daily research policy.** [`evaluate_signals.py`](../evaluate_signals.py) uses a different 60/40 split and trains a [take-or-skip policy](../signal_policy.py) by entry type and confirmation bar. It can export a validated `dr1_policy.json` for compatible daily replay paths. [`configured_selection`](../signal_selection.py) reads this file or `DR1_RL_MODEL` when `DR1_SIGNAL_MODE=rl`. The two-timeframe monitor requires `rules`, the default. Selecting `rl` pauses new selector entries even with a validated file. The backtester explicitly builds its DR1 signals in rules mode.

## Model access and tracing

The term *analyst* appears in two places. The scanner computes signals locally. The optional OpenAI review uses analyst roles to explain a separate replay after the application has made its decision. No model response is an input to `PaperExecutor`. The [role guide](system-architecture.html#review) maps each reviewer to its read-only evidence tool and explains the Single Analyst comparison.

| Capability | What can leave the process | Validation and fallback |
|---|---|---|
| Replay question | With `DR1_LOCAL_MODEL` set, [`planner.choose_report`](../planner.py) sends up to 240 characters to local Ollama at `127.0.0.1:11434`. | Only `performance` and `exposure` are accepted. [`agents.analyse`](../agents.py) computes the report from the ledger. A five-second timeout or invalid reply selects performance. Explicit report choices bypass inference. |
| Watchlist summary | [`signal_list.js`](../signal_list.js) can automatically request a summary for the selected member. With an OpenAI key, [`selector_summary.py`](../selector_summary.py) sends a controlled setup description, timeframe and recognized decision or reason. | The server matches the decision digest to the current view. It bounds the text, checks terminology and keeps the local explanation when generation is unavailable or invalid. |
| Strategy review | The [legacy comparison and demo](../review_panel.py) use a server-side evidence handle valid for 15 minutes. [`openai_review.py`](../openai_review.py) sends selected dates, price levels, signals and the replay decision. The ticker and ledgers stay local. | Daily and Weekly reviewers each access their own evidence. A Strategy Reviewer sees both and the decision. Each role can request one [argument-free evidence tool](../review_tools.py). The application checks structured answers against the facts and renders the result locally. |

A legacy **Queue** or **Skip** decision can trigger an automatic review. The fictional demo requires a button press. A new team review can make up to six billable OpenAI requests. Separate bounded worker pools and caches limit repeated work. [`evaluate_reviews.py`](../evaluate_reviews.py) compares single-analyst and team reviews on [fictional cases](../review_cases.py).

### Langfuse traces

[`review_config.py`](../review_config.py) reads named review and tracing settings from the process environment or project `.env`. OpenAI uses `OPENAI_API_KEY` and optional `OPENAI_MODEL`. [OpenAI review tracing](../review_trace.py) records role timings, tool names and generic failures unless `OPENAI_AGENTS_DISABLE_TRACING` disables it.

[`langfuse_trace.py`](../langfuse_trace.py) exports workflow observations over HTTPS using `LANGFUSE_BASE_URL` or `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`. Set `LANGFUSE_TRACING_ENABLED=false` to disable this export. Selector observations use opaque plan references, timings, decisions and reasons. Model spans can include model names and token counts. Scan exports run in the background. The selector saves removals before optional trace delivery and can append the trace ID to its snapshot. A delivery failure does not retry the order.

## State and recovery

| Store and owner | Contents and restart behavior |
|---|---|
| Alpaca paper account | Authoritative orders, positions, fills and shared watchlist membership. Account readers use paired `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` environment variables or the ignored `alpaca.local.json`. The local JSON is plaintext. See [Alpaca setup](alpaca.md). |
| [Selector store](../selector_store.py) | `%LOCALAPPDATA%/dr1/<project-hash>/selector.json` or `~/.cache/dr1/<project-hash>/selector.json`. A temporary file replaces the prior snapshot. Plans, evidence, decisions, submitted sizing and 30 days of removals survive restart. Active plans restart deferred and need a fresh scan. The UI warns after 180 seconds without a snapshot update. |
| Local simulation | `market.sqlite3` stores `daily_candles` and `market_quotes`. The legacy scanner adds `daily_market_scan`, `worker_status` and `paper_account_bars`. The dashboard reads saved observations in a transaction and can reconstruct older schemas in memory. A custom collector `--db` does not redirect the dashboard's fixed database path. |
| Review caches | `dr1/review.sqlite3` under the local app-data or cache root deduplicates strategy reviews by evidence and configuration. The dashboard keeps selector summaries, review handles and display quotes in process memory. |
| [Experiment archive](../learning.py) | `.learning/experiments.sqlite3` stores `runs` (settings and checkpoints), `inputs` (manifest and compressed development/test sets) and `trials` (run and cycle metrics and models). Each completed cycle commits with the checkpoint. Separate price and signal caches speed up preparation. |

**Checkout scope matters.** The checkout path determines the selector directory. Switching from shadow to paper or changing credentials in the same checkout reuses the snapshot, recorded removals and watchlist publication setting. A removal observed in shadow mode can therefore affect a later paper pass. The broker client IDs include the account, and the executor clears its in-memory order records when the account changes.

### Training recovery and optional replication

A transaction in `.learning/worker.sqlite3` excludes a second trainer. A CLI worker runs in the foreground. Dashboard training runs on a daemon thread, so closing the browser is harmless but terminating the dashboard interrupts that worker. Pause and stop let a cycle finish. Resume starts from the last committed cycle. An incompatible implementation hash blocks resume.

[`learning_sync.py`](../learning_sync.py) optionally mirrors trials and verified checkpoints to Supabase over HTTPS. It checks for scores about every five seconds and checkpoints about every five minutes or when a leader, state or final result changes. `mirror-id.txt` identifies the archive. The [database migration](supabase.sql) derives reporting tables and views from `dr1_training`. The dashboard reads local `sync-status.json`. Temporary network failures can delay replication while local training continues.

Backups enabled by `--backup-inputs` or the configured Windows launcher include the symbol manifest and compressed replay inputs, including reserved test data, with checksums. [`learning_restore.py`](../learning_restore.py) verifies inputs and trial history before applying a newer checkpoint. Conflicts halt recovery. [`learning_audit.py`](../learning_audit.py) compares local trial and validation window scores with the Supabase reporting tables without modifying either database.

The optional [Windows sign-in launcher](../learning_startup.py) uses a per-user DPAPI profile and a separate sync lock. It reconciles the archive, resumes only a compatible previously running, untested experiment below its limit, launches the dashboard and runs sync. It never starts the trading monitor. Use one machine per training archive. See [Windows recovery](learning.md#windows-sign-in-and-recovery).

### Diagnosing missing or stale results

| Observation | First checks |
|---|---|
| A shared ticker has no chart or decision | Check the local snapshot time, checkout path and analyst scan. Another monitor can publish membership before this machine obtains evidence. |
| A plan is visible but no buy appears | Check mode, initial scan progress, quote age, session date, rank, risk reason and reserved slots. A deferred plan is eligible for a later check. Verify actual orders at `/orders`. |
| The account shows a pending cancellation | Check the broker's current parent status and filled quantity. The slot can stay reserved while the request is unresolved. |
| A high validation score did not change Backtesting | Check whether the final test ran, the promotion reason, and the code version. Validation alone cannot change the default. |
| A broker outage leaves the journal unavailable | The local simulation has a separate history. Check the broker connection and pagination before interpreting a missing trade. |

## Delivery and verification

The [GitHub Actions workflow](../.github/workflows/test.yml) builds a ZIP from tracked application files on pushes and pull requests. It checks Python 3.12 and JavaScript syntax and runs `python -m unittest -v` inside the extracted archive. It then builds a [dashboard image](../.github/simulation/Dockerfile), loads it into a temporary [kind cluster](../.github/simulation/dashboard.yml) and checks `/review-demo` before and after pod replacement. This tests the fictional dashboard and its recovery. It does not deploy a persistent service or start a paper worker.

A passing push to `main` publishes the tested ZIP and its SHA-256 digest in a versioned GitHub Release. Workflow files and the Supabase SQL migration are available in the repository separately from that ZIP. See the [delivery design](pipeline.md), [risk register](security.md) and [responsible AI notes](responsible-ai.md).

| Architectural behavior | Representative regression tests |
|---|---|
| Closed sessions, independent timeframes and evidence | [DR1](../tests/test_dr1.py), [weekly](../tests/test_weekly.py), [market scan](../tests/test_market_scan.py) |
| Recovery, watchlist synchronization and selection | [Snapshot](../tests/test_selector_store.py), [monitor](../tests/test_watchlist_monitor.py), [watchlist writes](../tests/test_alpaca_watchlist.py) |
| Capacity, duplicate orders and retirement | [Risk Agent](../tests/test_risk_agent.py), [paper executor](../tests/test_watchlist_execution.py), [bracket validation](../tests/test_execution.py) |
| Account separation and fill reconstruction | [Broker routes](../tests/test_broker_account_routes.py), [journal](../tests/test_trade_journal.py), [IBKR](../tests/test_ibkr.py) |
| Historical fills, policies and promotion | [Backtesting](../tests/test_backtest.py), [learning replay](../tests/test_learning_replay.py), [final evaluation](../tests/test_learning.py), [daily policy](../tests/test_signal_selection.py) |
| Recovery and cloud consistency | [Synchronization](../tests/test_learning_sync.py), [restore](../tests/test_learning_restore.py), [audit](../tests/test_learning_audit.py) |
| Limited model access and telemetry | [Summaries](../tests/test_selector_summary.py), [reviews](../tests/test_openai_review.py), [tracing](../tests/test_langfuse_workflow.py) |
