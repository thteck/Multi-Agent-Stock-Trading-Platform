"""Shared fixed-risk sizing and read-only account capacity checks."""
from decimal import Decimal, InvalidOperation

from alpaca import AlpacaError
from dr1 import REWARD_R
from langfuse_trace import observe


STARTING_CASH = Decimal("100000")
RISK_FRACTION = Decimal(".01")
FIXED_RISK = STARTING_CASH * RISK_FRACTION
MAX_POSITIONS = 5


def decimal(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError()
        return result
    except (InvalidOperation, ValueError):
        raise AlpacaError("Missing or invalid price/account amount.") from None


def held_symbols(positions):
    """Count distinct nonzero positions, including partial fills and shorts."""
    return {_symbol(p.get("symbol")) for p in positions if decimal(p.get("qty")) != 0}


def order_symbols(orders):
    return {_symbol(o.get("symbol")) for o in orders}


def occupied_symbols(positions, orders):
    """Count a ticker once across long/short holdings, entries and working exits."""
    return held_symbols(positions) | order_symbols(orders)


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


def fixed_risk_quantity(entry, stop, *, available=None, risk=FIXED_RISK):
    """Size a full risk unit. Optionally check funding for fractional shares."""
    if not 0 < stop < entry or risk <= 0:
        return Decimal(0)
    distance = entry - stop
    # Check funding before division to avoid rounding a recurring share count.
    if available is not None and risk * entry > available * distance:
        return Decimal(0)
    return risk / distance


@observe("whole_share_quantity")
def whole_share_quantity(equity, available, entry, stop):
    """Preserve current-equity and cash caps for the separate local paper replay."""
    if not 0 < stop < entry or min(equity, available) <= 0:
        return 0
    by_risk = equity * RISK_FRACTION // (entry - stop)
    by_cash = available // entry
    return int(min(by_risk, by_cash))


class RiskAgent:
    """Evaluate a single reconciled account snapshot without reserving or sending orders."""

    def __init__(self, account, positions, orders, *, unreported=(), orders_left=None):
        if orders_left is not None and (type(orders_left) is not int or orders_left < 0):
            raise ValueError("Remaining order quota must be a nonnegative integer.")
        self._account = account
        self._orders = tuple(orders)
        self._unreported = tuple(unreported)
        self.held = held_symbols(positions)
        self.reserved = order_symbols((*self._orders, *self._unreported)) - self.held
        self.occupied = self.held | self.reserved
        self.free_slots = max(0, MAX_POSITIONS - len(self.occupied))
        self.orders_left = orders_left

    @observe("trade_capacity")
    def trade_capacity(self):
        """Upper bound on new distinct tickers, including any one-pass order quota."""
        if self.orders_left is None:
            return self.free_slots
        return min(self.free_slots, self.orders_left)

    def slot_summary(self):
        return dict(held_count=len(self.held), reserved_count=len(self.reserved),
                    reserved_symbols=sorted(self.reserved), free_slots=self.free_slots)

    def size_position(self, symbol, entry, stop):
        """Return the permitted shares, dollar commitment and risk at the planned stop."""
        with observe("size_position") as fields:
            decision = self._size_position(symbol, entry, stop)
            fields["outcome"] = decision["code"]
            return decision

    def _size_position(self, symbol, entry, stop):
        remaining = self.trade_capacity()
        decision = dict(qty=0, notional="0.00", stop_risk="0.00", target_gain="0.00",
                        risk_budget=f"{FIXED_RISK:.2f}", **self.slot_summary(),
                        orders_left=self.orders_left, remaining_trades=remaining,
                        remaining_trades_after=remaining)
        if _symbol(symbol) in self.occupied:
            return dict(decision, code="duplicate_symbol",
                        reason="Waiting: this symbol already has a position or open order.")
        if len(self.held) >= MAX_POSITIONS:
            return dict(decision, code="portfolio_full", reason="Waiting: five-symbol portfolio limit reached.")
        if not self.free_slots:
            return dict(decision, code="slots_reserved", reason="Waiting for a reserved portfolio slot to open.")
        if not remaining:
            return dict(decision, code="pass_limit", reason="One-pass submission limit reached.")

        entry, stop = decimal(entry), decimal(stop)
        if not 0 < stop < entry:
            return dict(decision, code="invalid_prices",
                        reason="Skipped: a long entry needs a positive stop below entry.")
        # The backtest allows fractions. Alpaca GTC brackets take whole shares.
        model_qty = fixed_risk_quantity(entry, stop)
        decision.update(model_qty=str(model_qty), risk_per_share=f"{entry - stop:.2f}")
        qty = int(model_qty)
        if not qty:
            return dict(decision, code="risk_limit",
                        reason="Skipped: one share exceeds the risk budget.")
        reserved = _reserved_buys(self._orders)
        extra = _reserved_buys(self._unreported)
        if reserved is None or extra is None:
            return dict(decision, code="uncapped_buy",
                        reason="Waiting: an existing uncapped buy prevents reliable cash sizing.")
        # Reported buys already reduce buying power. Unreported buys still need
        # to be reserved against both cash and buying power.
        cash = decimal(self._account.get("cash"))
        available = min(cash - reserved, decimal(self._account.get("buying_power"))) - extra
        # Current equity must be valid, but does not resize the fixed budget.
        if decimal(self._account.get("equity")) <= 0 or qty * entry > available:
            return dict(decision, code="insufficient_funds",
                        reason="Waiting: insufficient cash or buying power for the full position.")
        stop_risk = qty * (entry - stop)
        return dict(decision, code="ready", reason="Ready", qty=qty, notional=f"{qty * entry:.2f}",
                    stop_risk=f"{stop_risk:.2f}", target_gain=f"{stop_risk * REWARD_R:.2f}",
                    remaining_trades_after=remaining - 1)
