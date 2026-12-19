"""A local mock server for the tools your voice agent calls during a simulated call.

Point the agent's tool URLs (order lookup, booking, CRM, ...) at this server
instead of the real backend. Each tool is a route with canned, optionally
conditional, responses, a delay and an optional failure rate; every request is
written to a JSONL call log you can assert on afterwards.

Spec (JSON)::

    {"kind": "hotato.toolmock.v1", "seed": 7,
     "tools": [
       {"name": "lookup_order", "method": "POST", "path": "/orders/lookup",
        "responses": [
          {"when": {"order_id": "A-1001"}, "status": 200, "body": {"status": "shipped"}},
          {"status": 404, "body": {"error": "not found"}}],
        "delay_ms": 150, "failure_rate": 0.0}]}

A response's ``when`` matches when every key equals the same key in the request's
JSON body or query string. The first match wins; the last response without
``when`` is the default. ``failure_rate`` returns HTTP 503 for that fraction of
calls, drawn from the seeded PRNG so a run is repeatable.

Standard library only. The server binds to 127.0.0.1 unless told otherwise.
"""

from __future__ import annotations

import json
import random
import threading
import time
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit

KIND = "hotato.toolmock.v1"
_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")


def validate_backend(spec):
    """One record per resource. Effects patch fields, not arbitrary object paths."""
    if not isinstance(spec, dict) or set(spec) - {"state", "on_call"}:
        raise ValueError("mock_backend must be a mapping with state and/or on_call")
    effects = spec.get("on_call", {})
    if not isinstance(effects, dict) or not spec:
        raise ValueError("mock_backend.on_call must map tool names to record updates")
    for name, records in [("state", spec.get("state", {})), *effects.items()]:
        where = f"mock_backend.{name}"
        if not isinstance(name, str) or not name.strip() or not isinstance(records, dict):
            raise ValueError(f"{where}: expected a name and a mapping of records")
        for resource, fields in records.items():
            if not isinstance(resource, str) or not resource.strip() or not isinstance(fields, dict):
                raise ValueError(f"{where}: each resource needs a name and an object")
            if {"before", "after"} & fields.keys():
                raise ValueError(f"{where}: before/after are reserved for static state snapshots")
            for key, value in fields.items():
                if isinstance(value, dict) and "$arg" in value and (
                    len(value) != 1 or not isinstance(value["$arg"], str) or not value["$arg"]
                ):
                    raise ValueError(f"{where}.{resource}.{key}: use {{$arg: field_name}}")


def _apply(state, records, arguments):
    """Apply one successful call atomically. A missing required arg writes nothing."""
    updates = {}
    for resource, fields in records.items():
        patch = updates[resource] = {}
        for key, value in fields.items():
            if isinstance(value, dict) and "$arg" in value:
                if value["$arg"] not in arguments:
                    return
                value = arguments[value["$arg"]]
            patch[key] = deepcopy(value)
    for resource, patch in updates.items():
        state.setdefault(resource, {}).update(patch)


def _apply_http(state, effects, rec):
    """Use exactly the same commit rule on the server and when replaying its log."""
    if 200 <= rec["status"] < 300 and rec["tool"] in effects:
        _apply(state, effects[rec["tool"]], rec["request"])


def replay_backend(spec, spans):
    """Replay into a fresh sandbox. Never infer real backend state from a trace."""
    from hotato import assert_ as checks
    from hotato.state_adapter import MockStateAdapter

    validate_backend(spec)
    if spans is None:
        return None
    state = deepcopy(spec.get("state", {}))
    effects = spec.get("on_call", {})
    for span in spans:
        if span.get("type") != "tool_call":
            continue
        names = checks._tool_names(span)
        if not names.intersection(effects):
            continue
        if len(names) != 1:
            return None  # ambiguous evidence cannot establish a final state
        outcome = checks._tool_result_match(span, {})
        if outcome is None:
            return None  # an unobserved write may change the final state
        if outcome != "match":
            continue
        records = effects[next(iter(names))]
        fields = {v["$arg"] for row in records.values() for v in row.values()
                  if isinstance(v, dict) and "$arg" in v}
        arguments = checks._observed_arguments(span, fields) if fields else {}
        if arguments is None:
            return None
        _apply(state, records, arguments)
    return MockStateAdapter(state)


