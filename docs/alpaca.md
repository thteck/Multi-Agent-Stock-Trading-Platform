# Alpaca paper connection

Market signals and all account pages read directly from Alpaca paper trading over HTTPS. Alpaca stores the **DR1** watchlist, orders, positions and executions; the default monitor and dashboard require no local database. TWS and an open Alpaca browser tab are not required. Starting `monitor.py` creates DR1 if needed, refreshes the market screen, scans eligible stocks and enables automatic DR1 paper brackets. Use `monitor.py --no-submit-paper` for shortlisting and monitoring without automatic order submission.

| Page | Alpaca data |
|---|---|
| `/` | DR1 watchlist membership, with on-demand Yahoo charts and prices |
| `/trades` | Equity, cash, buying power and current positions |
| `/orders` | One list of all broker orders, including pending buys, partially filled and filled orders, and held bracket legs; older-page navigation |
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

The first command prints a broker snapshot or a connection error. Open [Existing trades](http://127.0.0.1:8765/trades) after starting the dashboard. Account pages refresh every minute. Successful snapshots are cached for up to 30 seconds; authentication or network failures show an unavailable state and never substitute local simulator balances.

The Orders page reads Alpaca's `/v2/orders` with `status=all` and displays up to 100 orders per page, newest first. The page has no status filters. Individual statuses, prices and quantities come directly from Alpaca; technical order identifiers and notional are omitted from the table. Older-page links use `before_order_id`, preserving orders that share a timestamp. This is the same paper account used in the [Alpaca Orders dashboard](https://app.alpaca.markets/account/orders); select Paper Trading there when comparing records.

Execution snapshots retrieve open orders in batches of up to 500 until complete. A safety limit of 20 batches produces an explicit error if more records remain instead of silently truncating the list. Each journal page uses up to 100 Alpaca executions. Links inside the journal move to an older page or back to the newest one. The newest page uses current positions to reconcile quantities. The oldest page starts at zero holdings. On intermediate pages, the journal displays an empty state because holdings at either boundary are unknown.

The scanner uses Yahoo/Nasdaq feeds. When Nasdaq fundamentals fail, it requests Yahoo quotes for every supported exchange listing in batches of 200, preserving full-market screening. Chart markers describe strategy replay; account pages describe Alpaca orders. Optional legacy SQLite replay remains available on `/simulation/orders`, `/simulation/trades` and `/simulation/history`; the default monitor does not update that local account. `monitor.py --symbol AAPL --db market.sqlite3` collects a legacy individual-stock replay, and the offline evaluator can read existing databases with `--screen-db`. `/?source=demo` remains the synthetic walkthrough. The previous IBKR adapter remains accessible at `/ibkr`; ordinary account pages do not contact it. Connection setup sends no test order.

## DR1 watchlist and monitoring

The monitor reads DR1 by name and creates it only when absent. Matching symbols are appended without replacing existing members or other watchlists. Repeated scans deduplicate membership. Creation or append timeouts are reconciled by rereading Alpaca; unsuccessful additions remain pending and are reported for retry. A ticker remains in DR1 through quiet weeks and after leaving the entry screen. Membership can also be managed directly in Alpaca.

The monitor refreshes membership approximately every 60 seconds and prioritizes saved members for a new stock-history check every 900 seconds. Listed stocks meeting the fundamentals screen are also scanned for new matches. Each restart rebuilds market data in memory. The Market signals page refreshes membership and the selected stock's timestamped price every minute; weekly chart results are cached in memory for 15 minutes. The latest setup is reconstructed from market history, so a saved member may show an older setup or a chart with no current confirmation. Membership is not evidence of a fresh trade signal.

Watchlist and feed failures are shown explicitly. Market signals does not substitute a SQLite shortlist when Alpaca is unavailable. `--once` completes one discovery/monitoring pass and returns nonzero when feed or watchlist sync failures remain. Keep the monitor running for continued scanning and execution checks.

## Automatic paper execution

The worker defaults to DR1 rules and requires that mode for submission. New entries require an active USD paper account, complete fresh fundamentals, a setup from the preceding exchange session, 20-session average dollar volume of at least $10m, and a Yahoo regular-session observation no more than two minutes old. The broker clock and holiday calendar determine the execution session, including early closes. No new entries are submitted within the final minute or outside regular hours.

Every startup refreshes listings and fundamentals and queues eligible stocks and saved watchlist members for new price scans. Submission requires a fresh eligible result and broker-confirmed DR1 membership. A failed fundamentals/listing or watchlist refresh pauses new submissions while existing broker orders continue to reconcile. Fresh setups are evaluated after each batch once membership is confirmed; `--once` also performs a final execution check after the full pass. Ordinary runs continue checking approximately every 30 seconds between requests.

The planned entry must be within **1% of the current price**: `abs(entry - current_price) / current_price * 100 <= 1`. Equality passes. The same check is applied to the current session's high and low. An earlier excessive gap therefore invalidates an unsent setup even after a restart or price recovery, without a saved local decision. This conservatively rejects a setup if either session extreme was too far from its entry. Unavailable/stale observations continue to wait. The optional `DR1_MAX_ENTRY_GAP_PCT` environment setting changes the percentage (default `1`).

Within that distance, a valid pullback setup submits a buy limit at the planned entry immediately, even if the current price is still higher. The pending order rests at Alpaca and can fill at the limit or better when price pulls back; submission does not guarantee a fill. Breakouts wait for today's high to reach the trigger and for the current price to be at or below the maximum entry. Opening gaps above a breakout entry, any pre-entry stop or target touch, and pullbacks that traded below their entry floor are skipped. Sampling can miss brief opportunities.

Each entry is a whole-share buy limit bracket with a GTC protective stop and target. Planned risk is at most 1% of equity; notional is at most 10% of equity and available cash after reserving outstanding buys. No more than five symbols may be held or ordered, including manual positions and orders. An existing position or order in the same symbol blocks an additional entry. Manual orders count toward sizing but are not managed by the executor. Broker rejections and local waiting/skipped decisions are reported in the monitor terminal; broker statuses appear at `/orders`.

The target stays at the planned price. An improved entry fill can therefore yield more than 2R, unlike the local simulator which resets its target to exactly 2R at the fill. Limits cap the purchase price but cannot enforce a minimum fill price. Quotes may change between the check and the broker fill. Stops do not guarantee the planned maximum loss through a gap.

Alpaca activates bracket exits after the entry completely fills. A partial entry can temporarily lack active exit legs. The worker never cancels a partially filled entry or filled bracket's protection automatically. Entirely unfilled parents are canceled when the session ends, the setup touches stop/target, the entry moves beyond the maximum price gap, or monitoring data becomes unavailable. Keep the worker running: GTC parents remain at the broker during a worker outage until reconciled or manually canceled. GTC exits persist across sessions.

Alpaca is the durable order store. The executor derives the same client order ID from account, symbol and confirmation session regardless of strategy-version changes. It looks up that ID before submission and suppresses a new POST when the order already exists. Open DR1 bracket parents are recovered from Alpaca after restart; their nested sell legs supply stop and target monitoring. There is no local submission journal or database lease. Unsent decisions and unresolved submission state are held in memory. During a running process, an ambiguous acknowledgment pauses entries until broker lookup resolves it; after restart, broker lookup and the same client ID still guard against accepting a duplicate setup.

A loopback socket on port 8766 permits one watchlist monitor on this computer and is released on process exit. Run only one execution worker per Alpaca account. This lock does not coordinate workers on other computers or the legacy SQLite executor. Starting a second local watchlist monitor fails explicitly instead of allowing competing sizing.

Run `python -m unittest -v` for mocked execution tests. Tests never place broker orders. Actual submission occurs only for a qualifying setup while the enabled worker is running.

References: [Authentication](https://docs.alpaca.markets/us/docs/authentication), [Account](https://docs.alpaca.markets/us/reference/getaccount-1), [Orders](https://docs.alpaca.markets/us/reference/getallorders-1), [Trade activities](https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1), [Watchlists](https://docs.alpaca.markets/docs/working-with-watchlists).

Execution references: [Bracket behavior](https://docs.alpaca.markets/us/docs/orders-at-alpaca), [Create an order](https://docs.alpaca.markets/us/reference/postorder), [Trading calendar](https://docs.alpaca.markets/us/reference/legacycalendar).
