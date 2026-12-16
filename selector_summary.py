"""Short, read-only setup descriptions for DR1 watchlist members."""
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
_FRAMES = ("daily", "weekly", "daily and weekly")
_FORMATIONS = ("Bullish Pin", "Mark Up", "Bullish Ice Cream", "Bullish Force Strike")
_ENTRY_TYPES = ("breakout", "pullback")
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
Waiting: insufficient cash or buying power for the full position.
Skipped: one share exceeds the risk budget.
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
Skipped: invalid entry range or target inconsistent with 2R and resistance.
Skipped: a long entry needs a positive stop below entry.
""".strip().splitlines())

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="selector-summary")
_lock = Lock()
_cache = OrderedDict()
_CACHE_LIMIT = 128
_MAX_PENDING = 4
_RETRY_SECONDS = 300


def setup_description(plan):
    """Use only known DR1 vocabulary when describing evidence outside the dashboard."""
    frame = plan.get("frame")
    timeframe = frame + " " if frame in _FRAMES else ""
    evidence = plan.get("evidence")
    if not isinstance(evidence, dict):
        evidence = {}
    formation = evidence.get("confirmation")
    entry = evidence.get("entry_type")
    if formation in _FORMATIONS:
        reclaim = f"A {formation} formation reclaimed support on the {timeframe}chart"
        return reclaim + (f", with a planned {entry} entry." if entry in _ENTRY_TYPES else ".")
    if entry in _ENTRY_TYPES:
        return f"The saved {timeframe}DR1 setup calls for a {entry} entry."
    subject = "watchlists track" if frame == "daily and weekly" else "watchlist tracks"
    rule = f"The {timeframe}DR1 {subject} a sweep below support followed by a bullish close back above it."
    return rule if "bar" in plan else rule + " The confirming candle is unavailable locally."


def fallback(plan):
    """Show the setup immediately, with the local selector decision when available."""
    setup = setup_description(plan)
    if not plan.get("state"):
        return setup
    state = _STATES.get(plan.get("state"), "under review")
    reason = " ".join(str(plan.get("detail") or "").split()).removeprefix("Waiting: ")
    if len(reason) > 160:
        reason = reason[:157].rsplit(" ", 1)[0] + "…"
    return f"{setup} The plan is {state}. {reason[:1].upper()}{reason[1:]}".strip()


def _generate(key, model, facts_json):
    body = dict(model=model, store=False, max_output_tokens=256,
                instructions="Describe the watchlisted DR1 setup and timeframe in at most 25 words. "
                             "Use the supplied formation and planned entry type when available. "
                             "If only the watchlist rule is known, describe what it tracks and say the "
                             "confirming candle is unavailable locally. Include a selector decision, reason "
                             "or order only when supplied. Use only the supplied facts. "
                             "Omit advice, predictions and markup.",
                input=facts_json)
    if model.startswith("gpt-6-luna"):
        body["reasoning"] = {"effort": "none"}
    try:
        message = _output_item(_post(key, body), "message")
        part, = message["content"]
        if part["type"] != "output_text":
            return None
        text = " ".join(part["text"].split())
        wording, supplied = text.lower(), facts_json.lower()
        setup_terms = ("support", "sweep", "reclaim", *_FORMATIONS, *_ENTRY_TYPES)
        if not any(term.lower() in wording and term.lower() in supplied for term in setup_terms):
            return None
        specific_terms = (*_FORMATIONS, *_ENTRY_TYPES, "shadow", "paper", "live trading", "submitted", "filled")
        if any(term.lower() in wording and term.lower() not in supplied for term in specific_terms):
            return None
        if text and len(text) <= 200 and len(text.split()) <= 30 and not any(c in text for c in "<>"):
            return text
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def summary_status(plan):
    """Return (summary, pending), scheduling one request per distinct set of facts."""
    local = fallback(plan)
    # Keep a reservation distinct from a filled position in the displayed decision.
    risk = plan.get("risk")
    if isinstance(risk, dict) and risk.get("code") == "slots_reserved":
        return local, False
    frame = plan.get("frame")
    if frame not in _FRAMES:
        return local, False
    key, model = settings()
    if not key:
        return local, False
    facts = dict(timeframe=frame, setup=setup_description(plan))
    state, reason = _STATES.get(plan.get("state")), plan.get("detail")
    if state:
        facts["decision"] = state
    if isinstance(reason, str) and reason in _REASONS:
        facts["reason"] = reason
    identity = (model, json.dumps(facts))
    with _lock:
        if identity in _cache:
            future, started = _cache[identity]
            _cache.move_to_end(identity)
            if not future.done():
                return local, True
            text = future.result()
            if text or monotonic() < started + _RETRY_SECONDS:
                return text or local, False
            del _cache[identity]
        if sum(not future.done() for future, _ in _cache.values()) >= _MAX_PENDING:
            return local, True
        if len(_cache) >= _CACHE_LIMIT:
            oldest_done = next(k for k, (future, _) in _cache.items() if future.done())
            del _cache[oldest_done]
        _cache[identity] = (_pool.submit(_generate, key, *identity), monotonic())
        return local, True
