# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
OpenTelemetry traces of runs, sent to any OTLP collector (Jaeger, Grafana Tempo, Honeycomb, Datadog, ...).

With `[telemetry]` in modulus.toml, each run is a trace: a span for the run, one for each node it ran (nested as
the flow nests them), one for each model call (tokens and cost as OpenTelemetry's gen_ai attributes) and one
for each tool call. Spans are built live from the same progress events the chat shows, so their times are
real, and sent when the run ends, on a background thread. They go as OTLP over HTTP in JSON, which needs only
the standard library, so there's no dependency to install.

Prompts, answers and tool arguments aren't sent unless `content = true`: a trace is for timing, cost and
errors, and the collector may be someone else's service.
"""

import json
import os
import secrets
import sys
import threading
import time
import urllib.request
from typing import Any

DEFAULT_ENDPOINT = "http://localhost:4318"
CONTENT_CHARS = 2000
TIMEOUT = 10
# Span kinds in OTLP: internal for nodes and tools, client for a call to a model's API
INTERNAL, CLIENT = 1, 3
# Status codes: unset, ok, error
OK, ERROR = 1, 2


def settings(table: dict[str, Any] | None, vars: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The [telemetry] settings in force, or None when it's off: endpoint, headers, service_name, content."""
    if not table or table.get("enabled") is False:
        return None
    from modulus.core.nodes import resolve_references

    endpoint = resolve_references(table.get("endpoint"), vars or {}) or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") \
        or DEFAULT_ENDPOINT
    headers = {str(k): str(resolve_references(v, vars or {})) for k, v in (table.get("headers") or {}).items()}
    return {"endpoint": str(endpoint).rstrip("/"), "headers": headers,
            "service_name": str(table.get("service_name") or "modulus"), "content": bool(table.get("content"))}


def check(table: Any) -> list[str]:
    """Problems with a [telemetry] table, for modulus verify."""
    if not isinstance(table, dict):
        return ["[telemetry] should be a table, like endpoint = \"http://localhost:4318\""]
    problems = []
    known = {"enabled", "endpoint", "headers", "service_name", "content"}
    problems += [f"[telemetry] has '{k}', which isn't a setting ({', '.join(sorted(known))})" for k in table
                 if k not in known]
    if "endpoint" in table and not str(table["endpoint"]).startswith(("http://", "https://", "@var:", "@env:")):
        problems.append("[telemetry] endpoint should be an http:// or https:// URL (the collector's OTLP/HTTP port, "
                        "usually 4318)")
    if "headers" in table and not isinstance(table["headers"], dict):
        problems.append("[telemetry] headers should be a table, like headers = { x-api-key = \"@env:KEY\" }")
    return problems


def _id(size: int) -> str:
    return secrets.token_hex(size)


def _now() -> int:
    return time.time_ns()


def _value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)}


