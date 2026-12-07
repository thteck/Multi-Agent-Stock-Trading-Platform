"""Capture runtime agent and tool observations as metadata-only OTLP/HTTP JSON.

https://langfuse.com/integrations/native/opentelemetry
"""
from base64 import b64encode
from collections import defaultdict
from contextlib import closing, contextmanager
from contextvars import ContextVar, copy_context
from http.client import HTTPSConnection
import json
import logging
import re
from threading import Condition, Lock, Thread
from time import perf_counter_ns, time_ns
from urllib.parse import urlsplit
from uuid import uuid4

from review_config import langfuse_settings


_current = ContextVar("dr1_langfuse_parent", default=None)
_configured = object()
_disabled = object()


def _attr(key, value):
    kind = "intValue" if isinstance(value, int) else "stringValue"
    return {"key": key, "value": {kind: str(value)}}


class _Trace:
    def __init__(self, name, trace_id):
        self.name = name
        self.id = trace_id or uuid4().hex
        self.offset = time_ns() - perf_counter_ns()
        self.spans = []
        self.tool_calls = defaultdict(list)
        self.lock = Lock()

    def start(self, name, kind, parent=None, caller_id=None):
        span = dict(traceId=self.id, spanId=uuid4().hex[-16:], name=name, kind=1,
                    startTimeUnixNano=str(self.offset + perf_counter_ns()),
                    attributes=[_attr("langfuse.trace.name", self.name),
                                _attr("langfuse.observation.type", kind)])
        if parent is not None:
            span["parentSpanId"] = parent
        with self.lock:
            self.spans.append(span)
            if kind == "tool":
                call_id = span["spanId"]
                span["attributes"].append(_attr("gen_ai.tool.call.id", call_id))
                self.tool_calls[caller_id or parent].append({
                    "id": call_id, "type": "function",
                    "function": {"name": name, "arguments": "{}"},
                })
        return span

    def end(self, span, failed):
        span["endTimeUnixNano"] = str(self.offset + perf_counter_ns())
        span["status"] = {"code": 2, "message": "Step failed."} if failed else {"code": 1}

    def export_spans(self):
        # Langfuse indexes calls from caller output. A requesting generation can
        # already have ended when its validated tool begins execution.
        for span in self.spans:
            calls = self.tool_calls.pop(span["spanId"], None)
            if calls:
                output = json.dumps({"tool_calls": calls}, separators=(",", ":"))
                span["attributes"].append(_attr("langfuse.observation.output", output))
        return self.spans


@contextmanager
def observe(name, kind="tool", *, model=None, plan_id=None, reason=None, caller_id=None):
    """Observe actual execution. Labels and outcomes come from application code."""
    current = _current.get()
    fields = {}
    if current is None or current is _disabled:
        yield fields
        return
    trace, parent = current
    span = trace.start(name, kind, parent, caller_id)
    fields["span_id"] = span["spanId"]
    token = _current.set((trace, span["spanId"]))
    try:
        yield fields
    except BaseException:
        fields["failed"] = True
        raise
    finally:
        _current.reset(token)
        trace.end(span, fields.get("failed", False))
        attrs = span["attributes"]
        if isinstance(plan_id, str) and re.fullmatch("[a-f0-9]{16}", plan_id):
            attrs.append(_attr("langfuse.observation.metadata.plan_id", plan_id))
        for key, value in (("reason", reason), ("outcome", fields.get("outcome"))):
            if isinstance(value, str):
                attrs.append(_attr("langfuse.observation.metadata." + key, value))
        if kind == "generation":
            if model:
                attrs.append(_attr("gen_ai.request.model", model))
            for key in ("input_tokens", "output_tokens"):
                count = fields.get(key)
                if type(count) is int and count >= 0:
                    attrs.append(_attr("gen_ai.usage." + key, count))


def call_tool(name, fn, /, *args, **kwargs):
    with observe(name):
        return fn(*args, **kwargs)


def with_context(fn):
    """Capture the submitting thread's parent; each parallel invocation gets its own copy."""
    context = copy_context()

    def run(*args, **kwargs):
        return context.copy().run(fn, *args, **kwargs)
    return run


@contextmanager
def workflow(name, *, config=_configured, scope="dr1.workflow", trace_id=None, background=False,
             independent=False):
    """Export once at the outer boundary, even on failure, without retrying application work."""
    delivery = {}
    if _current.get() is not None and not independent:
        yield delivery
        return
    if config is _configured:
        config = langfuse_settings()
    if not config:
        token = _current.set(_disabled)
        try:
            yield delivery
        finally:
            _current.reset(token)
        return

    trace = _Trace(name, trace_id)
    root = trace.start(name, "chain")
    token = _current.set((trace, root["spanId"]))
    failed = False
    try:
        yield delivery
    except BaseException:
        failed = True
        raise
    finally:
        _current.reset(token)
        trace.end(root, failed)
        if failed or len(trace.spans) > 1:
            try:
                spans = trace.export_spans()
                if background:
                    _background.submit(config, scope, spans)
                else:
                    delivery.update(_deliver(config, scope, spans))
            except Exception:
                delivery["langfuse_status"] = "unavailable"


def _deliver(config, scope, spans):
    """Keep individual requests bounded. A partial delivery cannot report success."""
    for offset in range(0, len(spans), 512):
        result = _send(config, scope, spans[0]["traceId"], spans[offset:offset + 512])
        if result.get("langfuse_status") != "accepted":
            break
    return result


class _BackgroundExport:
    """Coalesce completed market scans while the next batch is already scanning."""
    def __init__(self):
        self.changed = Condition()
        self.pending = []
        self.running = False

    def submit(self, config, scope, spans):
        with self.changed:
            self.changed.wait_for(lambda: len(self.pending) < 64)
            self.pending.append((config, scope, spans))
            if not self.running:
                try:
                    Thread(target=self._drain, name="langfuse-export", daemon=False).start()
                except RuntimeError:
                    self.pending.pop()
                    raise
                self.running = True

    def _drain(self):
        while True:
            with self.changed:
                if not self.pending:
                    self.running = False
                    return
                pending, self.pending = self.pending, []
                self.changed.notify_all()
            batches = {}
            for config, scope, spans in pending:
                batches.setdefault((config, scope), []).extend(spans)
            for (config, scope), spans in batches.items():
                try:
                    if _deliver(config, scope, spans).get("langfuse_status") == "accepted":
                        continue
                except Exception:
                    pass
                logging.getLogger(__name__).warning("Langfuse scan trace delivery unavailable.")


_background = _BackgroundExport()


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
