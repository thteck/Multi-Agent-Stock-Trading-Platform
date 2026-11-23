"""Latest available regular-session S&P 500 minute closes, cached across requests."""
from datetime import datetime, timezone
import json
import math
import threading
import time

from market_scan import read_url

_lock = threading.Lock()
_series = []
_retry_at = 0
_failed = False


def session_points(payload, now):
    data = payload["chart"]["result"][0]
    if data["meta"]["symbol"] != "^GSPC":
        raise ValueError("Unexpected benchmark")
    points = [(t, v) for t, v in zip(data["timestamp"], data["indicators"]["quote"][0]["close"], strict=True)
              if t % 60 == 0 and t + 60 <= now and v is not None and math.isfinite(v) and v > 0]
    if not points:
        raise ValueError("No completed benchmark bars")
    points.sort()
    return [(t,v) for t,v in points if t // 86400 == points[-1][0] // 86400]


def benchmark_chart():
    global _series, _retry_at, _failed
    with _lock:
        if time.monotonic() >= _retry_at:
            try:
                raw = read_url("https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?interval=1m&range=5d&includePrePost=false")
                _series = session_points(json.loads(raw), time.time())
                _failed = False
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                _failed = True
            _retry_at = time.monotonic() + 60
        series, failed = _series, _failed
    if not series:
        return "<h2>S&amp;P 500 index</h2><p>Index data unavailable. Retrying on refresh.</p>"
    values = [v for _,v in series]
    low, high = min(values), max(values)
    first, last = series[0][0], series[-1][0]
    points = []
    for t,v in series:
        x = 600*(t-first)/max(1,last-first)
        y = 60 if high == low else 115-110*(v-low)/(high-low)
        points.append(f"{x:.2f},{y:.2f}")
    start = datetime.fromtimestamp(first, timezone.utc).strftime("%Y-%m-%d · %H:%M UTC")
    end = datetime.fromtimestamp(last+60, timezone.utc).strftime("%H:%M UTC")
    status = " · cached, feed unavailable" if failed else ""
    return f"""<h2>S&amp;P 500 index</h2><b>{values[-1]:,.2f} points</b>
    <svg class="chart" viewBox="0 0 600 120" preserveAspectRatio="none" role="img" aria-label="S&amp;P 500 minute closes">
    <path d="M0 115H600 M0 60H600 M0 5H600" stroke="#e5ecee" fill="none"/>
    <polyline points="{' '.join(points)}" stroke="#168268" stroke-width="2" vector-effect="non-scaling-stroke" fill="none"/></svg>
    <div class="range"><span>{start}</span><span>{end}{status}</span></div>"""
