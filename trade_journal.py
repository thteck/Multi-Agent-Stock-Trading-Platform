"""Stock journal estimates from the broker's fill page and position snapshot."""
import re
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation


def _number(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and abs(number.adjusted()) <= 100 else None


def _timestamp(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (AttributeError, ValueError, OverflowError, TypeError):
        return None


def _position_qty(position):
    qty = _number(position.get("qty"))
    if qty is None or position.get("side") not in ("long", "short"):
        return None
    return -abs(qty) if position["side"] == "short" else abs(qty)


def _stock(symbol, asset_classes):
    if asset_classes:
        return asset_classes == {"us_equity"}
    # The FILL endpoint omits asset_class. Recognise conventional stock tickers
    # when the matching order is outside the separately paginated order list.
    return re.fullmatch(r"[A-Z]{1,5}(?:[.-][A-Z])?", symbol) is not None


def _cycles(symbol, fills, balance):
    """Split each fill at a position reversal and emit only complete flat-to-flat cycles."""
    trade = None
    for stamp, change, price in fills:
        if balance and (balance > 0) != (change > 0):
            closing = min(abs(balance), abs(change))
            signed_close = -closing if balance > 0 else closing
            balance += signed_close
            change -= signed_close
            if trade is not None:
                exit_value += closing * price
                if not balance:
                    direction = 1 if trade["direction"] == "Long" else -1
                    trade.update(exit_date=stamp.date().isoformat(), exit=exit_value / trade["qty"],
                                 entry=entry_value / trade["qty"], pnl=direction * (exit_value - entry_value),
                                 duration=(stamp.date() - entry_day).days)
                    yield stamp, trade
                    trade = None
        if change:
            if not balance:
                entry_day = stamp.date()
                trade = dict(symbol=symbol, direction="Long" if change > 0 else "Short",
                             entry_date=entry_day.isoformat(), qty=Decimal(0), stop=None,
                             target=None, risk=None, r=None, open_comm=None, close_comm=None)
                entry_value = exit_value = Decimal(0)
            if trade is not None:
                trade["qty"] += abs(change)
                entry_value += abs(change) * price
            balance += change


def broker_journal(history, snapshot, fill_token=None):
    """Return gross, completed stock trades on this execution page, oldest exit first.

    The oldest page starts at account inception. On a truncated newest page,
    subtract visible fills from the current holding to find the starting balance.
    A middle page has neither anchor. A cycle already open at the page boundary
    contributes no trade until a new cycle begins.
    """
    oldest = not history.get("next_fill_token")
    if fill_token and not oldest:
        return []
    positions = {p.get("symbol"): p for p in snapshot["positions"]}
    classes = defaultdict(set)
    for record in [*snapshot["positions"], *snapshot["orders"], *history["closed_orders"]]:
        if record.get("asset_class"):
            classes[record.get("symbol")].add(record["asset_class"])
    by_symbol = defaultdict(list)
    invalid = set()
    seen = {}
    for fill in reversed(history["fills"]):
        symbol = fill.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            return []  # This fill could change the inventory of any displayed symbol.
        if fill.get("asset_class"):
            classes[symbol].add(fill["asset_class"])
        if fill.get("id") in seen:
            if fill != seen[fill["id"]]:
                invalid.update((symbol, seen[fill["id"]]["symbol"]))
            continue
        seen[fill.get("id")] = fill
        qty, price = _number(fill.get("qty")), _number(fill.get("price"))
        stamp = _timestamp(fill.get("transaction_time"))
        side = fill.get("side")
        if (not fill.get("id") or qty is None or qty <= 0 or price is None or price <= 0
                or stamp is None or side not in ("buy", "sell", "sell_short")):
            invalid.add(symbol)
            continue
        by_symbol[symbol].append((stamp, qty if side == "buy" else -qty, price))

    closed = []
    snapshot_at = _timestamp(snapshot.get("fetched_at"))
    for symbol, fills in by_symbol.items():
        if symbol in invalid or not _stock(symbol, classes[symbol]):
            continue
        fills.sort(key=lambda execution: execution[0])
        opening_balance = Decimal(0)
        if not fill_token:
            ending_balance = _position_qty(positions[symbol]) if symbol in positions else Decimal(0)
            if ending_balance is None or (snapshot_at and fills[-1][0] > snapshot_at):
                continue
            opening_balance = ending_balance - sum(qty for _, qty, _ in fills)
            if oldest and opening_balance:
                # Inventory doesn't reconcile, e.g. a split, transfer or stale snapshot.
                continue
        closed.extend(_cycles(symbol, fills, opening_balance))
    return [trade for _, trade in sorted(closed, key=lambda item: (item[0], item[1]["symbol"]))]


def broker_open_risk(snapshot):
    """Percent of equity at risk from cost to the active stop, across all positions."""
    positions = snapshot["positions"]
    if not positions:
        return Decimal(0)
    equity = _number(snapshot["account"].get("equity"))
    if not equity or equity <= 0 or snapshot.get("orders_truncated"):
        return None
    total = Decimal(0)
    for position in positions:
        symbol = position.get("symbol")
        qty = _position_qty(position)
        entry = _number(position.get("avg_entry_price"))
        if (not isinstance(symbol, str) or not qty or not entry or entry <= 0
                or not _stock(symbol, {position["asset_class"]} if position.get("asset_class") else set())):
            return None
        side = "sell" if qty > 0 else "buy"
        stops = [order for order in snapshot["orders"] if order.get("symbol") == symbol
                 and order.get("side") == side and order.get("type") == "stop"
                 and order.get("status") in ("new", "partially_filled")]
        if len(stops) != 1:
            return None
        stop = stops[0]
        price = _number(stop.get("stop_price"))
        ordered, filled = _number(stop.get("qty")), _number(stop.get("filled_qty"))
        if (not price or price <= 0 or ordered is None or filled is None
                or filled < 0 or ordered - filled != abs(qty)):
            return None
        total += max(Decimal(0), (entry - price) * qty)
    return total * 100 / equity
