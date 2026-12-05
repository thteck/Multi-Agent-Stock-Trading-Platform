"""Send a review as one metadata-only OTLP/HTTP JSON batch.

https://langfuse.com/integrations/native/opentelemetry
"""
from base64 import b64encode
from contextlib import closing
from datetime import datetime
from http.client import HTTPSConnection
import json
from urllib.parse import urlsplit
from uuid import uuid4


def _nanos(stamp):
    time = datetime.fromisoformat(stamp)
    return str(int(time.timestamp()) * 10**9 + time.microsecond * 1000)


def _attr(key, value):
    kind = "intValue" if isinstance(value, int) else "stringValue"
    return {"key": key, "value": {kind: str(value)}}


def export(config, model, data, usage):
    """No redirects or retries. The caller isolates failures from the review."""
    run, *steps = data
    if not steps:
        return {"langfuse_status": "unavailable"}
    trace_id = run["id"].removeprefix("trace_")
    workflow = run["workflow_name"]

    def span(name, kind, start, end, failed):
        return dict(traceId=trace_id, spanId=uuid4().hex[-16:], name=name, kind=1,
                    startTimeUnixNano=_nanos(start), endTimeUnixNano=_nanos(end),
                    status={"code": 2, "message": "Agent step failed."} if failed else {"code": 1},
                    attributes=[_attr("langfuse.trace.name", workflow),
                                _attr("langfuse.observation.type", kind)])

    root = span(workflow, "agent", steps[0]["started_at"], steps[-1]["ended_at"],
                any(s["error"] for s in steps))
    spans = [root]
    for step in steps:
        child = span(step["span_data"]["name"], "generation",
                     step["started_at"], step["ended_at"], step["error"])
        child["parentSpanId"] = root["spanId"]
        child["attributes"].append(_attr("gen_ai.request.model", model))
        for field, count in usage[step["id"]].items():
            child["attributes"].append(_attr("gen_ai.usage." + field, count))
        spans.append(child)

    return _send(config, "dr1.review", trace_id, spans)


def export_selector(config, mode, start, end, decisions):
    """Fixed labels and opaque references only. No tickers, quotes or broker messages."""
    trace_id = uuid4().hex
    name = "DR1 trade selector · " + mode

    def span(label, kind, begin):
        return dict(traceId=trace_id, spanId=uuid4().hex[-16:], name=label, kind=1,
                    startTimeUnixNano=str(int(begin * 10**9)), endTimeUnixNano=str(int(end * 10**9)),
                    attributes=[_attr("langfuse.trace.name", name),
                                _attr("langfuse.observation.type", kind)])

    root = span(name, "agent", start)
    spans = [root]
    for ref, frame, state, reason in decisions:
        child = span(frame.title() + " · " + state, "event", end)
        child["parentSpanId"] = root["spanId"]
        child["attributes"].extend([_attr("langfuse.observation.metadata.plan_id", ref),
                                    _attr("langfuse.observation.metadata.reason", reason)])
        spans.append(child)
    return _send(config, "dr1.selector", trace_id, spans)


def _send(config, scope, trace_id, spans):
    origin, public, secret = config
    host = urlsplit(origin).netloc.lower()
    batch = {"resourceSpans": [{"scopeSpans": [{"scope": {"name": scope}, "spans": spans}]}]}
    auth = b64encode(f"{public}:{secret}".encode()).decode("ascii")
    with closing(HTTPSConnection(host, timeout=5)) as conn:
        conn.request("POST", "/api/public/otel/v1/traces", json.dumps(batch),
                     {"Content-Type": "application/json", "Authorization": "Basic " + auth,
                      "x-langfuse-ingestion-version": "4"})
        with closing(conn.getresponse()) as response:
            if 200 <= response.status < 300:
                result = json.loads(response.read(65536) or b"{}")
                if not int(result.get("partialSuccess", {}).get("rejectedSpans", 0)):
                    return dict(langfuse_status="accepted", langfuse_trace_id=trace_id,
                                langfuse_host=host)
    return {"langfuse_status": "unavailable"}
