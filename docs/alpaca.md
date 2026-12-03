# Alpaca paper connection

Market signals and all account pages read directly from Alpaca paper trading over HTTPS. Alpaca stores the **DR1** watchlist, orders, positions and executions; the default monitor and dashboard require no local database. TWS and an open Alpaca browser tab are not required. Starting `monitor.py` creates DR1 if needed, refreshes the market screen, scans eligible stocks and enables automatic DR1 paper brackets. Use `monitor.py --no-submit-paper` for shortlisting and monitoring without automatic order submission.

| Page | Alpaca data |
|---|---|
| `/` | DR1 watchlist membership and latest DR1 buy status per symbol, with Yahoo charts and prices |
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

## DR1 watchlist and orders

The monitor reads DR1 from Alpaca and creates it if needed. The worker adds confirmed setups to the watchlist even while other trades occupy the account's five slots. Discovery-only mode (`--no-submit-paper`) saves confirmed setups directly. Existing members stay on the watchlist through quiet weeks. The monitor checks membership every minute, prioritizes saved members for scans every 15 minutes and retries failed additions.

Market signals shows the latest DR1 buy status per ticker, including filled buys. It displays a missing order when the broker history contains no DR1 buy for the symbol, and shows an unavailable status if the history request fails. Charts reconstruct strategy signals from price history. Use the Orders page for actual quantities, entry prices, exit legs and fills.

## Automatic paper execution

The default worker scans in DR1 rules mode. A qualifying setup comes from the final exchange session of the latest completed trading week. It requires fresh fundamentals, a tradable US equity, 20 completed sessions averaging at least $10 million of dollar volume, and room for the planned 2R target. The worker checks the calendar for holiday weeks and ranks eligible entries for the available slots. It can submit outside regular trading hours using the latest regular-session price.

The worker sends a whole-share GTC buy bracket to the fixed paper endpoint. Pullbacks use a limit at the planned entry. Breakouts request a stop-limit with both trigger and maximum purchase price set to the planned entry. Each request includes the original protective stop and take-profit price. Alpaca handles the entry across sessions and activates the exits after the entry fills completely. A partial fill can temporarily lack active exits. A gap through a protective stop can increase the loss.

The account has five trade slots. A symbol with a held position or outstanding buy occupies one slot, including buys just acknowledged by Alpaca. A partially filled entry and its position share the same slot. With one held symbol and no other outstanding buys, up to four slots are available.

The worker ranks eligible symbols by absolute percentage distance from the planned entry, calculated as `100 × abs(entry - latest regular-session price) / latest regular-session price`. It tries the closest first and breaks ties alphabetically by ticker. Other confirmed setups remain candidates for later scans while they qualify. Each buy uses whole shares and limits planned risk to 1% of equity, purchase value to 10% of equity, and spending to available cash and buying power after outstanding buys.

Each setup has a stable client order ID derived from the account, symbol and confirmation session. The worker checks that ID before submission and recovers existing orders, including fills, on restart. An ambiguous submission pauses additional entries until broker lookup resolves it. The worker reports rejections and other decisions by symbol. The dashboard reads order statuses from Alpaca.

`python monitor.py --once --watchlist-only` runs one pass over the saved DR1 symbols and submits the closest eligible paper brackets that fit the available slots. Run it with the continuous worker stopped. `python monitor.py` also discovers new symbols. A failed screen or watchlist refresh pauses new entries. Accepted orders remain with Alpaca while the worker is stopped.

A loopback socket on port 8766 permits one watchlist monitor on this computer and is released on process exit. Run only one execution worker per Alpaca account. This lock does not coordinate workers on other computers or the legacy SQLite executor. Starting a second local watchlist monitor fails explicitly instead of allowing competing sizing.

Run `python -m unittest -v` for mocked execution tests. Tests never place broker orders. Actual submission occurs only for a qualifying setup while the enabled worker is running.

References: [Authentication](https://docs.alpaca.markets/us/docs/authentication), [Account](https://docs.alpaca.markets/us/reference/getaccount-1), [Orders](https://docs.alpaca.markets/us/reference/getallorders-1), [Trade activities](https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1), [Watchlists](https://docs.alpaca.markets/docs/working-with-watchlists).

Execution references: [Bracket behavior](https://docs.alpaca.markets/us/docs/orders-at-alpaca), [Create an order](https://docs.alpaca.markets/us/reference/postorder), [Trading calendar](https://docs.alpaca.markets/us/reference/legacycalendar).
