# Alpaca paper connection

All account pages read directly from Alpaca paper trading over HTTPS. TWS and an open Alpaca browser tab are not required. Keep the project running with an internet connection to refresh the dashboard. Automatic strategy order submission is not enabled.

| Page | Alpaca data |
|---|---|
| `/alpaca` | Account overview, balances, positions and open orders |
| `/trades` | Equity, cash, buying power and current positions |
| `/orders` | Current orders, including partially filled orders and individual bracket legs |
| `/history` | Executions from `FILL` account activities, plus closed orders with their broker status |

The legacy account link `/?source=live` without a symbol also retrieves Alpaca data. Execution history retains individual fills; a partial fill is not counted as a completed round-trip trade. Closed orders include filled, cancelled and other terminal statuses. These views do not invent realised P&L, win rates or stop/target reasons from the local simulator.

Sign in to [Alpaca](https://app.alpaca.markets/account/login), select **Paper Trading**, and generate keys in the **API Keys** panel. Copy the secret when displayed. See [Alpaca's guide](https://alpaca.markets/learn/start-paper-trading).

Copy `alpaca.example.json` to `alpaca.local.json` and fill in `key_id` and `secret_key`. The local file is ignored by Git, but it is plaintext and may be synced or backed up with the project folder. Alternatively, set both `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` in the dashboard process environment. Environment credentials take precedence as a pair.

The destination is fixed to `https://paper-api.alpaca.markets`. Live endpoints cannot be selected. Authentication uses HTTPS headers and redirects are rejected. No additional Python packages are needed.

```powershell
.\.venv\Scripts\python.exe alpaca.py
.\.venv\Scripts\python.exe dashboard.py
```

The first command prints a broker snapshot or a connection error. Open [Alpaca paper](http://127.0.0.1:8765/alpaca) after starting the dashboard. Account pages refresh every minute. Successful snapshots are cached for up to 30 seconds; authentication or network failures show an unavailable state and never substitute local simulator balances.

Open orders are retrieved in batches of up to 500 until complete. A safety limit of 20 batches produces an explicit error if more records remain instead of silently truncating the list. History pages retrieve up to 100 executions and 100 closed orders at a time. The independent **Older** links follow Alpaca's activity IDs and order IDs, so older records remain accessible without loading the entire account history on every refresh.

The scanner continues to use its existing Yahoo/Nasdaq feeds. Its signals and chart markers describe strategy replay, not executions in Alpaca. Local account replay is available only on the explicitly labelled `/simulation/orders`, `/simulation/trades` and `/simulation/history` pages; `/?source=demo` remains the synthetic walkthrough. The previous IBKR adapter remains accessible at `/ibkr`; ordinary account pages do not contact it. Connection setup sends no test order.

References: [Authentication](https://docs.alpaca.markets/us/docs/authentication), [Account](https://docs.alpaca.markets/us/reference/getaccount-1), [Orders](https://docs.alpaca.markets/us/reference/getallorders-1), [Trade activities](https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1).
