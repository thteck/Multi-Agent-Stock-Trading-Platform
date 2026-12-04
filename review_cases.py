"""Fictional, reproducible daily and weekly strategy examples."""
from datetime import date, timedelta

from signal_selection import RULES
from strategy_review import compare


def stamp(day):
    return (day - date(1970, 1, 1)).days * 86400


def _scenario(candles):
    day = date(2025, 3, 3)
    bars = []
    for o, h, l, c in candles:
        if day.weekday() == 5:
            day += timedelta(days=2)
        bars.append((stamp(day), l, h, o, c, 1000))
        day += timedelta(days=1)
    return compare("DEMO", bars, stamp(day), selection=RULES)


def demo():
    from dashboard import FIXTURE
    # One completed trade and a fresh daily setup midweek.
    return _scenario([(104, 105, 103, 104)] * 40 + FIXTURE + FIXTURE[:7])


def cases():
    from dashboard import FIXTURE
    yield "midweek", demo()
    yield "short-history", _scenario(FIXTURE[:7])
    weekly = []
    for candle in FIXTURE[:7]:
        opening = candle[0]
        weekly.extend([(opening,) * 4] * 4 + [candle])
    yield "weekly-close", _scenario(weekly)
    yield "quiet", _scenario([(104, 105, 103, 104)] * 40)
