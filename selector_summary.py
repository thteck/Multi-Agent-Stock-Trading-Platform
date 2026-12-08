"""Short, read-only descriptions of saved selector decisions."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Lock
from time import monotonic

from openai_review import _output_item, _post
from review_config import settings


_STATES = {
    "deferred": "deferred",
    "selected": "selected in shadow mode",
    "submitted": "submitted to the paper broker",
    "skipped": "skipped",
    "removed": "removed",
}
# Only these selector-authored reasons can leave the dashboard. Snapshots from
# other versions may contain free-form text or broker errors; keep those local.
_REASONS = frozenset("""
Waiting for a fresh scan.
Waiting for selection.
Waiting for the monitor to complete screening.
Waiting for a current, screened DR1 confirmation.
Waiting: five-symbol portfolio limit reached.
Waiting: this symbol already has a position or open order.
Waiting: an existing uncapped buy prevents reliable cash sizing.
Waiting: insufficient cash or risk capacity for one share.
One-pass submission limit reached.
Invalid entry price.
Price is more than 2% above this entry.
A newer completed candle superseded this setup.
Confirmation session could not be verified.
Fresh regular-session quote unavailable.
Current price is outside the protective stop and target.
Current price is below the pullback entry range.
A resting buy stop must be above the current price.
Account or broker checks incomplete. Selection paused.
Already submitted to Alpaca for this setup.
A higher-ranked plan was chosen for this ticker.
Asset is not an active tradable US equity.
Price recheck returned an older quote.
Entry prices moved. Waiting for a fresh ranking.
Closest eligible entry for an available slot. Shadow only.
Paper submission paused pending broker reconciliation.
Closest eligible entry for an available slot. Paper order submitted.
Order rejected or already recorded at Alpaca.
Selection incomplete. Check broker and price feed availability.
Skipped: requires DR1 confirmation, 2R and 20-session average dollar volume of $10m.
Skipped: unsupported entry type.
Skipped: invalid entry range or less than 2R before resistance.
Skipped: a long entry needs a positive stop below entry.
""".strip().splitlines())

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="selector-summary")
_lock = Lock()
_cache = OrderedDict()
_CACHE_LIMIT = 128
_MAX_PENDING = 4
_RETRY_SECONDS = 300


def fallback(plan):
    """Immediately available local description, including for older snapshots."""
    frame = plan.get("frame")
    subject = f"{frame.title()} plan" if frame in ("daily", "weekly") else "Plan"
    state = _STATES.get(plan.get("state"), "under review")
    reason = " ".join(str(plan.get("detail") or "").split()).removeprefix("Waiting: ")
    if len(reason) > 160:
        reason = reason[:157].rsplit(" ", 1)[0] + "…"
    return f"{subject} {state}. {reason[:1].upper()}{reason[1:]}".strip()


def _generate(key, model, frame, decision, reason):
    body = dict(model=model, store=False, max_output_tokens=256,
                instructions="Summarize this saved selector decision in one plain-English sentence of at most "
                             "25 words. Explain the timeframe, decision and reason using only the supplied "
                             "facts. Mention an order or execution mode only if the input explicitly names it. "
                             "Omit advice, predictions and markup.",
                input=json.dumps(dict(timeframe=frame, decision=decision, reason=reason)))
    if model.startswith("gpt-6-luna"):
        body["reasoning"] = {"effort": "none"}
    try:
        message = _output_item(_post(key, body), "message")
        part, = message["content"]
        if part["type"] != "output_text":
            return None
        text = " ".join(part["text"].split())
        facts = (decision + " " + reason).lower()
        if any(term in text.lower() and term not in facts for term in ("shadow", "paper", "live trading")):
            return None
        if text and len(text) <= 200 and len(text.split()) <= 30 and not any(c in text for c in "<>"):
            return text
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def summary_status(plan):
    """Return (summary, pending), scheduling one request per distinct set of facts."""
    local = fallback(plan)
    frame, reason = plan.get("frame"), plan.get("detail")
    state = _STATES.get(plan.get("state"))
    if frame not in ("daily", "weekly") or not state or reason not in _REASONS:
        return local, False
    key, model = settings()
    if not key:
        return local, False
    identity = (model, frame, state, reason)
    with _lock:
        if identity in _cache:
            future, started = _cache[identity]
            _cache.move_to_end(identity)
            if not future.done():
                return local, True
            text = future.result()
            if text or monotonic() - started < _RETRY_SECONDS:
                return text or local, False
            del _cache[identity]
        if sum(not future.done() for future, _ in _cache.values()) >= _MAX_PENDING:
            return local, True
        if len(_cache) >= _CACHE_LIMIT:
            oldest_done = next(k for k, (future, _) in _cache.items() if future.done())
            del _cache[oldest_done]
        _cache[identity] = (_pool.submit(_generate, key, *identity), monotonic())
        return local, True
