"""One-year market strategy. Input rows are US equity sessions in ascending time."""
from itertools import dropwhile, groupby
from math import isfinite

STRATEGY = "dr1-weekly-52w-v3"
DAY = 86400
WEEKS = 52


def monday(stamp):
    day = int(stamp) // DAY
    return day - (day + 3) % 7  # Unix epoch was a Thursday.


def released_weeks(daily, now):
    """Yield each completed week's Saturday UTC release and last-session-dated OHLCV."""
    for week, rows in groupby(daily, key=lambda b: monday(b[0])):
        release = (week + 5) * DAY
        if release > now:
            break
        sessions = list(rows)
        if any(not all(isfinite(x) for x in b[1:]) or not
               (0 < b[1] <= min(b[3], b[4]) <= max(b[3], b[4]) <= b[2] and b[5] >= 0)
               for b in sessions):
            raise ValueError("Invalid weekly source candle")
        yield release, (sessions[-1][0], min(b[1] for b in sessions), max(b[2] for b in sessions),
                        sessions[0][3], sessions[-1][4], sum(b[5] for b in sessions))


def completed_weeks(daily, now):
    """Use the last 52 closed Monday–Friday weeks; each bar is dated at its last session."""
    start = (monday(now + 2 * DAY) - 7 * WEEKS) * DAY
    recent = dropwhile(lambda bar: bar[0] < start, daily)
    return [bar for _, bar in released_weeks(recent, now)]


def price_rows(bars):
    return [dict(time=t, low=str(lo), high=str(hi), open=str(op), close=str(cl))
            for t, lo, hi, op, cl, _ in bars]
