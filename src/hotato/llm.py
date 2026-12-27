"""The local LLM seam: one client for every hotato feature that needs a language model.

Judges, scenario generation and the simulated caller's words go through this
module, so they share one configuration and one rule: the model runs on your
machine (or a server you run). hotato never calls a paid per-call API.

It speaks the OpenAI-compatible chat API that local servers expose:

* Ollama (MIT):     ``ollama serve`` then ``ollama pull MODEL`` -> ``http://127.0.0.1:11434/v1``
* llama.cpp (MIT):  ``llama-server -m MODEL.gguf --port 8080``  -> ``http://127.0.0.1:8080/v1``

Configuration, first match wins (each setting on its own):

1. keyword arguments to :func:`config` / :func:`client`;
2. environment: ``HOTATO_LLM_URL`` (base URL ending in ``/v1``), ``HOTATO_LLM_MODEL``,
   ``HOTATO_LLM_TIMEOUT`` (seconds, default 120), ``HOTATO_LLM_API_KEY`` (only if
   your server wants one);
3. ``$HOTATO_HOME/llm.json`` (``~/.hotato/llm.json``) with keys ``url``, ``model``,
   ``timeout``, ``api_key``;
4. no URL set: the two default local ports above are probed, Ollama first.
   No model set: the first model the server lists.

Endpoints must be local: loopback, a private network address or a ``.local``
host. A server you run elsewhere needs ``HOTATO_LLM_ALLOW_REMOTE=1``.

Usage::

    from hotato import llm
    text = llm.complete("Say hi", system="You are terse.")
    data = llm.client().chat_json([{"role": "user", "content": "Return {\\"ok\\": true}"}])

When no endpoint answers, :class:`LLMUnavailable` says how to start one; the
CLI prints it and exits 2. Standard library only (urllib).
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import errors as _errors

try:  # the CLI's handled-error class: an unavailable backend exits 2 with one line
    from ._engine.vad import BackendUnavailable as _Unavailable
except Exception:  # pragma: no cover
    _Unavailable = RuntimeError

__all__ = [
    "DEFAULT_ENDPOINTS", "LLMConfig", "LLMError", "LLMUnavailable", "Client", "Reply",
    "client", "complete", "config",
]

URL_ENV, MODEL_ENV, TIMEOUT_ENV, KEY_ENV = (
    "HOTATO_LLM_URL", "HOTATO_LLM_MODEL", "HOTATO_LLM_TIMEOUT", "HOTATO_LLM_API_KEY")
ALLOW_REMOTE_ENV = "HOTATO_LLM_ALLOW_REMOTE"

#: Probed in order when no URL is configured: Ollama, then llama.cpp's server.
DEFAULT_ENDPOINTS = ("http://127.0.0.1:11434/v1", "http://127.0.0.1:8080/v1")
DEFAULT_TIMEOUT = 120.0
PROBE_TIMEOUT = 1.0

HOW_TO_START = (
    "start a local model server: Ollama (ollama serve; ollama pull qwen2.5:7b) or "
    "llama.cpp (llama-server -m MODEL.gguf --port 8080), or set "
    f"{URL_ENV} to your server's /v1 URL")


class LLMError(ValueError):
    """The endpoint answered, but not with a usable reply (bad JSON, HTTP error)."""


class LLMUnavailable(_Unavailable):
    """No local model endpoint is reachable or configured."""


@dataclass(frozen=True)
class LLMConfig:
    url: Optional[str] = None  # base URL ending in /v1; None = probe DEFAULT_ENDPOINTS
    model: Optional[str] = None  # None = the first model the server lists
    timeout: float = DEFAULT_TIMEOUT
    api_key: Optional[str] = None
    allow_remote: bool = False


@dataclass
class Reply:
    text: str
    model: str
    finish_reason: Optional[str] = None
    usage: Dict[str, Any] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict)


def _file_config() -> Dict[str, Any]:
    from .connections import home_dir
    path = os.path.join(home_dir(), "llm.json")
    if not os.path.exists(path):
        return {}
    from .errors import open_regular
    try:
        with open_regular(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"llm: cannot read {path}: {exc}")
    if not isinstance(data, dict):
        raise ValueError(f"llm: {path} must hold a JSON object")
    return data


def config(**overrides: Any) -> LLMConfig:
    """Resolve the configuration (arguments, then env, then llm.json). No network."""
    f = _file_config()
    env = os.environ.get

    def pick(key: str, env_name: str):
        if overrides.get(key) is not None:
            return overrides[key]
        if env(env_name):
            return env(env_name)
        return f.get(key)

    raw_timeout = pick("timeout", TIMEOUT_ENV)
    try:
        timeout = float(raw_timeout) if raw_timeout not in (None, "") else DEFAULT_TIMEOUT
    except (TypeError, ValueError):
        raise ValueError(f"llm: timeout must be a number of seconds, got {raw_timeout!r}")
    if timeout <= 0:
        raise ValueError("llm: timeout must be > 0")
    allow = overrides.get("allow_remote")
    if allow is None:
        allow = env(ALLOW_REMOTE_ENV) == "1" or bool(f.get("allow_remote"))
    url = pick("url", URL_ENV)
    return LLMConfig(url=url.rstrip("/") if url else None, model=pick("model", MODEL_ENV) or None,
                     timeout=timeout, api_key=pick("api_key", KEY_ENV) or None,
                     allow_remote=bool(allow))


_DOC_RANGES = tuple(ipaddress.ip_network(n) for n in (
    "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32"))


def is_local_url(url: str) -> bool:
    """True for loopback, private-network and ``.local`` hosts (and ``localhost``)."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if any(ip in net for net in _DOC_RANGES if ip.version == net.version):
        return False  # documentation ranges are "private" to Python but not local
    return ip.is_loopback or ip.is_private or ip.is_link_local


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # a 3xx becomes an HTTPError: never a hop to another host