def validate_spec(spec: Any) -> Dict[str, Any]:
    """The spec, checked. Raises ``ValueError`` (exit 2) naming what is wrong."""
    if not isinstance(spec, dict) or spec.get("kind") != KIND:
        raise ValueError(f"not a tool-mock spec: expected kind {KIND!r}")
    if "mock_backend" in spec:
        validate_backend(spec["mock_backend"])
    tools = spec.get("tools")
    if not isinstance(tools, list) or not tools:
        raise ValueError("tools must be a non-empty list")
    seen = set()
    for i, t in enumerate(tools):
        where = f"tools[{i}]"
        if not isinstance(t, dict) or not isinstance(t.get("name"), str) or not t["name"].strip():
            raise ValueError(f"{where}: needs a name")
        method = str(t.get("method", "POST")).upper()
        if method not in _METHODS:
            raise ValueError(f"{where}: method must be one of {', '.join(_METHODS)}")
        path = t.get("path")
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError(f"{where}: path must start with /")
        if (method, path) in seen:
            raise ValueError(f"{where}: {method} {path} is declared twice")
        seen.add((method, path))
        fr = t.get("failure_rate", 0)
        if isinstance(fr, bool) or not isinstance(fr, (int, float)) or not 0 <= fr <= 1:
            raise ValueError(f"{where}: failure_rate must be between 0 and 1")
        dm = t.get("delay_ms", 0)
        if isinstance(dm, bool) or not isinstance(dm, (int, float)) or not 0 <= dm <= 60000:
            raise ValueError(f"{where}: delay_ms must be between 0 and 60000")
        resp = t.get("responses")
        if not isinstance(resp, list) or not resp:
            raise ValueError(f"{where}: responses must be a non-empty list")
        for j, r in enumerate(resp):
            if not isinstance(r, dict):
                raise ValueError(f"{where}.responses[{j}]: must be an object")
            st = r.get("status", 200)
            if isinstance(st, bool) or not isinstance(st, int) or not 100 <= st <= 599:
                raise ValueError(f"{where}.responses[{j}]: status must be 100-599")
            if "when" in r and not isinstance(r["when"], dict):
                raise ValueError(f"{where}.responses[{j}]: when must be an object")
    return spec


def load_spec(path: str) -> Dict[str, Any]:
    from hotato import errors as _errors

    with _errors.open_regular(path, "r", encoding="utf-8") as fh:
        try:
            return validate_spec(json.load(fh))
        except json.JSONDecodeError as e:
            raise ValueError(f"{path}: not JSON ({e})") from e


def example_spec() -> Dict[str, Any]:
    return {
        "kind": KIND, "seed": 0,
        "tools": [{
            "name": "lookup_order", "method": "POST", "path": "/orders/lookup",
            "delay_ms": 120, "failure_rate": 0.0,
            "responses": [
                {"when": {"order_id": "A-1001"}, "status": 200,
                 "body": {"order_id": "A-1001", "status": "shipped"}},
                {"status": 404, "body": {"error": "order not found"}},
            ],
        }],
    }


def _matches(when: Dict[str, Any], data: Dict[str, Any]) -> bool:
    return all(k in data and data[k] == v for k, v in when.items())


