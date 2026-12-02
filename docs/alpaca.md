# Alpaca paper connection

All account pages read directly from Alpaca paper trading over HTTPS. TWS and an open Alpaca browser tab are not required. Keep the project running with an internet connection to refresh the dashboard. Starting `monitor.py` refreshes the entire market screen, rescans every eligible stock and enables automatic DR1 paper brackets. Use `monitor.py --no-submit-paper` for scanning and simulation only.

| Page | Alpaca data |
|---|---|
| `/trades` | Equity, cash, buying power and current positions |
| `/orders` | One list of all broker orders, including pending buys, partially filled and filled orders, and held bracket legs; older-page navigation |
| `/history` | Expandable journal of completed stock trades, monthly summary, statistics and P&L charts |

The former `/alpaca` overview URL redirects to `/trades`. The legacy account link `/?source=live` without a symbol also retrieves Alpaca data.

The **Trade journal** opens expanded. Its heading shows the number of closed trades on the page and the account currency. Select the heading to collapse or expand the table. The journal groups executions into completed stock trades. Partial entries and exits contribute their filled quantity and price. A trade appears once the entire position has closed and the page includes its entry and exit. The monthly summary uses the UTC exit month. Cumulative P&L adds each included trade’s result in exit order. These estimates use execution prices and exclude fees and corporate actions. A dash marks unavailable data.

**Open risk** uses the distance from average entry to the protective stop, multiplied by the covered quantity, as a percentage of current account equity. A flat account shows zero. If any open position lacks a verifiable stop covering its quantity, the estimate is unavailable. Historical stop, target, commission and R fields also show a dash when executions do not identify those values. The local simulation journal can use the original replay plan to show its initial risk and realised R.

