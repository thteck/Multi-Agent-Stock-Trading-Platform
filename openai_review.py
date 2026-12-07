"""Read-only OpenAI review. Models classify evidence and select supporting facts.

Only locally rendered sentences may reach the dashboard. Neither the scanner
nor the replay consumes model output.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import hashlib
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import sqlite3
from threading import BoundedSemaphore
import time

from langfuse_trace import observe, workflow
from review_config import langfuse_settings, settings, tracing_enabled
from review_tools import call_tool, tool_schema
from review_trace import ReviewTrace


FRAMES = ("daily", "weekly")
STATES = ("Triggered", "No signal", "Data unavailable")
COMPARISONS = {
    "both": "Both bars triggered. They share DR1 rules and do not provide independent confirmation.",
    "neither": "Neither completed bar triggered. An absent signal gives no direction to sell.",
    "different": "Only one timeframe triggered. The other gives no direction to sell.",
    "incomplete": "Missing evidence prevents a comparison of the two signals.",
}
TIMING = {
    "daily": "The daily bar covers a later session than the weekly bar.",
    "weekly": "The weekly bar ends on a later session than the daily bar.",
    "same": "The bars end on the same date but span different periods.",
    "unknown": "A bar date is missing.",
}


class InvalidReview(ValueError):
    def __init__(self, code="format"):
        self.code = code
        super().__init__(code)


def _json(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _public(evidence):
    """Project only the scanner fields used by the reviewers. Exclude even the ticker."""
    def pick(source, fields):
        result = {k: source[k] for k in fields.split() if k in source}
        if any(v is not None and not isinstance(v, str) for v in result.values()):
            raise InvalidReview()
        return result

    data = {"decision": pick(evidence["decision"], "action reason available_date")}
    for frame in FRAMES:
        bar = evidence[frame]
        data[frame] = pick(bar, "strategy status bar_date available_date close current_week_status")
        data[frame]["signal"] = pick(bar.get("signal") or {},
                                     "confirmation support sweep_low entry entry_type stop target")
    return data


def _details(bar):
    facts = {}
    if bar.get("close"):
        facts["close"] = f"The bar closed at {bar['close']}."
    signal = bar["signal"]
    if signal:
        facts["sweep"] = (f"The sweep reached {signal['sweep_low']} against support "
                          f"at {signal['support']}.")
        facts["plan"] = (f"The paper plan uses a {signal['entry_type']} entry at "
                         f"{signal['entry']}, a stop at {signal['stop']} and a target at {signal['target']}.")
    return facts or {"none": ""}


def _specialist(frame, bar, answer):
    if answer[frame] != bar["status"]:
        raise InvalidReview("status")
    text = {
        "Triggered": f"DR1 confirmed {bar['signal'].get('confirmation')}.",
        "No signal": "DR1 recorded no confirmation on this bar.",
        "Data unavailable": "There is insufficient data to assess this timeframe.",
    }[bar["status"]]
    if bar.get("bar_date"):
        text += f" The bar ends on {bar['bar_date']}."
    if bar.get("available_date"):
        text += f" The result became available on {bar['available_date']}."
    return (text + " " + _details(bar)[answer[frame + "_detail"]]).strip()


def _reviewer(data, answer):
    a, b = (data[f]["status"] for f in FRAMES)
    comparison = ("incomplete" if "Data unavailable" in (a, b) else
                  "different" if a != b else "both" if a == "Triggered" else "neither")
    if answer["comparison"] != comparison:
        raise InvalidReview("agreement")
    x, y = (data[f].get("bar_date") for f in FRAMES)
    timing = "unknown" if not x or not y else "same" if x == y else "daily" if x > y else "weekly"
    if answer["later"] != timing:
        raise InvalidReview("status")
    sentences = [COMPARISONS[comparison], TIMING[timing]]
    if answer["lead"] == "timing":
        sentences.reverse()
    if data["weekly"].get("current_week_status") == "Waiting for close":
        sentences.append("The current weekly bar is still open.")
    sentences.append(data["decision"]["reason"])
    return " ".join(sentences)


def _post(key, body):
    # A fixed HTTPS host and no redirect following keep the key server-side.
    conn = HTTPSConnection("api.openai.com", timeout=25)
    status = None
    try:
        conn.request("POST", "/v1/responses", _json(body),
                     {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        response = conn.getresponse()
        status = response.status
        if status != 200:
            raise RuntimeError()
        result = json.loads(response.read(65536))
    except Exception:
        error = RuntimeError("OpenAI unavailable")
        error.http_status = status
        raise error from None
    finally:
        conn.close()
    if not isinstance(result, dict) or result.get("status") != "completed":
        raise InvalidReview()
    return result


def _output_item(result, kind):
    # Stateless reasoning items travel with the tool output into the next request.
    item, = (item for item in result["output"] if item["type"] != "reasoning")
    if item["type"] != kind:
        raise InvalidReview()
    return item


def _request(key, model, instructions, data, fields, role):
    schema = dict(type="object", additionalProperties=False, required=list(fields),
                  properties={k: dict(type="string", enum=list(v)) for k, v in fields.items()})
    history = [dict(role="user", content="Use your evidence tool to complete the review.")]
    body = dict(model=model, store=False, instructions=instructions, input=history,
                max_output_tokens=1024, tools=[tool_schema(role)], tool_choice="required",
                parallel_tool_calls=False, include=["reasoning.encrypted_content"])
    if model.startswith("gpt-6-luna"):
        body["reasoning"] = {"effort": "none"}
    usage = {"input_tokens": 0, "output_tokens": 0}

    def model_turn(output_type, observation):
        response = _post(key, body)
        for field in usage:
            count = response["usage"][field]
            if type(count) is not int or count < 0:
                raise InvalidReview()
            observation[field] = count
            usage[field] += count
        return response, _output_item(response, output_type)

    try:
        with observe("Request evidence tool", "generation", model=model) as request:
            lookup, call = model_turn("function_call", request)
        output = call_tool(role, call, data, caller_id=request.get("span_id"))
        body.update(input=[*history, *lookup["output"], output], tool_choice="none",
                    text={"format": dict(type="json_schema", name="review", strict=True, schema=schema)})
        with observe("Generate review answer", "generation", model=model) as answer:
            _, message = model_turn("message", answer)
        with observe("Decode model answer", "chain"):
            content, = message["content"]
            if content["type"] != "output_text":
                raise InvalidReview()
            return json.loads(content["text"]), usage
    except (KeyError, ValueError, TypeError):
        raise InvalidReview() from None


_ANALYSE = ("Report each assigned timeframe's status on its last bar. Choose the most "
            "informative supporting detail for that finding. Prefer sweep to explain a trigger.")
_REVIEW = ("Compare original daily and weekly status. Return incomplete if either has unavailable "
           "data, else both, neither or different according to which triggered. Compare bar_date "
           "only for later, using unknown if either date is missing. Choose whether timing or "
           "comparison best explains the paper decision and should lead the explanation.")


def generate(evidence, key, model, mode="team"):
    """Run an uncached review with one evidence lookup and one answer per role."""
    if mode not in ("single", "team"):
        raise ValueError("Unknown review mode")
    trace = ReviewTrace(mode) if tracing_enabled() else None
    name = "DR1 strategy review" if mode == "team" else "DR1 single analyst review"

    def finish():
        if trace is None:
            return {"trace_status": "disabled"}
        try:
            return trace.finish(key)
        except Exception:
            return {"trace_status": "unavailable"}

    delivery = {}
    try:
        with workflow(name, config=langfuse_settings(), scope="dr1.review",
                      trace_id=trace.trace_id.removeprefix("trace_") if trace else None) as delivery:
            result = _generate(_public(evidence), key, model, mode, trace.step if trace else nullcontext)
    except Exception as error:
        error.trace_info = {**finish(), **delivery}
        raise
    result.update(finish(), **delivery)
    return result


def _generate(data, key, model, mode, step):
    start = time.monotonic()
    result = dict(status="ready", model=model, input_tokens=0, output_tokens=0)

    def ask(role, prompt, source, fields):
        answer, usage = _request(key, model, prompt, source, fields, role)
        with observe("Validate answer schema", "chain"):
            if (not isinstance(answer, dict) or answer.keys() != fields.keys()
                    or any(not isinstance(answer[k], str) or answer[k] not in v
                           for k, v in fields.items())):
                raise InvalidReview()
        for field in ("input_tokens", "output_tokens"):
            result[field] += usage[field]
        return answer

    fields = dict(comparison=COMPARISONS, later=TIMING, lead=("timing", "comparison"))
    for frame in FRAMES:
        assigned = {frame: STATES, frame + "_detail": _details(data[frame])}
        if mode == "team":
            role = frame.title() + " Analyst"
            with step(role), observe(role, "agent"):
                finding = ask(role, _ANALYSE, {frame: data[frame]}, assigned)
                with observe("Validate analyst finding", "chain"):
                    result[frame] = _specialist(frame, data[frame], finding)
        else:
            fields.update(assigned)
    role = "Strategy Reviewer" if mode == "team" else "Single Analyst"
    with step(role), observe(role, "agent"):
        if mode == "team":
            fields["analysts"] = ("supported", "unsupported")
            with observe("Collect analyst findings", "chain"):
                source = dict(data, analysts={f: result[f] for f in FRAMES})
            prompt = _REVIEW + " Check both analysts' claims against original evidence."
        else:
            source, prompt = data, _ANALYSE + " " + _REVIEW
        answer = ask(role, prompt, source, fields)
        with observe("Validate review decision", "chain"):
            if mode == "team" and answer["analysts"] != "supported":
                raise InvalidReview("status")
            if mode == "single":
                for frame in FRAMES:
                    result[frame] = _specialist(frame, data[frame], answer)
            result["reviewer"] = _reviewer(data, answer)
    result["elapsed_s"] = round(time.monotonic() - start, 3)
    return result


_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="review")
_slots = BoundedSemaphore(4)
CACHE = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache") / "dr1" / "review.sqlite3"
VERSION = "review-1"


def _run(cache, digest, stamp, data, key, model, mode):
    try:
        try:
            result = generate(data, key, model, mode)
        except Exception as error:
            result = dict(status="invalid" if isinstance(error, InvalidReview) else "unavailable",
                          **getattr(error, "trace_info", {}))
        with closing(sqlite3.connect(cache)) as db, db:
            db.execute("UPDATE reviews SET stamp=?, result=? WHERE digest=? AND stamp=?",
                       (time.time(), _json(result), digest, stamp))
    finally:
        _slots.release()


def explain(evidence, mode="team"):
    """Read a cached review or schedule one. A failed request cools down for one hour."""
    try:
        key, model = settings()
        if not key:
            return {"status": "disabled"}
        data = _public(evidence)
        # Give the fictional demo its own trace while preserving paid watchlist caches.
        version = VERSION + "-demo" if evidence.get("symbol") == "DEMO" else VERSION
        digest = hashlib.sha256(_json([version, model, mode, data]).encode()).hexdigest()
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(CACHE, timeout=1)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS reviews (digest TEXT PRIMARY KEY, stamp REAL, result TEXT)")
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = db.execute("SELECT stamp,result FROM reviews WHERE digest=?", (digest,)).fetchone()
            if row:
                result = json.loads(row[1])
                # Pending leases expire after 10 minutes in case a process stopped.
                if result["status"] == "ready" or now - row[0] < (600 if result["status"] == "pending" else 3600):
                    return result
            if not _slots.acquire(blocking=False):
                return {"status": "busy"}
            try:
                pending = {"status": "pending"}
                db.execute("INSERT OR REPLACE INTO reviews VALUES (?,?,?)", (digest, now, _json(pending)))
                db.execute("DELETE FROM reviews WHERE digest IN "
                           "(SELECT digest FROM reviews ORDER BY stamp DESC LIMIT -1 OFFSET 2000)")
                db.commit()
                _pool.submit(_run, CACHE, digest, now, data, key, model, mode)
            except Exception:
                _slots.release()
                raise
            return pending
    except Exception:
        # Fail closed if persistence, configuration or evidence is unavailable.
        return {"status": "unavailable"}
