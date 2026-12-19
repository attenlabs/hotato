"""Stdlib-only Model Context Protocol server core: JSON-RPC 2.0 over stdio.

``hotato-mcp`` runs on this module, not on the ``mcp`` SDK, so the server needs
nothing beyond the standard library and speaks the same protocol whichever SDK
version (if any) is installed.

Protocol revisions served (``SUPPORTED_VERSIONS``):

* ``2026-07-28`` (modern, stateless): every request carries its version in
  ``params._meta["io.modelcontextprotocol/protocolVersion"]``; ``server/discover``
  advertises versions, capabilities and instructions; every result carries
  ``resultType`` and the server's identity in ``_meta``; list and read results
  carry ``ttlMs`` and ``cacheScope``. An unknown version is answered with
  ``UnsupportedProtocolVersionError`` (-32022) listing the supported ones.
* ``2025-11-25``, ``2025-06-18``, ``2025-03-26``, ``2024-11-05`` (legacy): the
  client opens with ``initialize``; the server answers with the requested
  version when it knows it, else its newest legacy version, and shapes every
  later result for that version (tool ``annotations`` from 2025-03-26; tool
  ``title``, ``outputSchema``, ``structuredContent`` and ``resource_link``
  content from 2025-06-18; ``websiteUrl``/``description`` on serverInfo from
  2025-11-25). A field a version does not define is never sent to it.

Tool input is validated against each tool's ``inputSchema`` before the tool
runs; a bad argument comes back as a tool result with ``isError: true`` (so the
calling model can correct itself), an unknown tool or method as a JSON-RPC
error. A request carrying ``_meta.progressToken`` gets ``notifications/progress``
at start, every ``heartbeat_sec`` while the tool runs, and at the end.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

__all__ = [
    "MODERN_VERSIONS", "LEGACY_VERSIONS", "SUPPORTED_VERSIONS", "LATEST_VERSION",
    "LATEST_LEGACY_VERSION", "Server", "ToolSpec", "schema_from_signature",
    "validate", "prepare_arguments", "jsonable",
]

MODERN_VERSIONS = ("2026-07-28",)
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SUPPORTED_VERSIONS = MODERN_VERSIONS + LEGACY_VERSIONS
LATEST_VERSION = MODERN_VERSIONS[0]
LATEST_LEGACY_VERSION = LEGACY_VERSIONS[0]

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
LEGACY_RESOURCE_NOT_FOUND = -32002
UNSUPPORTED_PROTOCOL_VERSION = -32022

# Freshness hint on modern list/read results: the tool, resource and prompt
# lists are fixed for the life of the process.
LIST_TTL_MS = 300_000
_MAX_LINKS = 16
MAX_FRAME = 1024 * 1024
MAX_OUTPUT = 1024 * 1024
MAX_ARGUMENTS = 128 * 1024
MAX_BATCH = 16
MAX_REQUESTS = 65536


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


def _error(rid, code: int, message: str, data: Any = None) -> dict:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": rid, "error": err}


# --- JSON helpers --------------------------------------------------------------

def _lines(stream):
    """Yield one bounded binary frame (None for a discarded line), even on short reads."""
    buf = bytearray()
    oversized = False
    while True:
        part = stream.readline(65536)
        if not part and not buf and not oversized:
            return
        end = part.endswith(b"\n")
        if end:
            part = part[:-1]
        if len(buf) + len(part) > MAX_FRAME:
            oversized = True
        if not oversized:
            buf.extend(part)
        if end or not part:
            yield None if oversized else bytes(buf)
            buf.clear()
            oversized = False


def _number(text):
    n = float(text)
    if not math.isfinite(n):
        raise ValueError("non-finite number")
    return n


def _integer(text):
    if len(text) > 64:
        raise ValueError("integer too long")
    return int(text)


def _check_shape(value, depth=0):
    if depth > 48:
        raise ValueError("JSON too deeply nested")
    if isinstance(value, (dict, list)):
        if len(value) > 4096:
            raise ValueError("too many JSON items")
        for child in value.values() if isinstance(value, dict) else value:
            _check_shape(child, depth + 1)


def jsonable(value: Any) -> Any:
    """``value`` as strict JSON data: tuples become lists, a non-finite float
    becomes null, anything else unknown becomes its string form."""
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return str(value)


_TYPES = {"object": dict, "array": list, "string": str, "null": type(None)}


def _is_type(value: Any, name: str) -> bool:
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    return isinstance(value, _TYPES.get(name, ()))


def _type_name(value: Any) -> str:
    for name in ("null", "boolean", "integer", "number", "string", "array", "object"):
        if _is_type(value, name):
            return name
    return type(value).__name__


def validate(schema: Any, value: Any, path: str = "$") -> List[str]:
    """Check ``value`` against the JSON Schema subset the hotato tools use
    (type, enum, minimum/maximum, exclusiveMinimum, minLength, properties,
    required, additionalProperties, items, anyOf). Returns the problems found;
    an empty list means valid."""
    if schema is True or not isinstance(schema, dict) or not schema:
        return []
    t = schema.get("type")
    if t is not None:
        names = t if isinstance(t, list) else [t]
        if not any(_is_type(value, n) for n in names):
            return [f"{path}: expected {' or '.join(names)}, got {_type_name(value)}"]
    problems: List[str] = []
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{path}: must be one of {schema['enum']}")
    if _is_type(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(f"{path}: must be >= {schema['minimum']}, got {value}")
        if "maximum" in schema and value > schema["maximum"]:
            problems.append(f"{path}: must be <= {schema['maximum']}, got {value}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            problems.append(f"{path}: must be > {schema['exclusiveMinimum']}, got {value}")
    if isinstance(value, str) and "minLength" in schema and len(value) < schema["minLength"]:
        problems.append(f"{path}: must not be empty")
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for req in schema.get("required") or ():
            if req not in value:
                problems.append(f"{path}: missing required property {req!r}")
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            if len(problems) >= 16:
                break
            if key in props:
                problems.extend(validate(props[key], item, f"{path}.{key}"))
            elif extra is False:
                problems.append(f"{path}: unknown property {key!r}"
                                + (f" (expected one of: {', '.join(props)})" if props else ""))
            elif isinstance(extra, dict):
                problems.extend(validate(extra, item, f"{path}.{key}"))
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return [f"{path}: too many items"]
        for i, item in enumerate(value):
            if len(problems) >= 16:
                break
            problems.extend(validate(schema["items"], item, f"{path}[{i}]"))
    if isinstance(schema.get("anyOf"), list):
        if all(validate(s, value, path) for s in schema["anyOf"]):
            problems.append(f"{path}: matches none of the allowed shapes")
    return problems


def _coerce(schema: dict, value: Any) -> Any:
    """Lax coercion of a string argument to the declared scalar type ("5" for an
    integer, "true" for a boolean), the leniency SDK-based servers gave."""
    if not isinstance(value, str) or not isinstance(schema, dict):
        return value
    t = schema.get("type")
    text = value.strip()
    try:
        if t == "integer" and len(text) <= 64 and text.lstrip("-").isdigit():
            return int(text)
        if t == "number":
            number = float(text)
            return number if math.isfinite(number) else value
    except ValueError:
        return value
    if t == "boolean" and text.lower() in ("true", "false"):
        return text.lower() == "true"
    return value


def prepare_arguments(schema: dict, args: dict) -> Tuple[dict, List[str]]:
    """Drop explicit nulls for optional parameters, coerce lax scalars, and
    validate. Returns ``(arguments, problems)``."""
    props = schema.get("properties") or {}
    required = set(schema.get("required") or ())
    out = {}
    for key, value in args.items():
        if value is None and key in props and key not in required:
            continue
        out[key] = _coerce(props.get(key, {}), value)
    return out, validate(schema, out, "arguments")


_ANNOTATION_SCHEMAS = {
    "str": {"type": "string"},
    "int": {"type": "integer"},
    "float": {"type": "number"},
    "bool": {"type": "boolean"},
    "list": {"type": "array", "items": {"type": "string"}},
    "dict": {"type": "object"},
}


def schema_from_signature(fn: Callable, params: Optional[Dict[str, dict]] = None) -> dict:
    """An ``inputSchema`` from ``fn``'s signature: each parameter's type from its
    annotation, ``default`` from its default, required when it has none.
    ``params`` adds per-parameter keywords (description, enum, minimum...)."""
    params = params or {}
    props: Dict[str, dict] = {}
    required: List[str] = []
    for p in inspect.signature(fn).parameters.values():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        ann = p.annotation
        text = ann if isinstance(ann, str) else getattr(ann, "__name__", "")
        text = text.replace("typing.", "").strip()
        if text.startswith("Optional[") and text.endswith("]"):
            text = text[len("Optional["):-1]
        if text.lower().startswith("list"):
            text = "list"
        prop = dict(_ANNOTATION_SCHEMAS.get(text, {}))
        if p.default is p.empty:
            required.append(p.name)
        elif p.default is not None:
            prop["default"] = p.default
        prop.update(params.get(p.name, {}))
        props[p.name] = prop
    schema = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


# --- registry ------------------------------------------------------------------

class ToolSpec:
    """One tool: its callable plus everything ``tools/list`` advertises."""

    def __init__(self, name: str, description: str, fn: Callable, *,
                 title: Optional[str] = None, annotations: Optional[dict] = None,
                 input_schema: Optional[dict] = None,
                 output_schema: Optional[dict] = None):
        self.name, self.description, self.fn = name, description, fn
        self.title = title
        self.annotations = dict(annotations or {})
        self.input_schema = input_schema or schema_from_signature(fn)
        self.output_schema = output_schema

    def definition(self, version: str) -> dict:
        d = {"name": self.name, "description": self.description,
             "inputSchema": self.input_schema}
        if version >= "2025-06-18" and self.title:
            d["title"] = self.title
        if version >= "2025-03-26" and (self.annotations or self.title):
            ann = dict(self.annotations)
            if self.title:
                ann.setdefault("title", self.title)
            d["annotations"] = ann
        if version >= "2025-06-18" and self.output_schema:
            d["outputSchema"] = self.output_schema
        return d


def _default_error_payload(message: str) -> dict:
    return {"ok": False, "message": message}


def resource_links(payload: Any, keys: Iterable[str], *, limit: int = _MAX_LINKS) -> List[dict]:
    """``resource_link`` content blocks for the files a tool result names: every
    string under one of ``keys`` (searched a few levels deep) that is an
    existing regular file, once each, as a ``file://`` URI."""
    import mimetypes

    from .mcp_limits import workspace_path

    keys = set(keys)
    found: List[str] = []

    def walk(node: Any, depth: int) -> None:
        if depth > 4 or len(found) >= limit:
            return
        if isinstance(node, dict):
            for k, v in node.items():
                if len(found) >= limit:
                    break
                if k in keys and isinstance(v, str) and v:
                    found.append(v)
                elif isinstance(v, (dict, list)):
                    walk(v, depth + 1)
        elif isinstance(node, list):
            for item in node[:200]:
                walk(item, depth + 1)

    walk(payload, 0)
    links, seen = [], set()
    for value in found:
        try:
            real = workspace_path(value)
        except (OSError, ValueError):
            continue
        if real in seen or not real.is_file():
            continue
        seen.add(real)
        link = {"type": "resource_link", "uri": real.as_uri(),
                "name": os.path.basename(real)}
        mime = mimetypes.guess_type(real)[0]
        if mime:
            link["mimeType"] = mime
        try:
            link["size"] = os.path.getsize(real)
        except OSError:
            pass
        links.append(link)
        if len(links) >= limit:
            break
    return links


