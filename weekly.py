"""One-year market strategy. Input rows are US equity sessions in ascending time."""
from itertools import groupby
from math import isfinite

STRATEGY = "dr1-weekly-52w-v1"
DAY = 86400
WEEKS = 52


def monday(stamp):
    day = int(stamp) // DAY
    return day - (day + 3) % 7  # Unix epoch was a Thursday.


def completed_weeks(daily, now):
    """Use the last 52 closed Monday–Friday weeks; each bar is dated at its last session."""
    # Friday's bar is eligible from Saturday UTC, consistent with daily feed finality.
    end = monday(now + 2 * DAY)
    start = end - 7 * WEEKS
    weekly = []
    for week, rows in groupby(daily, key=lambda b: monday(b[0])):
        if not start <= week < end:
            continue
        sessions = list(rows)
        if any(not all(isfinite(x) for x in b[1:]) or not
               (0 < b[1] <= min(b[3], b[4]) <= max(b[3], b[4]) <= b[2] and b[5] >= 0)
               for b in sessions):
            raise ValueError("Invalid weekly source candle")
        weekly.append((sessions[-1][0], min(b[1] for b in sessions), max(b[2] for b in sessions),
                       sessions[0][3], sessions[-1][4], sum(b[5] for b in sessions)))
    return weekly


def price_rows(bars):
    return [dict(time=t, low=str(lo), high=str(hi), open=str(op), close=str(cl))
            for t, lo, hi, op, cl, _ in bars]
