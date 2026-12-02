"""Distance from a planned entry to a fresh market price, shared by paper execution."""
import os
from decimal import Decimal, InvalidOperation


def max_entry_gap_pct():
    try:
        value = Decimal(os.environ.get("DR1_MAX_ENTRY_GAP_PCT", "1"))
        if not value.is_finite() or not 0 < value <= 100:
            raise ValueError()
        return value
    except (InvalidOperation, ValueError):
        raise ValueError("DR1_MAX_ENTRY_GAP_PCT must be a percentage greater than 0 and at most 100.") from None


def entry_invalidation(entry, current_price):
    """Return a terminal decision only for a valid, positive current price."""
    entry, current_price = Decimal(str(entry)), Decimal(str(current_price))
    if any(not v.is_finite() or v <= 0 for v in (entry, current_price)):
        raise ValueError("Entry and current price must be positive finite prices.")
    maximum = max_entry_gap_pct()
    gap = abs(entry - current_price) / current_price * 100
    if gap > maximum:
        return (f"Invalidated: entry ${entry:.2f} is {gap:.2f}% from current price "
                f"${current_price:.2f}; maximum gap is {maximum.normalize():f}%.")
    return None