class Server:
    """A stdio MCP server. Register tools with the ``tool`` decorator (the same
    ``name=`` / ``description=`` call shape the SDK used), resources with
    ``add_resource`` and prompts with ``add_prompt``; ``run`` serves stdio.

    ``tools`` maps each name to its plain Python callable (tests call it
    directly); ``specs`` holds the advertised definition."""

    heartbeat_sec = 5.0

    def __init__(self, name: str, version: str, *, title: Optional[str] = None,
                 description: Optional[str] = None,
                 website_url: Optional[str] = None,
                 instructions: Optional[str] = None,
                 tool_metadata: Optional[Dict[str, dict]] = None,
                 error_payload: Callable[[str], dict] = _default_error_payload,
                 link_keys: Iterable[str] = (),
                 file_reader: Optional[Callable[[str], dict]] = None):
        self.name, self.version = name, version
        self.title, self.description, self.website_url = title, description, website_url
        self.instructions = instructions
        self.tool_metadata = dict(tool_metadata or {})
        self.error_payload = error_payload
        self.link_keys = tuple(link_keys)
        self.file_reader = file_reader
        self.tools: Dict[str, Callable] = {}
        self.specs: Dict[str, ToolSpec] = {}
        self.resources: Dict[str, Tuple[dict, Callable[[], dict]]] = {}
        self.prompts: Dict[str, Tuple[dict, Callable[[dict], List[dict]]]] = {}
        self.legacy_version: Optional[str] = None
        self._write_lock = threading.Lock()
        self._ids: set = set()

    # -- registration
    def tool(self, name: Optional[str] = None, description: Optional[str] = None, **meta):
        def deco(fn):
            tname = name or fn.__name__
            m = dict(self.tool_metadata.get(tname, {}))
            m.update(meta)
            spec = ToolSpec(
                tname, description or inspect.getdoc(fn) or "", fn,
                title=m.get("title"), annotations=m.get("annotations"),
                input_schema=m.get("input_schema")
                or schema_from_signature(fn, m.get("params")),
                output_schema=m.get("output_schema"))
            self.tools[tname] = fn
            self.specs[tname] = spec
            return fn
        return deco

    def add_resource(self, uri: str, *, name: str, reader: Callable[[], dict],
                     title: Optional[str] = None, description: Optional[str] = None,
                     mime_type: Optional[str] = None) -> None:
        info = {"uri": uri, "name": name}
        if title:
            info["title"] = title
        if description:
            info["description"] = description
        if mime_type:
            info["mimeType"] = mime_type
        self.resources[uri] = (info, reader)

    def add_prompt(self, name: str, *, render: Callable[[dict], List[dict]],
                   title: Optional[str] = None, description: Optional[str] = None,
                   arguments: Optional[List[dict]] = None) -> None:
        info = {"name": name}
        if title:
            info["title"] = title
        if description:
            info["description"] = description
        if arguments:
            info["arguments"] = arguments
        self.prompts[name] = (info, render)

    # -- identity and capabilities
    def implementation(self, version: str) -> dict:
        info = {"name": self.name, "version": self.version}
        if version >= "2025-06-18" and self.title:
            info["title"] = self.title
        if version >= "2025-11-25":
            if self.description:
                info["description"] = self.description
            if self.website_url:
                info["websiteUrl"] = self.website_url
        return info

    def capabilities(self) -> dict:
        caps: Dict[str, dict] = {"tools": {"listChanged": False}}
        if self.resources:
            caps["resources"] = {"listChanged": False}
        if self.prompts:
            caps["prompts"] = {"listChanged": False}
        return caps

    # -- dispatch
    def handle(self, msg: Any, notify: Optional[Callable[[str, dict], None]] = None) -> Optional[dict]:
        """Answer one JSON-RPC message. Returns the response, or None for a
        notification (or a stray response, which this server never asked for)."""
        if not isinstance(msg, dict):
            return _error(None, INVALID_REQUEST, "a JSON-RPC message must be an object")
        rid = msg.get("id")
        method = msg.get("method")
        if "id" in msg and (type(rid) not in (int, str)
                            or isinstance(rid, str) and len(rid) > 256):
            return _error(None, INVALID_REQUEST, "invalid request id")
        if not isinstance(method, str):
            if "result" in msg or "error" in msg:
                return None
            return _error(rid, INVALID_REQUEST, "missing method")
        if "id" not in msg:
            return None  # notifications/initialized, notifications/cancelled, ...
        if msg.get("jsonrpc") != "2.0":
            return _error(rid, INVALID_REQUEST, 'jsonrpc must be "2.0"')
        if rid in self._ids:
            return _error(None, INVALID_REQUEST, "duplicate request id")
        if len(self._ids) >= MAX_REQUESTS:
            return _error(None, INVALID_REQUEST, "request limit reached; reconnect")
        self._ids.add(rid)
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _error(rid, INVALID_PARAMS, "params must be an object")
        try:
            return {"jsonrpc": "2.0", "id": rid,
                    "result": self._dispatch(method, params, notify)}
        except RpcError as exc:
            return _error(rid, exc.code, exc.message, exc.data)
        except (Exception, SystemExit):
            return _error(rid, INTERNAL_ERROR, "internal error")

    def _version_for(self, method: str, meta: dict) -> Tuple[str, bool]:
        requested = meta.get(META_VERSION)
        if requested is not None:
            if requested not in SUPPORTED_VERSIONS:
                raise RpcError(UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version",
                               {"supported": list(SUPPORTED_VERSIONS),
                                "requested": requested})
            return requested, requested in MODERN_VERSIONS
        if method == "server/discover":
            return LATEST_VERSION, True
        if self.legacy_version is not None:
            return self.legacy_version, False
        if method == "ping":
            return LATEST_LEGACY_VERSION, False
        raise RpcError(
            INVALID_REQUEST,
            "no protocol version: send initialize first (protocol 2025-11-25 and "
            f"earlier) or put {META_VERSION} in params._meta (protocol "
            f"{LATEST_VERSION})",
            {"supported": list(SUPPORTED_VERSIONS)})

    def _dispatch(self, method: str, params: dict, notify) -> dict:
        if method == "initialize":
            return self._initialize(params)
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        version, modern = self._version_for(method, meta)
        cacheable = False
        if method == "server/discover":
            result = {"supportedVersions": list(SUPPORTED_VERSIONS),
                      "capabilities": self.capabilities()}
            if self.instructions:
                result["instructions"] = self.instructions
            cacheable = True
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [s.definition(version) for s in self.specs.values()]}
            cacheable = True
        elif method == "tools/call":
            result = self._call_tool(params, version, meta, notify)
        elif method == "resources/list":
            result = {"resources": [self._resource_info(info, version)
                                    for info, _ in self.resources.values()]}
            cacheable = True
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
            cacheable = True
        elif method == "resources/read":
            result = self._read_resource(params, modern)
            cacheable = True
        elif method == "prompts/list":
            result = {"prompts": [self._prompt_info(info, version)
                                  for info, _ in self.prompts.values()]}
            cacheable = True
        elif method == "prompts/get":
            result = self._get_prompt(params)
        else:
            raise RpcError(METHOD_NOT_FOUND, f"method not found: {method}")
        if modern:
            result["resultType"] = "complete"
            result.setdefault("_meta", {})[META_SERVER_INFO] = self.implementation(version)
            if cacheable:
                result["ttlMs"] = LIST_TTL_MS
                result["cacheScope"] = "public"
        return result

    def _initialize(self, params: dict) -> dict:
        requested = params.get("protocolVersion")
        version = requested if requested in LEGACY_VERSIONS else LATEST_LEGACY_VERSION
        self.legacy_version = version
        result = {"protocolVersion": version, "capabilities": self.capabilities(),
                  "serverInfo": self.implementation(version)}
        if self.instructions:
            result["instructions"] = self.instructions
        return result

    # -- tools
    def _invoke(self, spec: ToolSpec, args: dict) -> Any:
        try:
            return spec.fn(**args)
        except (Exception, SystemExit):
            return self.error_payload(f"{spec.name} failed")

    def _call_tool(self, params: dict, version: str, meta: dict, notify) -> dict:
        name = params.get("name")
        spec = self.specs.get(name) if isinstance(name, str) else None
        if spec is None:
            raise RpcError(INVALID_PARAMS, f"unknown tool: {name!r}")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            payload = self.error_payload(
                f"{spec.name}: arguments must be a JSON object")
        elif len(json.dumps(args, allow_nan=False)) > MAX_ARGUMENTS:
            payload = self.error_payload(f"{spec.name}: arguments too large")
        else:
            args, problems = prepare_arguments(spec.input_schema, args)
            if problems:
                payload = self.error_payload(
                    f"{spec.name}: invalid arguments: " + "; ".join(problems))
            else:
                payload = self._run_with_progress(
                    spec, args, meta.get("progressToken"), notify, version)
        if not isinstance(payload, dict):
            payload = {"result": payload}
        try:
            data = jsonable(payload)
            text = json.dumps(data)
            if len(text) > MAX_OUTPUT:
                raise ValueError
        except (ValueError, RecursionError):
            data = self.error_payload(f"{spec.name}: invalid or oversized result")
            text = json.dumps(data)
        result = {"content": [{"type": "text", "text": text}],
                  "isError": data.get("ok") is False}
        if version >= "2025-06-18":
            result["structuredContent"] = data
            result["content"].extend(resource_links(data, self.link_keys))
        return result

    def _run_with_progress(self, spec: ToolSpec, args: dict, token, notify, version: str):
        if token is None or notify is None or isinstance(token, bool) \
                or not isinstance(token, (str, int)):
            return self._invoke(spec, args)
        lock = threading.Lock()
        done = threading.Event()
        count = [0]
        started = time.monotonic()

        def send(message: str, final: bool = False) -> None:
            with lock:
                count[0] += 1
                p = {"progressToken": token, "progress": count[0]}
                if final:
                    p["total"] = count[0]
                if version >= "2025-03-26":
                    p["message"] = message
                try:
                    notify("notifications/progress", p)
                except Exception:  # noqa: BLE001 - progress is best effort
                    pass

        def beat() -> None:
            while not done.wait(self.heartbeat_sec):
                send(f"{spec.name}: running, {int(time.monotonic() - started)} s elapsed")

        send(f"{spec.name}: started")
        worker = threading.Thread(target=beat, name="mcp-progress", daemon=True)
        worker.start()
        try:
            return self._invoke(spec, args)
        finally:
            done.set()
            worker.join()
            send(f"{spec.name}: finished", final=True)

    # -- resources and prompts
    @staticmethod
    def _resource_info(info: dict, version: str) -> dict:
        if version >= "2025-06-18":
            return dict(info)
        return {k: v for k, v in info.items() if k != "title"}

    def _read_resource(self, params: dict, modern: bool) -> dict:
        uri = params.get("uri")
        not_found = INVALID_PARAMS if modern else LEGACY_RESOURCE_NOT_FOUND
        if not isinstance(uri, str) or not uri:
            raise RpcError(INVALID_PARAMS, "resources/read needs a uri")
        if uri in self.resources:
            content = self.resources[uri][1]()
        elif uri.startswith("file://") and self.file_reader is not None:
            try:
                content = self.file_reader(uri)
            except (OSError, ValueError) as exc:
                raise RpcError(not_found, f"resource not readable: {exc}", {"uri": uri})
        else:
            raise RpcError(not_found, "resource not found", {"uri": uri})
        return {"contents": [dict(content, uri=uri)]}

    @staticmethod
    def _prompt_info(info: dict, version: str) -> dict:
        if version >= "2025-06-18":
            return dict(info)
        return {k: v for k, v in info.items() if k != "title"}

    def _get_prompt(self, params: dict) -> dict:
        name = params.get("name")
        if name not in self.prompts:
            raise RpcError(INVALID_PARAMS, f"unknown prompt: {name!r}")
        info, render = self.prompts[name]
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise RpcError(INVALID_PARAMS, "prompt arguments must be an object")
        missing = [a["name"] for a in info.get("arguments", ())
                   if a.get("required") and not args.get(a["name"])]
        if missing:
            raise RpcError(INVALID_PARAMS,
                           f"prompt {name!r} needs: {', '.join(missing)}")
        result = {"messages": render({k: str(v) for k, v in args.items()})}
        if info.get("description"):
            result["description"] = info["description"]
        return result

    # -- transport
    def run(self, stdin=None, stdout=None) -> None:
        """Serve newline-delimited JSON-RPC on ``stdin``/``stdout`` (binary
        streams; the process's own by default) until end of input."""
        inp = stdin if stdin is not None else sys.stdin.buffer
        out = stdout if stdout is not None else sys.stdout.buffer

        def write(obj: Any) -> None:
            try:
                data = (json.dumps(obj, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
                if len(data) > 4 * MAX_OUTPUT:
                    raise ValueError
            except (TypeError, ValueError, RecursionError):
                rid = obj.get("id") if isinstance(obj, dict) else None
                data = (json.dumps(_error(rid, INTERNAL_ERROR, "invalid or oversized reply")) + "\n").encode()
            with self._write_lock:
                out.write(data)
                out.flush()

        def notify(method: str, params: dict) -> None:
            write({"jsonrpc": "2.0", "method": method, "params": params})

        for raw in _lines(inp):
            if raw is None:
                write(_error(None, PARSE_ERROR, "frame too large"))
                continue
            if not raw.strip():
                continue
            try:
                msg = json.loads(raw.decode("utf-8"), parse_constant=_number,
                                 parse_float=_number, parse_int=_integer)
                _check_shape(msg)
            except (ValueError, RecursionError):
                write(_error(None, PARSE_ERROR, "parse error: not valid JSON"))
                continue
            if isinstance(msg, list):  # a 2025-03-26 batch
                if not msg or len(msg) > MAX_BATCH:
                    write(_error(None, INVALID_REQUEST, "empty or oversized batch"))
                    continue
                replies = [r for r in (self.handle(m, notify) for m in msg) if r is not None]
                if replies:
                    write(replies)
                continue
            reply = self.handle(msg, notify)
            if reply is not None:
                write(reply)
