"""Close-of-session inputs shared by DR1 training and portfolio backtests.

Price bars include pre-window history. Only setup bars need the full feature
set, but every symbol with 20 sessions of history contributes to the market
proxy, even if it never produces a setup. No fitted normalization is used.
"""
from collections import defaultdict
from datetime import date
from math import sqrt
from statistics import fmean


_KNOWN = {"trend": "macd_histogram", "sma_50": "sma_50", "sma_200": "sma_200",
          "volatility": "volatility_percentile", "price": "close", "liquidity": "avg_dollar_volume",
          "spread": "spread_bps", "turnover": "turnover", "sector_momentum": "sector_momentum",
          "spy": "spy_trend", "qqq": "qqq_trend", "vix": "vix", "adx": "adx",
          "price_history": "momentum", "earnings": "earnings_days", "event": "event_days"}
MARKET_FEATURES = ("atr", "rsi", "ma_slope", "relative_volume", "volume_known",
                   "market_breadth", "benchmark_trend", "relative_strength",
                   "bull_market", "bear_market", "sideways_market",
                   "stop_fraction", "adx", "macd", "macd_histogram", "sma_50", "sma_200",
                   "gap_frequency", "volatility_percentile", "support_distance",
                   "resistance_distance", "support_strength", "breakout_quality",
                   "price", "avg_dollar_volume", "spread_bps", "turnover", "quoted_spread",
                   "sector_momentum", "relative_sector", "spy_trend", "qqq_trend",
                   "relative_spy", "vix", "earnings_proximity", "event_proximity",
                   *(name + "_known" for name in _KNOWN))
_EPOCH = date(1970, 1, 1).toordinal()
_SCALE = 100_000_000


def _bounded(value):
    return max(-1., min(1., value))


def market_scale(name, raw_value):
    """Map nonnegative screen values and thresholds monotonically into [0, 1)."""
    if raw_value is None:
        return 0.
    value = float(raw_value)
    midpoint = {"price": 20., "avg_dollar_volume": 10_000_000., "spread_bps": 20., "turnover": .01}
    return value / (value + midpoint[name])


def _stop_fraction(row):
    if "stop_fraction" in row:
        return row["stop_fraction"]
    if row.get("confirmed_entry") and row.get("confirmed_stop") is not None:
        return 1 - float(row["confirmed_stop"]) / float(row["confirmed_entry"])
    return 0.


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
            float(regime == "bull"), float(regime == "bear"), float(regime == "sideways"),
            _stop_fraction(row), row.get("adx", 0.) / 100,
            _bounded(20 * row.get("macd", 0.)), _bounded(100 * row.get("macd_histogram", 0.)),
            _bounded(4 * row.get("sma_50", 0.)), _bounded(2 * row.get("sma_200", 0.)),
            row.get("gap_frequency", 0.), 2 * row.get("volatility_percentile", .5) - 1,
            _bounded(5 * row.get("support_distance", 0.)), _bounded(5 * row.get("resistance_distance", 0.)),
            row.get("support_strength", 0.), _bounded(row.get("breakout_quality", 0.)),
            market_scale("price", row.get("close")), market_scale("avg_dollar_volume", row.get("avg_dollar_volume")),
            market_scale("spread_bps", row.get("spread_bps")), market_scale("turnover", row.get("turnover")),
            float(row.get("quoted_spread", False)), _bounded(5 * row.get("sector_momentum", 0.)),
            _bounded(5 * row.get("relative_sector", 0.)), _bounded(10 * row.get("spy_trend", 0.)),
            _bounded(10 * row.get("qqq_trend", 0.)), _bounded(5 * row.get("relative_spy", 0.)),
            _bounded(row.get("vix", 20.) / 20 - 1),
            1 / (1 + row["earnings_days"]) if "earnings_days" in row else 0.,
            1 / (1 + row["event_days"]) if "event_days" in row else 0.,
            *(float(row.get(k) is not None) for k in _KNOWN.values()))


