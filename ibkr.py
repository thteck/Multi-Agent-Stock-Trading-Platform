"""Read-only snapshots from a local IBKR paper session in TWS or IB Gateway."""
import argparse
import copy
import json
import math
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


class IBKRError(RuntimeError):
    """A configuration, connection or broker snapshot failure."""


@dataclass(frozen=True)
class Config:
    host: str = "127.0.0.1"
    port: int = 7497
    client_id: int = 71
    account: str = ""
    timeout: float = 10

    def __post_init__(self):
        if self.host not in ("127.0.0.1", "localhost"):
            raise IBKRError("IBKR host must be local: 127.0.0.1 or localhost.")
        if type(self.port) is not int or not 1 <= self.port <= 65535 or self.port in (7496, 4001):
            raise IBKRError("Use the paper-session socket port (TWS 7497 or Gateway 4002); live default ports are blocked.")
        if type(self.client_id) is not int or not 1 <= self.client_id <= 2147483647:
            raise IBKRError("IBKR client_id must be a positive integer; client 0 is reserved.")
        if not isinstance(self.account, str) or (self.account and not re.fullmatch(r"DU[A-Z]*[0-9]+", self.account)):
            raise IBKRError("IBKR account must be a DU paper account ID, or empty for automatic selection.")
        if type(self.timeout) not in (int, float) or not math.isfinite(self.timeout) or not 1 <= self.timeout <= 60:
            raise IBKRError("IBKR timeout must be between 1 and 60 seconds.")


