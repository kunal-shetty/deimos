"""
Agent observability: every turn, model call and tool call becomes an
OpenTelemetry span using the GenAI semantic conventions.

  invoke_agent deimos       one per user request
    chat <model>            each model call: gen_ai.request.model, gen_ai.usage.input_tokens,
                            gen_ai.usage.output_tokens, gen_ai.usage.cache_read.input_tokens,
                            gen_ai.response.finish_reasons
    execute_tool <name>     each tool call: gen_ai.tool.name, gen_ai.tool.call.id, outcome

Spans are written as OTLP JSON lines to .deimos/traces/<session>.jsonl and,
when OTEL_EXPORTER_OTLP_ENDPOINT (or OTEL_EXPORTER_OTLP_TRACES_ENDPOINT) is
set, posted to that collector over OTLP/HTTP JSON at the end of each turn,
so Jaeger, Grafana Tempo, Honeycomb, Langfuse, Phoenix and similar tools can
show them. `/trace` prints a timeline of the last turn in the terminal.

No OpenTelemetry SDK is needed: the payload is the standard OTLP JSON
encoding, built directly.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

TRACE_DIR = os.path.join(".deimos", "traces")
KEEP_FILES = 30
SERVICE_NAME = "deimos"


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_id: str | None
    start_ns: int
    kind: int = 1  # INTERNAL; CLIENT=3 for model calls
    end_ns: int | None = None
    attributes: dict = field(default_factory=dict)
    status: str = "UNSET"  # UNSET | OK | ERROR
    status_message: str = ""
    events: list = field(default_factory=list)

    def set(self, **attrs):
        for k, v in attrs.items():
            if v is not None:
                self.attributes[k.replace("__", ".")] = v

    def fail(self, message: str):
        self.status, self.status_message = "ERROR", message[:500]

    @property
    def duration_ms(self) -> float:
        return ((self.end_ns or time.time_ns()) - self.start_ns) / 1e6

    def to_otlp(self) -> dict:
        def value(v):
            if isinstance(v, bool):
                return {"boolValue": v}
            if isinstance(v, int):
                return {"intValue": str(v)}
            if isinstance(v, float):
                return {"doubleValue": v}
            if isinstance(v, (list, tuple)):
                return {"arrayValue": {"values": [value(x) for x in v]}}
            return {"stringValue": str(v)}

        out = {
            "traceId": self.trace_id, "spanId": self.span_id, "name": self.name, "kind": self.kind,
            "startTimeUnixNano": str(self.start_ns), "endTimeUnixNano": str(self.end_ns or time.time_ns()),
            "attributes": [{"key": k, "value": value(v)} for k, v in self.attributes.items()],
            "status": {"code": {"UNSET": 0, "OK": 1, "ERROR": 2}[self.status], "message": self.status_message},
        }
        if self.parent_id:
            out["parentSpanId"] = self.parent_id
        if self.events:
            out["events"] = [{"name": n, "timeUnixNano": str(t), "attributes": [
                {"key": k, "value": value(v)} for k, v in a.items()]} for n, t, a in self.events]
        return out


class Tracer:
    def __init__(self, cwd: str | None = None, enabled: bool = True, session_id: str | None = None):
        self.enabled = enabled
        self.root_dir = os.path.abspath(cwd or os.getcwd())
        self.session_id = session_id or time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._root: Span | None = None      # the current invoke_agent span
        self._pending: list[Span] = []      # finished spans not yet exported
        self.last_turn: list[Span] = []     # for /trace
        self._current_turn: list[Span] = []

    def _stack(self) -> list[Span]:
        if not hasattr(self._local, "stack"):
            self._local.stack = []
        return self._local.stack

    @contextmanager
    def span(self, name: str, kind: int = 1, **attrs):
        if not self.enabled:
            yield _NULL_SPAN
            return
        stack = self._stack()
        parent = stack[-1] if stack else self._root  # worker threads attach to the turn's root
        trace_id = parent.trace_id if parent else secrets.token_hex(16)
        span = Span(name, trace_id, secrets.token_hex(8), parent.span_id if parent else None, time.time_ns(), kind)
        span.set(**attrs)
        stack.append(span)
        is_root = name.startswith("invoke_agent")
        if is_root:
            self._root = span
            self._current_turn = []
        try:
            yield span
        except BaseException as e:
            span.fail(f"{type(e).__name__}: {e}")
            raise
        finally:
            span.end_ns = time.time_ns()
            if span.status == "UNSET" and not is_root:
                span.status = "OK"
            stack.pop()
            with self._lock:
                self._pending.append(span)
                self._current_turn.append(span)
            if is_root:
                self._root = None
                self.last_turn = sorted(self._current_turn, key=lambda s: s.start_ns)
                self.flush()

    # ── export ───────────────────────────────────────────────────────────────

    def _payload(self, spans: list[Span]) -> dict:
        try:
            from importlib.metadata import version
            ver = version("deimos")
        except Exception:
            ver = "dev"
        return {"resourceSpans": [{
            "resource": {"attributes": [
                {"key": "service.name", "value": {"stringValue": SERVICE_NAME}},
                {"key": "service.version", "value": {"stringValue": ver}},
                {"key": "deimos.session.id", "value": {"stringValue": self.session_id}},
            ]},
            "scopeSpans": [{"scope": {"name": "deimos.agent"}, "spans": [s.to_otlp() for s in spans]}],
        }]}

    @property
    def file(self) -> str:
        return os.path.join(self.root_dir, TRACE_DIR, f"{self.session_id}.jsonl")

    def flush(self):
        with self._lock:
            spans, self._pending = self._pending, []
        if not spans:
            return
        payload = self._payload(spans)
        try:
            os.makedirs(os.path.dirname(self.file), exist_ok=True)
            with open(self.file, "a", encoding="utf-8") as f:
                f.write(json.dumps(payload) + "\n")
            _prune(os.path.dirname(self.file))
        except OSError:
            pass
        endpoint = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or (
            os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").rstrip("/") + "/v1/traces"
            if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") else None)
        if endpoint:
            threading.Thread(target=_post, args=(endpoint, payload), daemon=True).start()


def _headers() -> dict:
    headers = {"Content-Type": "application/json"}
    for item in (os.getenv("OTEL_EXPORTER_OTLP_HEADERS") or "").split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            headers[k.strip()] = v.strip()
    return headers


def _post(endpoint: str, payload: dict):
    try:
        import requests
        requests.post(endpoint, json=payload, headers=_headers(), timeout=5)
    except Exception:
        pass


def _prune(folder: str):
    try:
        files = sorted((os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(".jsonl")),
                       key=os.path.getmtime)
        for old in files[:-KEEP_FILES]:
            os.remove(old)
    except OSError:
        pass


class _NullSpan:
    attributes: dict = {}

    def set(self, **attrs):
        pass

    def fail(self, message: str):
        pass


_NULL_SPAN = _NullSpan()


def timeline(spans: list[Span], width: int = 40) -> str:
    """A text timeline of one turn: offset, duration bar, span name and key attributes."""
    if not spans:
        return "No trace yet: run a request first."
    t0 = min(s.start_ns for s in spans)
    total = max((s.end_ns or s.start_ns) for s in spans) - t0 or 1
    depth = {}
    by_id = {s.span_id: s for s in spans}
    lines = []
    for s in spans:
        d = 0
        p = s.parent_id
        while p in by_id:
            d += 1
            p = by_id[p].parent_id
        depth[s.span_id] = d
        start = int((s.start_ns - t0) / total * width)
        length = max(1, int(((s.end_ns or s.start_ns) - s.start_ns) / total * width))
        bar = " " * start + "#" * min(length, width - start)
        a = s.attributes
        extra = []
        if "gen_ai.usage.input_tokens" in a:
            extra.append(f"in {a['gen_ai.usage.input_tokens']} out {a.get('gen_ai.usage.output_tokens', 0)}"
                         + (f" cached {a['gen_ai.usage.cache_read.input_tokens']}"
                            if a.get("gen_ai.usage.cache_read.input_tokens") else ""))
        if s.status == "ERROR":
            extra.append(f"ERROR {s.status_message[:40]}")
        elif a.get("deimos.tool.outcome") not in (None, "ok"):
            extra.append(str(a["deimos.tool.outcome"]))
        name = ("  " * d + s.name)[:34]
        lines.append(f"{(s.start_ns - t0) / 1e6:>8.0f}ms {s.duration_ms:>8.0f}ms |{bar:<{width}}| {name:<34} {'  '.join(extra)}")
    calls = [s for s in spans if s.name.startswith("chat ")]
    tools = [s for s in spans if s.name.startswith("execute_tool ")]
    tin = sum(int(s.attributes.get("gen_ai.usage.input_tokens", 0)) for s in calls)
    tout = sum(int(s.attributes.get("gen_ai.usage.output_tokens", 0)) for s in calls)
    lines.append(f"\n{len(calls)} model call(s), {len(tools)} tool call(s), {tin} input / {tout} output tokens, "
                 f"{total / 1e9:.1f}s total")
    return "\n".join(lines)
