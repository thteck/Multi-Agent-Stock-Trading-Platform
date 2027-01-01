"""Close-of-session inputs shared by DR1 training and portfolio backtests.

Price bars include pre-window history. Only setup bars need the full feature
set, but every symbol with 20 sessions of history contributes to the market
proxy, even if it never produces a setup. No fitted normalization is used.
"""
from collections import defaultdict
from datetime import date
from math import sqrt


MARKET_FEATURES = ("atr", "rsi", "ma_slope", "relative_volume", "volume_known",
                   "market_breadth", "benchmark_trend", "relative_strength",
                   "bull_market", "bear_market", "sideways_market")
_EPOCH = date(1970, 1, 1).toordinal()
_SCALE = 100_000_000


def _bounded(value):
    return max(-1., min(1., value))


def market_vector(row):
    """Map fractional returns and price ratios to bounded policy inputs."""
    volume = row.get("relative_volume")
    regime = row.get("regime")
    return (_bounded(10 * row.get("atr", 0.)),
            row.get("rsi", 50.) / 50 - 1,
            _bounded(20 * row.get("ma_slope", 0.)),
            _bounded(volume - 1) if volume is not None else 0., float(volume is not None),
            2 * row.get("market_breadth", .5) - 1,
            _bounded(10 * row.get("benchmark_trend", 0.)),
            _bounded(5 * row.get("relative_strength", 0.)),
            float(regime == "bull"), float(regime == "bear"), float(regime == "sideways"))


def correlation(left, right):
    """Pearson correlation over the last 20 overlapping daily returns."""
    dates = sorted(left.keys() & right.keys())[-20:]
    if len(dates) < 5:
        return None
    a = sum(left[d] for d in dates) / len(dates)
    b = sum(right[d] for d in dates) / len(dates)
    xx = yy = xy = 0.
    for d in dates:
        x, y = left[d] - a, right[d] - b
        xx += x * x
        yy += y * y
        xy += x * y
    if xx < 1e-20 or yy < 1e-20:
        return None
    return _bounded(xy / sqrt(xx * yy))


def _setup(bars, dates, i):
    """Compute indicators at i only. ATR and RSI use simple 14-session averages."""
    close = float(bars[i][4])
    recent = {dates[j]: float(bars[j][4]) / float(bars[j - 1][4]) - 1 for j in range(max(1, i - 19), i + 1)}
    fields = dict(regime="unknown", recent_returns=recent)
    if i >= 14:
        up = down = ranges = 0.
        for j in range(i - 13, i + 1):
            prev = float(bars[j - 1][4])
            low, high, _, last = map(float, bars[j][1:5])
            ranges += max(high, prev) - min(low, prev)
            up += max(0, last - prev)
            down += max(0, prev - last)
        fields["atr"] = ranges / (14 * close)
        fields["rsi"] = 100 * up / (up + down) if up + down else 50.
    if i >= 20:
        fields["momentum"] = close / float(bars[i - 20][4]) - 1
        volumes = [float(b[5] or 0) for b in bars[i - 20:i + 1]]
        # The OHLC-only adapter also uses zero for missing volume. Never
        # interpret absent history as unusually high or low activity.
        if min(volumes) > 0:
            fields["relative_volume"] = volumes[-1] * 20 / sum(volumes[:-1])
    if i >= 24:
        current = sum(float(b[4]) for b in bars[i - 19:i + 1])
        earlier = sum(float(b[4]) for b in bars[i - 24:i - 4])
        fields["ma_slope"] = current / earlier - 1
    return fields


def annotate(rows, daily, *, start=None, end=None):
    """Enrich dense or sparse instructions in place and return the market profile.

    Pass inclusive date bounds for sparse rows. The daily feed includes all
    available warmup bars in ascending UTC order. An optional seventh value is
    the sector known on that date, never filled backwards from later dates.
    """
    by_date = defaultdict(list)
    for row in rows:
        by_date[row["time"]].append(row)
    if not by_date and (start is None or end is None):
        return []
    first = start.isoformat() if start else min(by_date)
    last = end.isoformat() if end else max(by_date)
    dates = []
    profile = []
    for i, bar in enumerate(daily):
        day = date.fromordinal(_EPOCH + int(bar[0]) // 86400).isoformat()
        if day > last:
            break
        dates.append(day)
        if day < first:
            continue
        # Integer units make summing thousands of contributions independent of
        # download completion order. Limit a single outlier to a 100% move.
        change = _bounded(float(bar[4]) / float(daily[i - 20][4]) - 1) if i >= 20 else None
        profile.append((day, round(change * _SCALE) if change is not None else None))
        setup = None
        for row in by_date.get(day, ()):
            if i:
                row["return_1d"] = float(bar[4]) / float(daily[i - 1][4]) - 1
            if len(bar) > 6 and bar[6]:
                row["sector"] = bar[6]
            if row.get("confirmed_entry"):
                if setup is None:
                    setup = _setup(daily, dates, i)
                row.update(setup)
    return profile


class Market:
    """Equal-weight 20-session return and advancing share, by close date."""

    def __init__(self):
        self._totals = defaultdict(lambda: [0, 0, 0])

    def add(self, profile):
        for day, change in profile:
            totals = self._totals[day]
            if change is not None:
                totals[0] += change
                totals[1] += int(change > 0)
                totals[2] += 1

    def _context(self, day):
        total, up, n = self._totals.get(day, (0, 0, 0))
        if n < 2:
            return "unknown", 0., .5
        trend, breadth = total / (_SCALE * n), up / n
        if trend >= .02 and breadth >= .55:
            regime = "bull"
        elif trend <= -.02 and breadth <= .45:
            regime = "bear"
        else:
            regime = "sideways"
        return regime, trend, breadth

    def regimes(self):
        return {d: self._context(d)[0] for d in self._totals}

    def apply(self, days):
        """Attach shared context to each setup, independent of its entry rule."""
        for day, rows in days.items():
            regime, trend, breadth = self._context(day)
            for _, row in rows:
                if row.get("confirmed_entry"):
                    strength = row.get("momentum", trend) - trend if regime != "unknown" else 0.
                    row.update(regime=regime, market_breadth=breadth, benchmark_trend=trend,
                               relative_strength=strength)