def load_config(path=None):
    path = Path(path) if path is not None else Path(__file__).with_name("ibkr.local.json")
    if not path.exists():
        return Config()
    try:
        return Config(**json.loads(path.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError, TypeError) as exc:
        raise IBKRError("Invalid ibkr.local.json. Use the fields and types in ibkr.example.json.") from exc


def select_account(accounts, configured=""):
    accounts = sorted(set(accounts))
    if configured:
        if not re.fullmatch(r"DU[A-Z]*[0-9]+", configured) or configured not in accounts:
            raise IBKRError("Configured paper account is not available in this TWS session.")
        return configured
    # Never silently choose a live account or guess among multiple paper accounts.
    if len(accounts) != 1 or not re.fullmatch(r"DU[A-Z]*[0-9]+", accounts[0]):
        raise IBKRError("Log in to TWS Paper Trading. For multiple accounts, set the exact DU account in ibkr.local.json.")
    return accounts[0]


def number(value):
    """Preserve decimal values; IB's unset-double sentinel is not a price."""
    try:
        numeric = float(value)
        return str(value) if math.isfinite(numeric) and abs(numeric) < 1e100 else None
    except (TypeError, ValueError):
        return None


class SnapshotCallbacks:
    """IB callbacks kept independent of the optional SDK for offline tests."""
    def __init__(self):
        self.lock = threading.RLock()
        self.ready = threading.Event()
        self.accounts_ready = threading.Event()
        self.account_done = threading.Event()
        self.orders_done = threading.Event()
        self.accounts = []
        self.account = ""
        self.values = {}
        self.positions = {}
        self.orders = {}
        self.account_time = ""
        self.failure = None
        self.warnings = []
        self.account_ready = True
        self.closing = False

    def nextValidId(self, orderId):
        self.ready.set()

    def managedAccounts(self, accountsList):
        self.accounts = [a.strip() for a in accountsList.split(",") if a.strip()]
        self.accounts_ready.set()

    def error(self, reqId, *args):
        # SDK 10.33+ adds errorTime before errorCode. Older SDKs omit it.
        if len(args) >= 3 and isinstance(args[1], int):
            code, message = args[1:3]
        else:
            code, message = args[:2]
        if code in (2104, 2106, 2107, 2108, 2158):
            return  # Market-data farm status is unrelated to account snapshots.
        self.fail(f"IBKR {code}: {message}")

    def fail(self, message):
        with self.lock:
            if not self.closing and self.failure is None:
                self.failure = str(message)

    def connectionClosed(self):
        self.fail("TWS closed the API connection. Check the paper session and try again.")

    def updateAccountValue(self, key, value, currency, accountName):
        if accountName != self.account:
            return
        with self.lock:
            if key.lower() == "accountready":
                self.account_ready = value.lower() == "true"
            if key in ("NetLiquidation", "TotalCashValue", "CashBalance", "AvailableFunds",
                       "BuyingPower", "UnrealizedPnL", "RealizedPnL", "ExchangeRate"):
                self.values[key, currency] = dict(tag=key, value=value, currency=currency)

    def updateAccountTime(self, timeStamp):
        self.account_time = timeStamp

    def updatePortfolio(self, contract, position, marketPrice, marketValue,
                        averageCost, unrealizedPNL, realizedPNL, accountName):
        if accountName != self.account:
            return
        with self.lock:
            if not position:
                self.positions.pop(contract.conId, None)
                return
            self.positions[contract.conId] = dict(
                symbol=contract.localSymbol or contract.symbol, security_type=contract.secType,
                currency=contract.currency, quantity=number(position), average_cost=number(averageCost),
                market_price=number(marketPrice), market_value=number(marketValue),
                unrealised_pnl=number(unrealizedPNL), realised_pnl=number(realizedPNL))

    def accountDownloadEnd(self, accountName):
        if accountName == self.account:
            self.account_done.set()

    def openOrder(self, orderId, contract, order, orderState):
        if order.account != self.account:
            return
        with self.lock:
            self.orders[order.clientId, orderId, order.permId] = dict(
                order_id=orderId, symbol=contract.localSymbol or contract.symbol,
                security_type=contract.secType, currency=contract.currency, side=order.action,
                order_type=order.orderType, quantity=number(order.totalQuantity),
                limit_price=number(order.lmtPrice) if "LMT" in order.orderType else None,
                stop_price=number(order.auxPrice) if "STP" in order.orderType else None,
                status=orderState.status)

    def openOrderEnd(self):
        self.orders_done.set()

    def snapshot(self):
        with self.lock:
            if self.failure:
                raise IBKRError(self.failure)
            if not self.account_ready:
                raise IBKRError("IBKR reports AccountReady=false; wait for the account reset to finish.")
            if not any(v["tag"] == "NetLiquidation" for v in self.values.values()):
                raise IBKRError("TWS returned an incomplete account snapshot; no account value was received.")
            return copy.deepcopy(dict(
                account=self.account, fetched_at=datetime.now(timezone.utc).isoformat(),
                account_time=self.account_time, values=sorted(self.values.values(), key=lambda v: (v["tag"], v["currency"])),
                positions=list(self.positions.values()), orders=list(self.orders.values()), warnings=self.warnings))


def make_client():
    try:
        from ibapi.client import EClient
        from ibapi.wrapper import EWrapper
    except ImportError as exc:
        raise IBKRError("IBKR Python API is missing. Install the official TWS API Python client in this Python environment; see docs/ibkr.md.") from exc

    class Client(SnapshotCallbacks, EWrapper, EClient):
        def __init__(self):
            EWrapper.__init__(self)
            EClient.__init__(self, self)
            SnapshotCallbacks.__init__(self)

    return Client()


def wait_for(client, event, deadline, stage):
    while not event.wait(min(0.05, max(0, deadline - time.monotonic()))):
        if client.failure:
            raise IBKRError(client.failure)
        if time.monotonic() >= deadline:
            raise IBKRError(f"Timed out waiting for {stage}. Check TWS Paper Trading, API socket settings and any connection prompt.")
    if client.failure:
        raise IBKRError(client.failure)


def fetch_snapshot(config, client_factory=make_client):
    try:
        client = client_factory()
    except IBKRError:
        raise
    except Exception as exc:
        raise IBKRError(f"Unable to initialise the IBKR Python API: {exc}") from exc
    deadline = time.monotonic() + config.timeout

    def run():
        try:
            client.connect(config.host, config.port, config.client_id)
            if client.closing:
                client.disconnect()
                return
            client.run()
        except Exception as exc:
            client.fail(f"Unable to connect to TWS paper API at {config.host}:{config.port}: {exc}")

    worker = threading.Thread(target=run, name="ibkr-snapshot", daemon=True)
    worker.start()
    subscribed = False
    result = None
    try:
        wait_for(client, client.ready, deadline, "the TWS handshake")
        wait_for(client, client.accounts_ready, deadline, "the paper account list")
        client.account = select_account(client.accounts, config.account)
        subscribed = True
        client.reqAccountUpdates(True, client.account)
        wait_for(client, client.account_done, deadline, "account balances and positions")
        client.reqAllOpenOrders()  # Does not bind or alter manual/other-client orders.
        wait_for(client, client.orders_done, deadline, "open orders")
        result = client.snapshot()
    except IBKRError:
        raise
    except Exception as exc:
        raise IBKRError(f"Unable to read the TWS paper account: {exc}") from exc
    finally:
        client.closing = True
        cleanup_errors = []
        try:
            if subscribed and client.isConnected():
                client.reqAccountUpdates(False, client.account)
        except Exception as exc:
            cleanup_errors.append(f"Account unsubscribe failed: {exc}")
        try:
            client.disconnect()
        except Exception as exc:
            cleanup_errors.append(f"API disconnect failed: {exc}")
        worker.join(timeout=1)
        if worker.is_alive():
            cleanup_errors.append("The API worker has not stopped yet; check the local TWS connection.")
        if result is not None:
            result["warnings"].extend(cleanup_errors)
    return result


_cache_lock = threading.Lock()
_cache = None


def load_snapshot():
    """Serialize browser refreshes and briefly cache results; never return stale data on failure."""
    global _cache
    config = load_config()
    with _cache_lock:
        now = time.monotonic()
        if _cache and _cache[0] == config and now < _cache[1]:
            result = _cache[2]
        else:
            try:
                result = fetch_snapshot(config)
            except IBKRError as exc:
                result = str(exc)
            _cache = config, time.monotonic() + (5 if isinstance(result, str) else 30), result
        if isinstance(result, str):
            raise IBKRError(result)
        return copy.deepcopy(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="Optional JSON connection configuration")
    parser.add_argument("--once", action="store_true", help="Read one snapshot (the default)")
    args = parser.parse_args()
    try:
        result = fetch_snapshot(load_config(args.config))
    except IBKRError as exc:
        print(f"IBKR paper connection failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
