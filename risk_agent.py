"""Read-only risk tools for whole-share sizing and concurrent trade capacity."""
from decimal import Decimal, InvalidOperation

from alpaca import AlpacaError
from langfuse_trace import observe


RISK_FRACTION = Decimal(".01")
POSITION_FRACTION = Decimal(".10")
MAX_POSITIONS = 5


def decimal(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError()
        return result
    except (InvalidOperation, ValueError):
        raise AlpacaError("Missing or invalid price/account amount.") from None


def occupied_symbols(positions, orders):
    """Count a ticker once across long/short holdings, entries and working exits."""
    held = {_symbol(p.get("symbol")) for p in positions if decimal(p.get("qty")) != 0}
    return held | {_symbol(o.get("symbol")) for o in orders}


def _symbol(value):
    if not isinstance(value, str) or not value.strip():
        raise AlpacaError("Missing stock symbol.")
    return value.strip().upper().replace(".", "-")


def _reserved_buys(orders):
    reserved = Decimal(0)
    for order in orders:
        if order.get("side") == "sell":
            continue
        if order.get("side") != "buy":
            raise AlpacaError("An open order is missing a valid side.")
        # Notional or market buys may have no share count or price cap.
        if order.get("qty") is None:
            return None
        qty = decimal(order["qty"])
        filled = decimal(order.get("filled_qty", 0))
        if qty <= 0 or not 0 <= filled <= qty:
            raise AlpacaError("An open buy has invalid quantities.")
        if filled < qty:
            price = decimal(order.get("limit_price") or 0)
            if price <= 0:
                return None
            reserved += (qty - filled) * price
    return reserved


@observe("whole_share_quantity")
def whole_share_quantity(equity, available, entry, stop, *, position_fraction=None):
    """Cap by stop risk, spendable cash and, when applicable, position value."""
    if not 0 < stop < entry or min(equity, available) <= 0:
        return 0
    by_risk = equity * RISK_FRACTION // (entry - stop)
    by_cash = available // entry
    if position_fraction is None:
        return int(min(by_risk, by_cash))
    return int(min(by_risk, by_cash, equity * position_fraction // entry))


class RiskAgent:
    """Evaluate a single reconciled account snapshot without reserving or sending orders."""

    def __init__(self, account, positions, orders, *, unreported=(), orders_left=None):
        if orders_left is not None and (type(orders_left) is not int or orders_left < 0):
            raise ValueError("Remaining order quota must be a nonnegative integer.")
        self._account = account
        self._orders = tuple(orders)
        self._unreported = tuple(unreported)
        self.occupied = occupied_symbols(positions, (*self._orders, *self._unreported))
        self.free_slots = max(0, MAX_POSITIONS - len(self.occupied))
        self.orders_left = orders_left

    @observe("trade_capacity")
    def trade_capacity(self):
        """Upper bound on new distinct tickers, including any one-pass order quota."""
        if self.orders_left is None:
            return self.free_slots
        return min(self.free_slots, self.orders_left)

    def size_position(self, symbol, entry, stop):
        """Return the permitted shares, dollar commitment and risk at the planned stop."""
        with observe("size_position") as fields:
            decision = self._size_position(symbol, entry, stop)
            fields["outcome"] = decision["code"]
            return decision

    def _size_position(self, symbol, entry, stop):
        remaining = self.trade_capacity()
        decision = dict(qty=0, notional="0.00", stop_risk="0.00", free_slots=self.free_slots,
                        orders_left=self.orders_left, remaining_trades=remaining,
                        remaining_trades_after=remaining)
        if _symbol(symbol) in self.occupied:
            return dict(decision, code="duplicate_symbol",
                        reason="Waiting: this symbol already has a position or open order.")
        if not self.free_slots:
            return dict(decision, code="portfolio_full", reason="Waiting: five-symbol portfolio limit reached.")
        if not remaining:
            return dict(decision, code="pass_limit", reason="One-pass submission limit reached.")

        entry, stop = decimal(entry), decimal(stop)
        if not 0 < stop < entry:
            return dict(decision, code="invalid_prices",
                        reason="Skipped: a long entry needs a positive stop below entry.")
        reserved = _reserved_buys(self._orders)
        extra = _reserved_buys(self._unreported)
        if reserved is None or extra is None:
            return dict(decision, code="uncapped_buy",
                        reason="Waiting: an existing uncapped buy prevents reliable cash sizing.")
        # Reported buys already reduce buying power. Unreported buys still need
        # to be reserved against both cash and buying power.
        cash = decimal(self._account.get("cash"))
        available = min(cash - reserved, decimal(self._account.get("buying_power"))) - extra
        qty = whole_share_quantity(decimal(self._account.get("equity")), available, entry, stop,
                                   position_fraction=POSITION_FRACTION)
        if qty == 0:
            return dict(decision, code="insufficient_funds",
                        reason="Waiting: insufficient cash or risk capacity for one share.")
        return dict(decision, code="ready", reason="Ready", qty=qty, notional=f"{qty * entry:.2f}",
                    stop_risk=f"{qty * (entry - stop):.2f}", remaining_trades_after=remaining - 1)
