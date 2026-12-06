"""Daily long DR1 detection. See docs/agents.md for source pages and conventions."""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from statistics import median


STRATEGY = "dr1-daily-v8"
LOOKBACK = 252
BASE_BARS = 5
CONFIRM_BARS = 3  # Count the first sweep as session one.
TICK = Decimal("0.01")
LP_TOUCH_FRACTION = Decimal("0.10")
LP_REBOUND_FRACTION = Decimal("0.50")
REWARD_R = 2


@dataclass(frozen=True)
class Candle:
    time: str | int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal

    @classmethod
    def from_row(cls, row, *, on_tick=False):
        prices = [Decimal(str(row[k])) for k in ("open", "high", "low", "close")]
        if any(not p.is_finite() or p <= 0 for p in prices):
            raise ValueError("Prices must be finite and positive")
        opening, high, low, close = prices
        if not low <= min(opening, close) <= max(opening, close) <= high:
            raise ValueError("Invalid OHLC range")
        if on_tick:
            prices = [p.quantize(TICK, rounding=ROUND_HALF_UP) for p in prices]
            if min(prices) <= 0:
                raise ValueError("Price is below the paper tick size")
        return cls(row["time"], *prices)

    @property
    def span(self):
        return self.high - self.low

    @property
    def timestamp(self):
        if isinstance(self.time, int):
            return datetime.fromtimestamp(self.time, timezone.utc)
        return datetime.fromisoformat(self.time)


def bullish_bar(bar, normal_range):
    """Level 1 execution bars. A large bullish flush is excluded from Mark Up."""
    span = bar.span
    if not span:
        return None
    if 3 * (min(bar.open, bar.close) - bar.low) >= 2 * span:
        return "Bullish Pin"
    body = bar.close - bar.open
    if 3 * body >= 2 * span:
        if normal_range > 0 and 2 * span < 3 * normal_range:
            return "Mark Up"
    elif 2 * span <= 5 * body <= 3 * span and 3 * (bar.close - bar.low) >= 2 * span:
        return "Bullish Ice Cream"
    return None


def execution(bars, sweep_index=0):
    """Recognise the completed formation, starting no earlier than the LP sweep."""
    end = len(bars) - 1
    if end < BASE_BARS:
        return None
    bar = bars[end]
    # A Force Strike can end with a bullish bar of its own. Price the whole
    # false break and recovery when it qualifies, including its extreme wicks.
    for start in range(max(end-2, sweep_index, BASE_BARS), end+1):
        cluster = bars[start:]
        formation = Candle(cluster[0].time, cluster[0].open, max(b.high for b in cluster),
                           min(b.low for b in cluster), bar.close)
        typical = median(b.span for b in bars[start-BASE_BARS:start])
        if not bullish_bar(formation, typical):
            continue
        for m in range(max(0, start-6), start-1):
            mother = bars[m]
            if (cluster[0].low < mother.low <= bar.close <= mother.high
                    and all(mother.low <= b.low and b.high <= mother.high for b in bars[m+1:start])
                    and all(b.close < mother.low for b in cluster[:-1])):
                return "Bullish Force Strike", formation
    previous = bars[end-1]
    if previous.low <= bar.low and bar.high <= previous.high:
        return None  # An inside bar alone is a prelude, not a completed false break.
    name = bullish_bar(bar, median(b.span for b in bars[end-BASE_BARS:end]))
    if name:
        return name, bar
    return None


@dataclass(frozen=True)
class SupportTest:
    departure: int
    touch: int


def support_test(bars, pivot, sweep):
    """Find a rebound and the lowest subsequent held touch before the sweep."""
    lp = bars[pivot].low
    typical = median(b.span for b in bars[pivot-1:pivot+2])
    zone_top = lp + typical * LP_TOUCH_FRACTION
    move = max(TICK, typical * LP_REBOUND_FRACTION)
    if bars[pivot-1].close < lp + move:
        return None
    departure = touch = None
    for j in range(pivot+1, sweep):
        bar = bars[j]
        if bar.low <= zone_top:
            # The scan retires a pivot on its first undercut. Keep the
            # lowest touch if support is tested over several bars.
            if departure is not None and (touch is None or bar.low < bars[touch].low):
                touch = j
        elif departure is None and bar.close >= lp + move:
            departure = j
    return SupportTest(departure, touch) if touch is not None else None


@dataclass(frozen=True)
class Sweep:
    pivot: int
    index: int
    peak: Decimal
    peak_time: str | int
    midpoint: Decimal
    origin: Decimal
    origin_time: str | int
    test: SupportTest


def majority_sweep(bars, pivot):
    """Use only the pre-sweep base and the open/low of the first piercing bar."""
    i = len(bars) - 1
    base = bars[pivot-1:i]
    if len(base) < BASE_BARS:
        return None
    test = support_test(bars, pivot, i)
    if test is None:
        return None
    # Sideways convention: net displacement is at most half the close-to-close path.
    travel = sum(abs(b.close - a.close) for a, b in zip(base, base[1:]))
    if 2 * abs(base[-1].close - base[0].close) > travel:
        return None
    peak_bar = max(bars[pivot+1:i], key=lambda b: b.high)
    peak, peak_time = peak_bar.high, peak_bar.time
    current = bars[i]
    if current.open > peak:
        peak, peak_time = current.open, current.time
    midpoint = (bars[pivot].low + peak) / 2
    # Trace only the final descending leg. A later bounce below the midpoint
    # cannot inherit the height of an earlier rally. Never use the sweep-day high.
    j = i - 1
    while (j > pivot + 1 and bars[j].high <= bars[j-1].high
           and bars[j].low <= bars[j-1].low):
        j -= 1
    origin, origin_time = bars[j].high, bars[j].time
    if current.open > origin:
        origin, origin_time = current.open, current.time
    if origin > midpoint:
        return Sweep(pivot, i, peak, peak_time, midpoint, origin, origin_time, test)
    return None