def _local_opener(allow_remote: bool):
    """urllib's opener without redirects and, unless remote endpoints are allowed,
    without the HTTP(S)_PROXY settings: a prompt goes straight to the endpoint
    that passed the local check, never through a proxy or a redirect."""
    handlers = [_NoRedirect()]
    if not allow_remote:
        handlers.insert(0, urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


class Client:
    """A chat client for one OpenAI-compatible endpoint.

    ``opener`` replaces ``urllib.request.urlopen`` (tests)."""

    def __init__(self, cfg: Optional[LLMConfig] = None,
                 opener: Optional[Callable[..., Any]] = None):
        self.cfg = cfg or config()
        self._open = opener or _local_opener(self.cfg.allow_remote).open
        self._url: Optional[str] = None
        self._model: Optional[str] = None
        if self.cfg.url:
            self._check_local(self.cfg.url)

    def _check_local(self, url: str) -> None:
        if self.cfg.api_key:
            _errors.check_key_address(url)
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise ValueError(f"llm: {url!r} is not an http(s) URL")
        if not self.cfg.allow_remote and not is_local_url(url):
            raise ValueError(
                f"llm: {url} is not on this machine or your network; hotato uses local "
                f"models only. For a server you run elsewhere set {ALLOW_REMOTE_ENV}=1")

    # -- transport -------------------------------------------------------------
    def _request(self, url: str, body: Optional[dict], timeout: float) -> dict:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        _errors.check_key_request(url, headers)
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if body is not None else "GET")
        try:
            with self._open(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                raise LLMError(f"llm: {url} answered a redirect (HTTP {exc.code}); hotato does "
                               "not follow redirects: set the server's own URL")
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise LLMError(f"llm: {url} answered HTTP {exc.code}: {detail}".rstrip(": "))
        except (urllib.error.URLError, socket.timeout, ConnectionError, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            raise LLMUnavailable(f"llm: no answer from {url} ({reason}); {HOW_TO_START}")
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise LLMError(f"llm: {url} did not return JSON")

    def endpoint(self) -> str:
        """The base URL in use (probing the default local ports once if unset)."""
        if self._url:
            return self._url
        if self.cfg.url:
            self._url = self.cfg.url
            return self._url
        for base in DEFAULT_ENDPOINTS:
            try:
                self._request(base + "/models", None, PROBE_TIMEOUT)
            except (LLMUnavailable, LLMError):
                continue
            self._url = base
            return base
        raise LLMUnavailable(f"llm: no local model server found at {', '.join(DEFAULT_ENDPOINTS)}; "
                             + HOW_TO_START)

    def available(self) -> bool:
        """True when the endpoint answers its model list (never raises)."""
        try:
            self.models()
            return True
        except (LLMUnavailable, LLMError, ValueError):
            return False

    def models(self, timeout: Optional[float] = None) -> List[str]:
        """The model ids the server lists."""
        data = self._request(self.endpoint() + "/models", None,
                             timeout or min(self.cfg.timeout, 10.0))
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise LLMError("llm: the model list had no 'data' array")
        return [str(m.get("id")) for m in items if isinstance(m, dict) and m.get("id")]

    def model(self) -> str:
        """The configured model, else the first one the server lists."""
        if self._model:
            return self._model
        if self.cfg.model:
            self._model = self.cfg.model
            return self._model
        found = self.models()
        if not found:
            raise LLMUnavailable(f"llm: {self.endpoint()} lists no model; pull one "
                                 f"(ollama pull qwen2.5:7b) or set {MODEL_ENV}")
        self._model = found[0]
        return self._model

    # -- chat ------------------------------------------------------------------
    def chat(self, messages: Sequence[Dict[str, str]], *, temperature: float = 0.0,
             max_tokens: Optional[int] = None, seed: Optional[int] = 0,
             json_mode: bool = False, stop: Optional[Sequence[str]] = None,
             timeout: Optional[float] = None) -> Reply:
        """One chat completion. Defaults are as repeatable as the server allows
        (temperature 0, seed 0); a judged result is still not deterministic."""
        if not messages:
            raise ValueError("llm: chat needs at least one message")
        body: Dict[str, Any] = {"model": self.model(), "messages": list(messages),
                                "temperature": temperature, "stream": False}
        if max_tokens is not None:
            body["max_tokens"] = int(max_tokens)
        if seed is not None:
            body["seed"] = int(seed)
        if stop:
            body["stop"] = list(stop)
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        data = self._request(self.endpoint() + "/chat/completions", body,
                             timeout or self.cfg.timeout)
        try:
            choice = data["choices"][0]
            text = choice["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise LLMError("llm: the reply had no choices[0].message.content")
        return Reply(text=text, model=str(data.get("model") or body["model"]),
                     finish_reason=choice.get("finish_reason"),
                     usage=data.get("usage") or {}, raw=data)

    def complete(self, prompt: str, *, system: Optional[str] = None, **kw: Any) -> str:
        """``prompt`` (with an optional system line) -> the reply text."""
        msgs = ([{"role": "system", "content": system}] if system else [])
        msgs.append({"role": "user", "content": prompt})
        return self.chat(msgs, **kw).text

    def chat_json(self, messages: Sequence[Dict[str, str]], **kw: Any) -> Any:
        """A chat whose reply must be JSON; returns the parsed value.
        Tolerates a reply wrapped in a ```json fence."""
        text = self.chat(messages, json_mode=True, **kw).text.strip()
        if text.startswith("```"):
            text = text.strip("`")
            text = text[4:] if text.lower().startswith("json") else text
        try:
            return json.loads(text)
        except ValueError:
            raise LLMError(f"llm: the reply was not JSON: {text[:200]!r}")


def client(**overrides: Any) -> Client:
    """A :class:`Client` for the resolved configuration (see :func:`config`)."""
    opener = overrides.pop("opener", None)
    return Client(config(**overrides), opener=opener)


def complete(prompt: str, *, system: Optional[str] = None, **kw: Any) -> str:
    """One-shot completion with the default configuration."""
    return client().complete(prompt, system=system, **kw)


def with_model(cfg: LLMConfig, model: str) -> LLMConfig:
    """A copy of ``cfg`` with another model."""
    return replace(cfg, model=model)