def coverage(days):
    """Count available fields once per setup symbol/date over only the supplied dates."""
    keys = ("atr", "relative_volume", "stop_fraction", "gap_frequency", "breakout_quality",
            "quoted_spread", "sector", *_KNOWN.values())
    rows = {}
    for day, rules in days.items():
        for rule, setups in rules.items():
            if not rule.startswith("_"):
                for symbol, row in setups:
                    if row.get("confirmed_entry"):
                        rows.setdefault((symbol, day), row)
    return {k: dict(known=sum(row.get(k) is not None for row in rows.values()), total=len(rows)) for k in keys}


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


def _ema(values, period):
    """Seed with a simple mean, then apply the conventional EMA update."""
    current = fmean(values[:period])
    yield current
    alpha = 2 / (period + 1)
    for value in values[period:]:
        current += alpha * (value - current)
        yield current


def _adx(bars):
    """Wilder ADX(14), with the first 14 DX values averaged for initialization."""
    plus = minus = tr = adx = 0.
    for j in range(1, len(bars)):
        prev_low, prev_high, _, prev_close = map(float, bars[j-1][1:5])
        low, high = map(float, bars[j][1:3])
        up, down = high - prev_high, prev_low - low
        if j > 14:
            plus *= 13 / 14
            minus *= 13 / 14
            tr *= 13 / 14
        plus += up if up > max(down, 0) else 0
        minus += down if down > max(up, 0) else 0
        tr += max(high, prev_close) - min(low, prev_close)
        if j >= 14:
            # The common true-range denominator in +DI and -DI cancels in DX.
            dx = 100 * abs(plus - minus) / (plus + minus) if tr and plus + minus else 0.
            adx = adx + dx / 14 if j <= 27 else (adx * 13 + dx) / 14
    return min(100., adx)


def _technical(fields, bars):
    """Use a fixed trailing history so backtests and training have identical seeds."""
    closes = [float(b[4]) for b in bars]
    n, close = len(closes), closes[-1]
    if n >= 28:
        fields["adx"] = _adx(bars)
    if n >= 34:
        fast, slow = list(_ema(closes, 12))[14:], list(_ema(closes, 26))
        macd = [a-b for a, b in zip(fast, slow, strict=True)]
        fields["macd"] = macd[-1] / close
        fields["macd_histogram"] = (macd[-1] - list(_ema(macd, 9))[-1]) / close
    for length in (50, 200):
        if n >= length:
            fields[f"sma_{length}"] = close / fmean(closes[-length:]) - 1
    if n < 21:
        return
    prior = bars[-21:-1]
    fields["gap_frequency"] = sum(abs(float(b[3]) / float(a[4]) - 1) >= .02
                                  for a, b in zip(prior, bars[-20:])) / 20
    lows = [float(b[1]) for b in prior]
    support, resistance = min(lows), max(float(b[2]) for b in prior)
    fields["support_distance"] = close / support - 1
    fields["resistance_distance"] = close / resistance - 1
    atr = fields["atr"] * close
    fields["support_strength"] = sum(low <= support + .5 * atr for low in lows) / 20
    fields["breakout_quality"] = (close - resistance) / atr if atr else 0.

    # Roll spread from lag-one price-change covariance. A nonnegative estimate
    # cannot identify a spread. An observed same-day quote overrides this proxy.
    changes = [a-b for a, b in zip(closes[-20:], closes[-21:-1])]
    x, y = changes[:-1], changes[1:]
    mx, my = fmean(x), fmean(y)
    covariance = sum((a-mx)*(b-my) for a, b in zip(x, y)) / (len(x)-1)
    if covariance < 0:
        fields["spread_bps"] = 20_000 * sqrt(-covariance) / close

    if n >= 147:
        # Percentile of 20-session realized volatility vs the prior 126 windows.
        daily = [a/b-1 for a, b in zip(closes[-146:], closes[-147:-1])]
        variances = []
        for j in range(127):
            block = daily[j:j+20]
            mean = fmean(block)
            variances.append(sum((x-mean)**2 for x in block))
        current = variances[-1]
        fields["volatility_percentile"] = sum((x < current) + .5 * (x == current)
                                               for x in variances[:-1]) / 126


