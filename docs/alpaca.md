# Alpaca paper connection

**`python monitor.py` starts the trade selector in paper mode. It can submit orders and cancel unfilled DR1 buys for retired setups.** Only the selector has order-submission authority. Use `python monitor.py --selector shadow` or `python monitor.py --no-submit-paper` to preview decisions without submitting or canceling orders. Either mode reads Alpaca paper data over HTTPS. The monitor saves full plans locally and syncs ticker membership to the paper account. Alpaca retains orders, positions and executions. Neither TWS nor an open Alpaca browser tab is required.

| Page | Data shown |
|---|---|
| `/` | Shared Alpaca tickers under All, Daily and Weekly, with charts and decisions for plans scanned on this computer |
| `/?frame=cloud` | Shared DR1 Daily and DR1 Weekly ticker membership from the paper account |
| `/?frame=legacy` | Read-only Alpaca DR1 membership and latest DR1 buy status per ticker |
| `/trades` | Alias for the combined Orders & trades page |
| `/orders` | Account balances, current positions and all broker orders, including pending buys, partial or complete fills and held bracket legs, with links to older pages |
| `/history` | Expandable journal of completed stock trades, monthly summary, statistics and P&L charts |

The former `/alpaca` overview URL redirects to `/trades`. The legacy account link `/?source=live` without a symbol also retrieves Alpaca data.

The **Trade journal** opens expanded. Its heading shows the number of closed trades on the page and the account currency. Select the heading to collapse or expand the table. The journal groups executions into completed stock trades. Partial entries and exits contribute their filled quantity and price. A trade appears once the entire position has closed and the page includes its entry and exit. The monthly summary uses the UTC exit month. Cumulative P&L adds each included trade’s result in exit order. These estimates use execution prices and exclude fees and corporate actions. A dash marks unavailable data.

**Open risk** uses the distance from average entry to the protective stop, multiplied by the covered quantity, as a percentage of current account equity. A flat account shows zero. If any open position lacks a verifiable stop covering its quantity, the estimate is unavailable. Historical stop, target, commission and R fields also show a dash when executions do not identify those values. The local simulation journal can use the original replay plan to show its initial risk and realised R.