def profit_target(entry, stop):
    return entry + REWARD_R * (entry - stop)


def long_plan(formation, swing_low, peak):
    """Use the worksheet's Find Target or Find Entry calculation inside the sweet spot."""
    stop = swing_low - TICK
    if stop <= 0:
        return None
    floor = ((formation.high + formation.low) / 2).quantize(TICK, rounding=ROUND_CEILING)
    ceiling = formation.high + TICK
    entry, entry_type = ceiling, "breakout"
    if profit_target(entry, stop) > peak:
        entry = (stop + (peak - stop) / (REWARD_R + 1)).quantize(TICK, rounding=ROUND_FLOOR)
        if entry < floor:
            return None
        entry_type = "pullback"
    return dict(entry_type=entry_type, entry_floor=str(floor), entry_ceiling=str(ceiling),
                entry=str(entry), stop=str(stop), target=str(profit_target(entry, stop)), reward_r=REWARD_R)


def confirm(bars, setup, low_bar, name, formation):
    plan = long_plan(formation, low_bar.low, setup.peak)
    if plan is None:
        return None
    bar, lp, sweep = bars[-1], bars[setup.pivot], bars[setup.index]
    # The sweep close and all later highs are known to occur after the first
    # piercing low. The sweep high itself could have preceded the low.
    target = Decimal(plan["target"])
    if sweep.close >= target or any(b.high >= target for b in bars[setup.index+1:]):
        return None
    return dict(strategy=STRATEGY, time=bar.time, close=str(bar.close),
                support=str(lp.low), lp_time=lp.time, peak=str(setup.peak),
                lp_departure_time=bars[setup.test.departure].time,
                lp_retest_time=bars[setup.test.touch].time,
                lp_retest_low=str(bars[setup.test.touch].low),
                peak_time=setup.peak_time, midpoint=str(setup.midpoint),
                flush_start=str(setup.origin), flush_start_time=setup.origin_time,
                sweep_time=sweep.time, sweep_low=str(sweep.low), swing_low=str(low_bar.low),
                swing_low_time=low_bar.time, swing_low_close=str(low_bar.close),
                confirmation=name, confirmation_bar=len(bars)-setup.index,
                formation_start=formation.time, formation_low=str(formation.low),
                formation_high=str(formation.high), **plan)


def scan(rows):
    """Return annotated bars and first confirmations in chronological order."""
    bars, intact, pending = [], [], []
    annotated, signals = [], []
    previous_session = None
    for row in rows:
        current = Candle.from_row(row, on_tick=True)
        if bars and current.time == bars[-1].time and current == bars[-1]:
            continue
        session = current.timestamp.date()
        if previous_session is not None and session <= previous_session:
            raise ValueError("Conflicting or out-of-order daily session")
        previous_session = session
        i = len(bars)
        bars.append(current)
        pending = [s for s in pending if i - s.index < CONFIRM_BARS]
        remaining = []
        for pivot in intact:
            if i - pivot > LOOKBACK:
                continue
            if current.low < bars[pivot].low:
                setup = majority_sweep(bars, pivot)
                if setup:
                    pending.append(setup)
            else:
                remaining.append(pivot)
        # Track strict pivot candidates. The first undercut checks for a held retest.
        if i >= 2 and bars[i-2].low > bars[i-1].low < current.low:
            remaining.append(i-1)
        intact = remaining
        # The replay must test touches on the same tick grid as the detector.
        annotated_bar = dict(row, open=str(current.open), high=str(current.high),
                             low=str(current.low), close=str(current.close),
                             confirmed_entry="", confirmed_stop="", confirmed_target="",
                             confirmed_entry_type="", confirmed_entry_floor="", confirmed_reward_r="")
        # Most recent sweep, then most recent reclaimed LP. One order per reversal.
        for setup in reversed(pending.copy()):
            lp = bars[setup.pivot].low
            if current.close < lp:
                continue
            # A close below LP must come from a candle at the actual setup low.
            # If that price is tested twice, either candle can supply the close.
            window = bars[setup.index:]
            low = min(b.low for b in window)
            low_bar = next((b for b in window if b.low == low and b.close < lp), None)
            if low_bar is None:
                continue
            exe = execution(bars, setup.index)
            if exe is None:
                continue
            # The first qualifying EXE fixes this LP's prices, even if the
            # worksheet leaves no executable entry. Check other reclaimed LPs.
            pending.remove(setup)
            signal = confirm(bars, setup, low_bar, *exe)
            if signal:
                signals.append(signal)
                annotated_bar.update(confirmed_entry=signal["entry"], confirmed_stop=signal["stop"],
                                     confirmed_target=signal["target"],
                                     confirmed_entry_type=signal["entry_type"],
                                     confirmed_entry_floor=signal["entry_floor"], confirmed_reward_r=REWARD_R)
                pending.clear()
                break
        annotated.append(annotated_bar)
    return annotated, signals