def _setup(bars, dates, i):
    """Compute indicators at i only. ATR and RSI use simple 14-session averages."""
    close = float(bars[i][4])
    recent = {dates[j]: float(bars[j][4]) / float(bars[j - 1][4]) - 1 for j in range(max(1, i - 19), i + 1)}
    fields = dict(regime="unknown", recent_returns=recent)
    if bars[i][5] and float(bars[i][5]) > 0:
        fields["volume"] = float(bars[i][5])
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
        if min(volumes[:-1]) > 0:
            fields["avg_dollar_volume"] = fmean(float(b[4]) * v
                                               for b, v in zip(bars[i-20:i], volumes[:-1]))
    if i >= 24:
        current = sum(float(b[4]) for b in bars[i - 19:i + 1])
        earlier = sum(float(b[4]) for b in bars[i - 24:i - 4])
        fields["ma_slope"] = current / earlier - 1
    _technical(fields, bars[max(0, i-219):i+1])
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
        daily_return = float(bar[4]) / float(daily[i-1][4]) - 1 if i else None
        sector = bar[6] if len(bar) > 6 and bar[6] else None
        profile.append((day, round(change * _SCALE) if change is not None else None,
                        round(daily_return * _SCALE) if i else None, sector))
        setup = None
        for row in by_date.get(day, ()):
            if i:
                row["return_1d"] = daily_return
            if sector:
                row["sector"] = sector
            if row.get("confirmed_entry"):
                if setup is None:
                    setup = _setup(daily, dates, i)
                row.update(setup)
                if row.get("confirmed_stop") is not None:
                    row["stop_fraction"] = _stop_fraction(row)
    return profile


class Market:
    """Equal-weight 20-session return and advancing share, by close date."""

    def __init__(self, context=None):
        self.context = context
        self._totals = defaultdict(lambda: [0, 0, 0])
        self._daily = defaultdict(lambda: [0, 0])
        self._sector = defaultdict(lambda: [0, 0])

    def add(self, profile, symbol=None):
        for item in profile:
            day, change = item[:2]
            daily, sector = item[2:] if len(item) > 2 else (None, None)
            totals = self._totals[day]
            if daily is not None:
                self._daily[day][0] += daily
                self._daily[day][1] += 1
            if change is not None:
                totals[0] += change
                totals[1] += int(change > 0)
                totals[2] += 1
                if self.context:
                    sector = self.context.sector(symbol, day) or sector
                if sector:
                    group = self._sector[day, sector]
                    group[0] += change
                    group[1] += 1

    def benchmark_returns(self):
        """Match SPY to the session calendar, falling back to the equal-weight universe."""
        previous = None
        returns = {}
        for day in sorted(self._totals):
            value = self.context.benchmark_return(day, previous) if self.context else None
            total, count = self._daily.get(day, (0, 0))
            if value is None and count >= 2:
                value = total / (count * _SCALE)
            returns[day] = value
            previous = day
        return returns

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
            for symbol, row in rows:
                if row.get("confirmed_entry"):
                    if self.context:
                        self.context.apply(symbol, day, row)
                    total, count = self._sector.get((day, row.get("sector")), (0, 0))
                    if count >= 2 and "momentum" in row:
                        row["sector_momentum"] = total / (count * _SCALE)
                        row["relative_sector"] = row["momentum"] - row["sector_momentum"]
                    strength = row.get("momentum", trend) - trend if regime != "unknown" else 0.
                    row.update(regime=regime, market_breadth=breadth, benchmark_trend=trend,
                               relative_strength=strength)