class ToolMock:
    """The routing and call log, independent of HTTP (so it is testable alone)."""

    def __init__(self, spec: Dict[str, Any], log_path: Optional[str] = None) -> None:
        self.spec = validate_spec(spec)
        backend = spec.get("mock_backend", {})
        self.state = deepcopy(backend.get("state", {}))
        self._effects = backend.get("on_call", {})
        self._routes = {(str(t.get("method", "POST")).upper(), t["path"]): t
                        for t in self.spec["tools"]}
        self._rng = random.Random(int(self.spec.get("seed", 0)))
        self._lock = threading.Lock()
        self.calls: List[Dict[str, Any]] = []
        self._log = open(log_path, "a", encoding="utf-8", newline="\n") if log_path else None  # open-ok: tool-controlled log path

    def close(self) -> None:
        if self._log:
            self._log.close()
            self._log = None

    def handle(self, method: str, target: str, body: bytes) -> Tuple[int, Dict[str, Any], float]:
        """``(status, json body, delay seconds)`` for one request; records the call."""
        parts = urlsplit(target)
        data: Dict[str, Any] = dict(parse_qsl(parts.query))
        if body:
            try:
                parsed = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                parsed = None
            if isinstance(parsed, dict):
                data.update(parsed)
        tool = self._routes.get((method.upper(), parts.path))
        with self._lock:
            roll = self._rng.random()
        if tool is None:
            status, out, delay, name = 404, {"error": f"no mocked tool for {method} {parts.path}"}, 0.0, None
        elif roll < float(tool.get("failure_rate", 0)):
            status, out, delay, name = 503, {"error": "simulated tool failure"}, \
                float(tool.get("delay_ms", 0)) / 1000, tool["name"]
        else:
            chosen = None
            for r in tool["responses"]:
                if "when" not in r or _matches(r["when"], data):
                    chosen = r
                    break
            if chosen is None:
                status, out = 404, {"error": "no response matches this request"}
            else:
                status, out = int(chosen.get("status", 200)), chosen.get("body", {})
            delay, name = float(tool.get("delay_ms", 0)) / 1000, tool["name"]
        rec = {"t": round(time.time(), 3), "tool": name, "method": method.upper(),
               "path": parts.path, "request": data, "status": status}
        with self._lock:
            _apply_http(self.state, self._effects, rec)
            self.calls.append(rec)
            if self._log:
                self._log.write(json.dumps(rec, sort_keys=True) + "\n")
                self._log.flush()
        return status, out, delay


def make_server(mock: ToolMock, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _do(self) -> None:
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(min(n, 1_000_000)) if n > 0 else b""
            status, out, delay = mock.handle(self.command, self.path, body)
            if delay:
                time.sleep(delay)
            payload = json.dumps(out).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _do

        def log_message(self, *a: Any) -> None:  # the JSONL call log is the record
            pass

    return ThreadingHTTPServer((host, port), Handler)


def summarize(log_path: str, *, scenario: Optional[dict] = None) -> Dict[str, Any]:
    """Summarise a log and optionally check the recorded requests in file order.

    Never use agent_mock.tools or agent_mock.state in place of observed requests.
    """
    from hotato import errors as _errors
    from hotato.tool_evidence import loads

    backend = (scenario or {}).get("mock_backend")
    state = deepcopy(backend.get("state", {})) if backend else {}
    spans = []
    if scenario is not None:
        if not scenario.get("assertions"):
            raise ValueError("mock calls --scenario needs a scenario with assertions")
        rules = scenario["assertions"]
        if not backend and any(a["kind"] == "state" for a in rules["assertions"]):
            raise ValueError("mock calls: state checks need mock_backend, not a scripted snapshot")
    tools: Dict[str, Dict[str, Any]] = {}
    total = 0
    with _errors.open_regular(log_path, "r", encoding="utf-8") as fh:
        for i, line in enumerate(fh, 1):
            if not line.strip():
                continue
            rec = loads(line) if scenario is not None else json.loads(line)
            if scenario is not None:
                if (not isinstance(rec, dict) or "tool" not in rec
                        or (rec["tool"] is not None and not isinstance(rec["tool"], str))
                        or type(rec.get("status")) is not int or not 100 <= rec["status"] <= 599
                        or not isinstance(rec.get("request"), dict)):
                    raise ValueError(f"{log_path}:{i}: expected a tool, HTTP status and request object")
                # Null tool = unmatched URL. Include it in totals but never
                # invent a named invocation, or infer a result from speech.
                if rec["tool"] is not None:
                    spans.append({"type": "tool_call", "name": rec["tool"],
                                  "arguments": rec["request"], "http_status": rec["status"]})
                    if backend:
                        _apply_http(state, backend.get("on_call", {}), rec)
            total += 1
            t = tools.setdefault(rec.get("tool") or "(unmatched)", {"calls": 0, "status": {}})
            t["calls"] += 1
            s = str(rec["status"])
            t["status"][s] = t["status"].get(s, 0) + 1
    summary = {"kind": "hotato.toolmock-calls", "calls": total, "tools": tools}
    if scenario is not None:
        from hotato import assert_ as checks
        from hotato.state_adapter import MockStateAdapter
        ctx = checks.build_context(spans=spans, state_adapter=MockStateAdapter(state) if backend else None)
        summary["assertions"] = checks.run_assertions(
            rules, ctx, inconclusive_policy=rules.get("inconclusive_policy", "refuse"))
    return summary
