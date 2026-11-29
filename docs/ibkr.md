# IBKR paper account connection

The optional **IBKR paper** page at `/ibkr` reads balances, positions and open orders from Trader Workstation (TWS) on this PC. It displays a timestamped broker snapshot and refreshes every minute. The main `/orders`, `/trades` and `/history` pages use [Alpaca paper data](alpaca.md). Local DR1 account replay is explicitly separated under `/simulation/`. This IBKR integration does not submit, modify or cancel orders, or replace the scanner's market data feed.

## Set up TWS

1. Open TWS and sign in using **Paper Trading**. Keep TWS running while using the connection.
2. Open **Global Configuration → API → Settings** and enable **Enable ActiveX and Socket Clients**.
3. Keep **Read-Only API** selected. Set **Socket port** to `7497` and restrict API connections to localhost. Accept the local API connection prompt if TWS displays one.

TWS normally uses `7497` for paper sessions; IB Gateway normally uses `4002`. These are configurable defaults, so the application and TWS must agree. See [IBKR's TWS configuration guide](https://www.interactivebrokers.com/campus/trading-lessons/installing-configuring-tws-for-the-api/).

## Install the optional Python API

Use Python 3.11 or newer. Download and install the official TWS API from the [IBKR API download page](https://interactivebrokers.github.io/). Install its Python client into a project virtual environment; adjust the source path if the API installer uses a different location:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install 'C:\TWS API\source\pythonclient'
```

Use the official download rather than the older `ibapi` package on PyPI. The simulator and its tests do not require the API package.

## Configure and check the connection

Defaults are `127.0.0.1:7497`, client ID `71` and a 10-second timeout. For overrides, copy `ibkr.example.json` to `ibkr.local.json` in the repository root:

```powershell
Copy-Item ibkr.example.json ibkr.local.json
```

The optional JSON settings are:

```json
{
  "host": "127.0.0.1",
  "port": 7497,
  "client_id": 71,
  "account": "",
  "timeout": 10
}
```

Leave `account` empty to select the single available paper account, or enter its exact `DU`-prefixed account number. The adapter accepts `DU` followed by optional uppercase letters and digits, including `DUR` accounts, and rejects missing or ambiguous selections. [IBKR identifies paper accounts by their `DU` prefix](https://www.interactivebrokers.co.jp/en/support/customer-service.php?=&p=email). A paper port alone does not establish the account type. Other account prefixes are not supported.

The local configuration is ignored by Git. Authenticate in TWS; do not put a username or password in the project.

```powershell
.\.venv\Scripts\python ibkr.py
.\.venv\Scripts\python dashboard.py
```

The first command attempts a connection and prints a JSON snapshot on success. The second starts the dashboard; open [IBKR paper](http://127.0.0.1:8765/ibkr). A successful snapshot verifies access at its displayed timestamp. An error means the account connection has not been verified.

## Reading the snapshot

Amounts retain the currencies supplied by IBKR; the dashboard does not add unlike currencies together. Broker account values can update less frequently than the page refresh. In particular, TWS account updates normally arrive after position changes or at roughly three-minute intervals, and account-window realised P&L resets daily. See [IBKR's account update reference](https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates). Open orders are broker-reported orders, not the scanner's proposed buys or a complete trade history.

If the connection fails, check that TWS is fully signed into Paper Trading, socket access is enabled, and the ports match. Close another project process using client ID `71`, or choose a different positive `client_id`. An unavailable SDK requires installing the official Python client into the same environment used to launch the dashboard. Keep **Read-Only API** enabled throughout these checks.