Sign in to [Alpaca](https://app.alpaca.markets/account/login), select **Paper Trading**, and generate keys in the **API Keys** panel. Copy the secret when displayed. See [Alpaca's guide](https://alpaca.markets/learn/start-paper-trading).

Copy `alpaca.example.json` to `alpaca.local.json` and fill in `key_id` and `secret_key`. The local file is ignored by Git, but it is plaintext and may be synced or backed up with the project folder. Alternatively, set both `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` in both the monitor and dashboard process environments. Environment credentials take precedence as a pair.

The destination is fixed to `https://paper-api.alpaca.markets`. Live endpoints cannot be selected. Authentication uses HTTPS headers and redirects are rejected. No additional Python packages are needed.

```powershell
.\.venv\Scripts\python.exe alpaca.py
.\.venv\Scripts\python.exe dashboard.py
```

The first command prints a broker snapshot or a connection error. Open [Orders & trades](http://127.0.0.1:8765/orders) after starting the dashboard. Account pages refresh every minute. Successful snapshots are cached for up to 30 seconds; authentication or network failures show an unavailable state and never substitute local simulator balances.

The Orders page reads Alpaca's `/v2/orders` with `status=all` and displays up to 100 orders per page, newest first. The page has no status filters. Individual statuses, prices and quantities come directly from Alpaca; technical order identifiers and notional are omitted from the table. Older-page links use `before_order_id`, preserving orders that share a timestamp. This is the same paper account used in the [Alpaca Orders dashboard](https://app.alpaca.markets/account/orders); select Paper Trading there when comparing records.

Execution snapshots retrieve open orders in batches of up to 500 until complete. A safety limit of 20 batches produces an explicit error if more records remain instead of silently truncating the list. Each journal page uses up to 100 Alpaca executions. Links inside the journal move to an older page or back to the newest one. The newest page uses current positions to reconcile quantities. The oldest page starts at zero holdings. On intermediate pages, the journal displays an empty state because holdings at either boundary are unknown.

The analysts use Yahoo price history and a Nasdaq fundamentals screen, with a Yahoo fallback. Account pages describe Alpaca orders. The legacy weekly charts and `/simulation/orders`, `/simulation/trades` and `/simulation/history` describe replay. `monitor.py --symbol AAPL --db market.sqlite3` collects a legacy replay and `--screen-db` lets the offline evaluator read an existing database. `/?source=demo` remains the synthetic walkthrough. The optional IBKR adapter at `/ibkr` is read-only. Connection setup sends no test order.

## DR1 watchlist and orders

The market-wide scanner checks **DR1 Daily** and **DR1 Weekly** in Alpaca Paper Trading before screening the full market. It checks each existing membership against the latest completed session for that timeframe, using the broker calendar. If the setup no longer qualifies, it removes the ticker from that list. A daily removal leaves an active weekly setup intact. Missing, incomplete or outdated prices and calendar failures defer the affected check. The scanner leaves that membership untouched until it can verify the result.

Market signals shows a ticker only with a recently verified local confirmation and its chart. **All** combines active daily and weekly setups. The dashboard allows three minutes beyond the 15-minute scan interval for the next check. The cloud view identifies any shared names still awaiting verification. A confirmed setup labelled **Awaiting screening** can be inspected while fundamentals load. This check cannot submit or cancel an order. A deferred order can still have an active setup. With an OpenAI key configured, the dashboard requests a concise summary of the saved facts and reuses it for matching setups.

The monitor saves plan evidence, decisions and 30 days of removals in `selector.json` under `%LOCALAPPDATA%/dr1/<project-id>/` or `~/.cache/dr1/<project-id>/`. The dashboard uses that file for local chart and decision details. On a broker read error it identifies local fallback data or shows the connection error. Removed confirmations stay off the lists even if the quote retreats or the monitor restarts. Each computer updates individual memberships for the symbols and timeframes it verified. The original Alpaca **DR1** list remains a separate read-only input.

If Windows briefly locks `selector.json`, the monitor retries the file replacement. If the decision still cannot be saved, `selector_save_failed` means the continuous monitor has paused scanning and order changes. Close any program holding the file open and leave the monitor running. It retries the pending save on its next check and reports `selector_save_recovered` on success. Existing orders remain at Alpaca. A single `--once` run exits with a failure if the save stays blocked. A separate `selector_trace_save_failed` warning affects only optional trace details.

Open [Market signals](http://127.0.0.1:8765/) on either computer. The [Cloud watchlists view](http://127.0.0.1:8765/?frame=cloud) also lists each Alpaca watchlist by name. Run `python monitor.py --selector shadow` for scanning and watchlist publishing without order submission. Clears, selector removals and failed publishes are reconciled at the next selector check (normally once a minute). A one-pass run flushes the final batch. The monitor logs `watchlists_synced` after a successful publish. To pause or resume publishing for one checkout, run `python -m selector_monitor sync-off` or `python -m selector_monitor sync-on`.

Selection uses DR1 rules without paid model calls. Langfuse records the analyst scans, selector checks, Risk Agent sizing and paper broker calls that actually run in each traced pass. Match a decision to its watchlist card using the opaque plan reference. Tickers, quote values and broker account data stay out of these traces. The optional OpenAI review describes a separate local simulation. [Langfuse setup](architecture.md#langfuse-traces)

## Automatic paper execution

A qualifying plan must come from the latest eligible exchange session on its timeframe. Daily bars become available on the next UTC day and weekly bars on Saturday UTC. The broker calendar handles holiday weeks. The selector requires DR1 rules mode, fresh fundamentals, a tradable US equity, 20 sessions averaging at least $10 million of daily dollar volume and room for the planned 2R target.

The selector checks regular-session USD quotes between candle closes. During a session, a quote must be within 120 seconds of the broker clock. Outside market hours, it must be within 120 seconds of the latest session close. A valid closing quote can support an order outside market hours. Missing or stale quotes defer decisions.

A fresh price **more than 2% above entry** removes that timeframe’s plan, even with a full account. For a $100 entry, $102.00 stays and $102.01 removes it. A lower price never triggers this cutoff. A newer completed candle, a setup that no longer qualifies or a failed eligibility threshold can retire a plan separately.

The worker sends a whole-share GTC buy bracket to the fixed paper endpoint. Pullbacks use a limit at the planned entry. Breakouts request a stop-limit with both trigger and maximum purchase price set to the planned entry. Each request includes the original protective stop and take-profit price. Alpaca handles the entry across sessions and activates the exits after the entry fills completely. A partial fill can temporarily lack active exits. A gap through a protective stop can increase the loss.

The selector targets five distinct stocks. **Held** counts nonzero positions. **Reserved** lists other tickers with working orders or acknowledged buys awaiting reconciliation. A partial fill and its remaining order share one slot. With four stocks held and a buy waiting for a fifth ticker, the watchlist shows **4 held · 1 reserved · 0 free**. A sixth buy could put the account over the limit.

The paper selector rechecks positions and orders about once a minute after screening, including when there are no eligible setups. It reranks deferred plans and submits the next qualifying buy when a slot opens. A confirmed rejection, cancellation or expiry with zero fills releases the reservation. A pending cancellation or uncertain fill keeps it reserved. Prices, funding, screening and any one-pass order limit still apply. Submission does not guarantee a fill.

The paper worker automatically checks recorded removals, including those saved before restart. It cancels a fully unfilled DR1 buy only when the account, ticker, timeframe and confirmation match the retired setup’s order ID. The worker rechecks the buy with Alpaca before requesting cancellation and waits for confirmation before reusing the slot. It skips held tickers, partial fills, manual orders and protective exits. With `--watchlist-only`, cancellation is limited to current members. Shadow mode cannot cancel orders.

Market Signals and the backtester share a fixed **$1,000 risk budget** (1% of $100,000 starting capital). The Risk Agent divides the budget by the planned entry price minus the stop. Current equity must be positive, but wins and losses leave the budget unchanged. The target is exactly twice the stop distance above the planned entry.

Alpaca [requires whole shares for GTC orders](https://docs.alpaca.markets/us/docs/orders-at-alpaca). Both shadow and paper mode round the model quantity down. A $103.33 entry with a $100 stop gives 300.3003 model shares. An order for 300 shares costs $30,999, risks $999 at the stop and targets $1,998 at $109.99. The selector defers the entry if cash or buying power after reservations cannot cover the whole order. It skips a setup when one share exceeds the risk budget.

The Risk Agent panel displays the model size and any proposed or submitted paper order separately. The monitor retains the submitted assessment across restarts. The account capacity link on the watchlist opens the trade history page, which calculates free portfolio slots from broker positions and the complete open-order list.

The selector ranks eligible plans by `100 × abs(price − entry) / entry` in ascending order. An exact tie favors the earlier confirmation availability time, then ticker and timeframe. It picks at most one complete plan per ticker. A pullback below the entry range or a breakout already at or above its trigger is deferred. The worker rechecks the quote, cutoff and account before submission. Price changes can require a new ranking.

Client order IDs distinguish the account, ticker, confirmation date and timeframe. Weekly IDs remain compatible with previous submissions. The worker checks Alpaca before submission to recover existing orders, including fills. An ambiguous submission pauses further entries pending broker reconciliation.

`python monitor.py --once --watchlist-only` limits discovery and order eligibility to the existing Alpaca DR1 symbols for one pass. It can place paper orders. Add `--max-new-orders 4` to cap that paper pass at four or use `--selector shadow` without an order cap to preview it. A failed screen or unavailable required membership pauses new entries. Alpaca can still fill existing orders after the worker stops or switches to shadow mode.

Both modes share a loopback lock on port 8766. Stop the local worker before starting another pass or switching modes. Both computers can publish watchlists. Run at most one paper-order worker per account and use `--selector shadow` on other scanning computers.

Run `python -m unittest -v` for mocked execution tests. Tests never place broker orders. Actual submission occurs only for a qualifying setup while the enabled worker is running.

Alpaca documents [authentication](https://docs.alpaca.markets/us/docs/authentication), [accounts](https://docs.alpaca.markets/us/reference/getaccount-1), [orders](https://docs.alpaca.markets/us/reference/getallorders-1), [trade activities](https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1) and [watchlists](https://docs.alpaca.markets/docs/working-with-watchlists).

For execution details, see [bracket behavior](https://docs.alpaca.markets/us/docs/orders-at-alpaca), [order creation](https://docs.alpaca.markets/us/reference/postorder) and the [trading calendar](https://docs.alpaca.markets/us/reference/legacycalendar).