class RunTrace:
    """The spans of one run, built from its progress events (on_event) and sent when it ends (finish)."""

    def __init__(self, config: dict[str, Any], flow: str, run_id: str, text: str, session_id: str | None):
        self.config = config
        self.trace_id = _id(16)
        self.lock = threading.Lock()
        self.spans: list[dict[str, Any]] = []
        self.root = self._span(f"run {flow}", None, INTERNAL, {"modulus.flow": flow, "modulus.run.id": run_id,
                                                               **({"modulus.session.id": session_id} if session_id else {}),
                                                               **self._content("modulus.input", text)})
        # Open spans: nodes by (depth, step, agent, round, helper), and model and tool calls by the node they belong to
        self.steps: dict[tuple, dict[str, Any]] = {}
        self.turns: dict[tuple, dict[str, Any]] = {}
        self.tools: dict[tuple, list[dict[str, Any]]] = {}

    def _content(self, key: str, text: Any) -> dict[str, Any]:
        return {key: str(text)[:CONTENT_CHARS]} if self.config.get("content") and text not in (None, "") else {}

    def _span(self, name: str, parent: dict[str, Any] | None, kind: int, attributes: dict[str, Any]) -> dict[str, Any]:
        span = {"traceId": self.trace_id, "spanId": _id(8), "name": name, "kind": kind,
                "startTimeUnixNano": str(_now()), "attributes": dict(attributes), "status": {}}
        if parent is not None:
            span["parentSpanId"] = parent["spanId"]
        self.spans.append(span)
        return span

    @staticmethod
    def _end(span: dict[str, Any], error: str | None = None, **attributes: Any) -> None:
        if "endTimeUnixNano" in span:
            return
        span["endTimeUnixNano"] = str(_now())
        span["attributes"].update({k: v for k, v in attributes.items() if v is not None})
        span["status"] = {"code": ERROR, "message": error[:500]} if error else {"code": OK}

    def _node(self, event: dict[str, Any]) -> dict[str, Any]:
        """The open node span an agent's event belongs to: its own step's, else the deepest one, else the run."""
        mine = [s for key, s in self.steps.items() if key[1] == event.get("step") and key[2] == event.get("agent")
                and key[4] == event.get("helper")]
        if mine:
            return mine[-1]
        return list(self.steps.values())[-1] if self.steps else self.root

    def on_event(self, event: dict[str, Any]) -> None:
        try:
            with self.lock:
                self._on_event(event)
        except Exception:
            pass        # a trace is never worth failing a run over

    def _on_event(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        depth = int(event.get("depth") or 0)
        key = (depth, event.get("step"), event.get("agent"), event.get("round"), event.get("helper"))
        if kind == "step":
            parents = [s for k, s in self.steps.items() if k[0] == depth - 1]
            parent = parents[-1] if parents else self.root
            attributes = {"modulus.node": event.get("step") or "", "modulus.node.type": event.get("type") or "",
                          "modulus.round": event.get("round") or 1}
            if event.get("agent"):
                attributes["modulus.agent"] = event["agent"]
            self.steps[key] = self._span(f"node {event.get('step')}", parent, INTERNAL, attributes)
        elif kind == "step_done":
            span = self.steps.pop(key, None)
            if span is not None:
                self._end(span, event.get("error"), **{"modulus.cost_usd": event.get("cost"),
                                                       "modulus.route": event.get("route")})
        elif kind == "turn":
            parent = self._node(event)
            self.turns[key] = self._span("chat", parent, CLIENT, {"gen_ai.operation.name": "chat",
                                                                  "modulus.turn": event.get("turn") or 0})
        elif kind == "turn_done":
            span = self.turns.pop(key, None)
            if span is not None:
                self._end(span, None, **{
                    "gen_ai.request.model": event.get("model"),
                    "gen_ai.usage.input_tokens": event.get("input_tokens"),
                    "gen_ai.usage.output_tokens": event.get("output_tokens"),
                    "gen_ai.usage.cache_read_input_tokens": event.get("cached_input_tokens"),
                    "modulus.cost_usd": event.get("cost"),
                    **self._content("modulus.output", event.get("text"))})
                if span["attributes"].get("gen_ai.request.model"):
                    span["name"] = f"chat {span['attributes']['gen_ai.request.model']}"
        elif kind == "tool":
            span = self._span(f"execute_tool {event.get('name')}", self._node(event), INTERNAL, {
                "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": event.get("name") or "",
                **self._content("modulus.tool.purpose", event.get("purpose")),
                **self._content("modulus.tool.arguments", json.dumps(event.get("arguments"), default=str))})
            self.tools.setdefault(key + (event.get("name"),), []).append(span)
        elif kind == "tool_done":
            waiting = self.tools.get(key + (event.get("name"),))
            if waiting:
                span = waiting.pop(0)
                self._end(span, "the tool returned an error" if event.get("is_error") else None,
                          **self._content("modulus.tool.result", event.get("result")))

    def finish(self, error: str | None = None, cost: float | None = None) -> None:
        """End every open span (the run's last), and send them all on a background thread."""
        with self.lock:
            for span in reversed(self.spans):
                if span is not self.root:
                    self._end(span, None)
            self._end(self.root, error, **{"modulus.cost_usd": cost})
            body = {"resourceSpans": [{
                "resource": {"attributes": [{"key": "service.name", "value": _value(self.config["service_name"])}]},
                "scopeSpans": [{"scope": {"name": "modulus"}, "spans": [
                    {**s, "attributes": [{"key": k, "value": _value(v)} for k, v in s["attributes"].items()]}
                    for s in self.spans]}]}]}
        threading.Thread(target=send, args=(self.config, body), name="modulus-telemetry", daemon=True).start()


_warned: set[str] = set()


def send(config: dict[str, Any], body: dict[str, Any]) -> bool:
    """POST a batch of spans to the collector (OTLP/HTTP JSON). Says once per endpoint when it can't."""
    url = config["endpoint"] + "/v1/traces"
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", **config.get("headers", {})})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:   # noqa: S310 (the configured collector)
            return 200 <= response.status < 300
    except Exception as e:
        if url not in _warned:
            _warned.add(url)
            print(f"[modulus] warning: couldn't send traces to {url}: {type(e).__name__}: {str(e)[:120]}",
                  file=sys.stderr)
        return False