Sign in to [Alpaca](https://app.alpaca.markets/account/login), select **Paper Trading**, and generate keys in the **API Keys** panel. Copy the secret when displayed. See [Alpaca's guide](https://alpaca.markets/learn/start-paper-trading).

Copy `alpaca.example.json` to `alpaca.local.json` and fill in `key_id` and `secret_key`. The local file is ignored by Git, but it is plaintext and may be synced or backed up with the project folder. Alternatively, set both `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` in the dashboard process environment. Environment credentials take precedence as a pair.

The destination is fixed to `https://paper-api.alpaca.markets`. Live endpoints cannot be selected. Authentication uses HTTPS headers and redirects are rejected. No additional Python packages are needed.

```powershell
.\.venv\Scripts\python.exe alpaca.py
.\.venv\Scripts\python.exe dashboard.py
```

The first command prints a broker snapshot or a connection error. Open [Existing trades](http://127.0.0.1:8765/trades) after starting the dashboard. Account pages refresh every minute. Successful snapshots are cached for up to 30 seconds; authentication or network failures show an unavailable state and never substitute local simulator balances.

The Orders page reads Alpaca's `/v2/orders` with `status=all` and displays up to 100 orders per page, newest first. The page has no status filters. Individual statuses, prices and quantities come directly from Alpaca; technical order identifiers and notional are omitted from the table. Older-page links use `before_order_id`, preserving orders that share a timestamp. This is the same paper account used in the [Alpaca Orders dashboard](https://app.alpaca.markets/account/orders); select Paper Trading there when comparing records.

Execution snapshots retrieve open orders in batches of up to 500 until complete. A safety limit of 20 batches produces an explicit error if more records remain instead of silently truncating the list. Each journal page uses up to 100 Alpaca executions. Links inside the journal move to an older page or back to the newest one. The newest page uses current positions to reconcile quantities. The oldest page starts at zero holdings. On intermediate pages, the journal displays an empty state because holdings at either boundary are unknown.

The scanner uses Yahoo/Nasdaq feeds. When Nasdaq fundamentals fail, it requests Yahoo quotes for every supported exchange listing in batches of 200, preserving full-market screening. Its chart markers describe strategy replay; the execution panel and account pages describe Alpaca orders. Local account replay is available only on the explicitly labelled `/simulation/orders`, `/simulation/trades` and `/simulation/history` pages; `/?source=demo` remains the synthetic walkthrough. The previous IBKR adapter remains accessible at `/ibkr`; ordinary account pages do not contact it. Connection setup sends no test order.

## Automatic paper execution

The worker defaults to DR1 rules and requires that mode for submission. New entries require an active USD paper account, complete fresh fundamentals, a setup from the preceding exchange session, 20-session average dollar volume of at least $10m, and a Yahoo regular-session observation no more than two minutes old. The broker clock and holiday calendar determine the execution session, including early closes. No new entries are submitted within the final minute or outside regular hours.

Every startup refreshes listings and fundamentals and queues all eligible stocks for a new price scan. Saved results are ineligible for submission until rechecked. A failed fundamentals/listing refresh pauses new submissions while existing broker orders continue to reconcile. Fresh setups are evaluated immediately after each batch; `--once` also performs a final execution check after the full pass. Ordinary runs continue checking approximately every 30 seconds between requests.

The planned entry must be within **1% of the current price**: `abs(entry - current_price) / current_price * 100 <= 1`. Equality passes. A greater distance records the setup as `invalidated` and prevents later retries for that same setup, even after price recovers. Only fresh regular-session data can invalidate an entry; unavailable/stale observations continue to wait. The optional `DR1_MAX_ENTRY_GAP_PCT` environment setting changes the percentage (default `1`).

Within that distance, a valid pullback setup submits a buy limit at the planned entry immediately, even if the current price is still higher. The pending order rests at Alpaca and can fill at the limit or better when price pulls back; submission does not guarantee a fill. Old local pullback-wait decisions are marked for revalidation, not shown as submitted broker orders. Breakouts wait for today's high to reach the trigger and for the current price to be at or below the maximum entry. Opening gaps above a breakout entry, any pre-entry stop or target touch, and pullbacks that traded below their entry floor are skipped. Sampling can miss brief opportunities.

Each entry is a whole-share buy limit bracket with a GTC protective stop and target. Planned risk is at most 1% of equity; notional is at most 10% of equity and available cash after reserving outstanding buys. No more than five symbols may be held or ordered, including manual positions and orders. An existing position or order in the same symbol blocks an additional entry. Broker rejection is displayed rather than increasing risk or weakening the rules.

The target stays at the planned price. An improved entry fill can therefore yield more than 2R, unlike the local simulator which resets its target to exactly 2R at the fill. Limits cap the purchase price but cannot enforce a minimum fill price. Quotes may change between the check and the broker fill. Stops do not guarantee the planned maximum loss through a gap.

Alpaca activates bracket exits after the entry completely fills. A partial entry can temporarily lack active exit legs. The worker never cancels a partially filled entry or filled bracket's protection automatically. Entirely unfilled parents are canceled when the session ends, the setup touches stop/target, the entry moves beyond the maximum price gap, or monitoring data becomes unavailable. Keep the worker running: GTC parents remain at the broker during a worker outage until reconciled or manually canceled. GTC exits persist across sessions.

The `alpaca_signal_orders` SQLite journal saves decisions and deterministic account/symbol/session client IDs. A committed submission claim precedes every POST. Retries, restarts and strategy-version changes cannot create a second order for the same setup. A database lease serializes sizing across workers using that database. Use one database per account. A timeout or ambiguous acknowledgment pauses new entries until lookup by client ID resolves the outcome; the worker never blindly repeats POST. A journal row that remains `unknown` requires broker inspection, not deletion and resubmission.

Run `python -m unittest -v` for mocked execution tests. Tests never place broker orders. Actual submission occurs only for a qualifying setup while the enabled worker is running.

References: [Authentication](https://docs.alpaca.markets/us/docs/authentication), [Account](https://docs.alpaca.markets/us/reference/getaccount-1), [Orders](https://docs.alpaca.markets/us/reference/getallorders-1), [Trade activities](https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1).

Execution references: [Bracket behavior](https://docs.alpaca.markets/us/docs/orders-at-alpaca), [Create an order](https://docs.alpaca.markets/us/reference/postorder), [Trading calendar](https://docs.alpaca.markets/us/reference/legacycalendar).
