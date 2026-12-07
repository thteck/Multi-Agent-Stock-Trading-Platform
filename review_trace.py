"""Record role timing and generic errors for the review exporters.

Wire format follows the OpenAI Agents SDK BackendSpanExporter and SpanImpl:
https://openai.github.io/openai-agents-python/ref/tracing/processors/
https://openai.github.io/openai-agents-python/ref/tracing/spans/
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from http.client import HTTPSConnection
import json
from uuid import uuid4

from review_tools import ROLE_TOOLS


_ROLES = {"team": ("Daily Analyst", "Weekly Analyst", "Strategy Reviewer"),
          "single": ("Single Analyst",)}


def _now():
    return datetime.now(timezone.utc).isoformat()


class ReviewTrace:
    """One review per instance. No global span context across workers."""

    def __init__(self, mode):
        self._roles = _ROLES[mode]
        self.trace_id = "trace_" + uuid4().hex
        self._data = [dict(object="trace", id=self.trace_id, group_id=None, metadata=None,
                           workflow_name="DR1 strategy review" if mode == "team"
                           else "DR1 single analyst review")]
        self._status = None
        self._usage = {}

    @contextmanager
    def step(self, name):
        if name not in self._roles or self._status is not None:
            raise ValueError("Invalid trace step")
        span = dict(object="trace.span", id="span_" + uuid4().hex[:24], trace_id=self.trace_id,
                    parent_id=None, started_at=_now(), error=None,
                    span_data=dict(type="agent", name=name, handoffs=[],
                                   tools=[ROLE_TOOLS[name][0]], output_type=None))
        try:
            # Keep token counts separate from the OpenAI trace payload.
            self._usage[span["id"]] = {}
            yield self._usage[span["id"]]
        except BaseException:
            # Exceptions can include request content or credentials. Never serialize them.
            span["error"] = {"message": "Agent step failed.", "data": None}
            raise
        finally:
            span["ended_at"] = _now()
            self._data.append(span)

    def export_langfuse(self, config, model):
        from langfuse_trace import export
        return export(config, model, self._data, self._usage)

    def finish(self, key):
        """Submit one batch, without retries or redirects. Never fail the review."""
        if self._status is None:
            self._status = "unavailable"
            if key and len(self._data) > 1:
                try:
                    with closing(HTTPSConnection("api.openai.com", timeout=5)) as conn:
                        conn.request("POST", "/v1/traces/ingest", json.dumps({"data": self._data}),
                                     {"Content-Type": "application/json", "OpenAI-Beta": "traces=v1",
                                      "Authorization": "Bearer " + key})
                        with closing(conn.getresponse()) as response:
                            if 200 <= response.status < 300:
                                self._status = "accepted"
                except Exception:
                    # The caller sees delivery status only, never transport error details.
                    pass
        return dict(trace_status=self._status, trace_id=self.trace_id)
