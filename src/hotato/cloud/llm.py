"""The language-model seam: one place every page that writes or reads text
with a model goes through (summaries, issue titles, the assistant).

The model runs in the server's own process, from a local weights file: no
API key, no outside service, no spend. Settings (environment):

- ``HOTATO_CLOUD_LLM_PROVIDER``: ``local`` turns the seam on; empty (the
  default) leaves it off, and :func:`enabled` is False.
- ``HOTATO_CLOUD_LLM_MODEL_PATH``: the GGUF weights file the local provider
  loads (with llama.cpp, ``pip install llama-cpp-python``, an optional extra).
- ``HOTATO_CLOUD_LLM_CONTEXT`` (default 4096) and ``HOTATO_CLOUD_LLM_THREADS``
  (default: llama.cpp's own choice).

No model is chosen or downloaded here. Tests and callers that want a model of
their own inject it with :func:`set_provider` (:class:`FakeProvider` answers
from a fixed text or a function).

Every call masks PII in the messages first (redact.redact_text, unless the
caller passes ``redact=False`` for text it made itself) and, given a database
session, records one :class:`db.LlmUsage` row: feature, model, token counts,
time taken. No prompt or reply text is stored.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Sequence, Union

ENV_PROVIDER = "HOTATO_CLOUD_LLM_PROVIDER"
ENV_MODEL_PATH = "HOTATO_CLOUD_LLM_MODEL_PATH"
ENV_CONTEXT = "HOTATO_CLOUD_LLM_CONTEXT"
ENV_THREADS = "HOTATO_CLOUD_LLM_THREADS"
PROVIDERS = ("local",)


class LlmUnavailable(RuntimeError):
    """The seam is off, or its model cannot be loaded."""


@dataclass(frozen=True)
class Message:
    role: str          # "system", "user" or "assistant"
    content: str


@dataclass(frozen=True)
class Completion:
    text: str
    prompt_tokens: int
    completion_tokens: int
    model: str


MessagesIn = Sequence[Union[Message, dict]]


def _as_messages(messages: MessagesIn) -> List[Message]:
    out = []
    for msg in messages:
        if isinstance(msg, Message):
            out.append(msg)
        else:
            out.append(Message(str(msg["role"]), str(msg["content"])))
    return out


class LocalProvider:
    """A GGUF model in this process through llama.cpp, loaded on first use and
    shared by every request (one generation at a time)."""

    name = "local"

    def __init__(self, model_path: str, *, n_ctx: int = 4096, n_threads: Optional[int] = None):
        self.model_path = model_path
        self.model = os.path.basename(model_path)
        self.n_ctx, self.n_threads = n_ctx, n_threads
        self._llm: Any = None
        self._lock = threading.Lock()

    def available(self) -> bool:
        if not (self.model_path and os.path.isfile(self.model_path)):
            return False
        try:
            import llama_cpp  # noqa: F401
        except ImportError:
            return False
        return True

    def _load(self):
        if self._llm is None:
            if not os.path.isfile(self.model_path):
                raise LlmUnavailable(f"no model file at {ENV_MODEL_PATH}")
            try:
                from llama_cpp import Llama
            except ImportError as exc:
                raise LlmUnavailable("llama-cpp-python is not installed") from exc
            kw: dict = {"model_path": self.model_path, "n_ctx": self.n_ctx, "verbose": False}
            if self.n_threads:
                kw["n_threads"] = self.n_threads
            self._llm = Llama(**kw)
        return self._llm

    def complete(self, messages: List[Message], *, max_tokens: int, temperature: float,
                 stop: Optional[List[str]] = None) -> Completion:
        with self._lock:
            llm = self._load()
            out = llm.create_chat_completion(
                messages=[{"role": x.role, "content": x.content} for x in messages],
                max_tokens=max_tokens, temperature=temperature, stop=stop or None)
        usage = out.get("usage") or {}
        return Completion(text=out["choices"][0]["message"]["content"] or "",
                          prompt_tokens=int(usage.get("prompt_tokens") or 0),
                          completion_tokens=int(usage.get("completion_tokens") or 0),
                          model=self.model)


@dataclass
class FakeProvider:
    """A stand-in model: answers with ``reply`` (a text, or a function of the
    messages). Token counts are word counts. ``calls`` keeps what it was sent."""

    reply: Union[str, Callable[[List[Message]], str]] = ""
    model: str = "fake"
    name: str = "fake"
    calls: List[List[Message]] = field(default_factory=list)

    def available(self) -> bool:
        return True

    def complete(self, messages: List[Message], *, max_tokens: int, temperature: float,
                 stop: Optional[List[str]] = None) -> Completion:
        self.calls.append(list(messages))
        text = self.reply(messages) if callable(self.reply) else self.reply
        return Completion(text=text,
                          prompt_tokens=sum(len(x.content.split()) for x in messages),
                          completion_tokens=len(text.split()), model=self.model)


_override: Any = None
_local: Optional[LocalProvider] = None
_local_lock = threading.Lock()


def set_provider(provider: Any) -> None:
    """Use ``provider`` for every call (None goes back to the environment)."""
    global _override
    _override = provider


def provider() -> Any:
    """The provider calls go to, or None when the seam is off."""
    global _local
    if _override is not None:
        return _override
    if os.environ.get(ENV_PROVIDER, "").strip().lower() != "local":
        return None
    path = os.environ.get(ENV_MODEL_PATH, "").strip()
    ctx = int(os.environ.get(ENV_CONTEXT) or 4096)
    threads = int(os.environ.get(ENV_THREADS) or 0) or None
    with _local_lock:
        if _local is None or (_local.model_path, _local.n_ctx, _local.n_threads) != (path, ctx, threads):
            _local = LocalProvider(path, n_ctx=ctx, n_threads=threads)
        return _local


def enabled() -> bool:
    """True when a call can be answered: a provider is set and can load."""
    p = provider()
    return bool(p is not None and p.available())


def _redact(text: str) -> str:
    from .redact import redact_text
    return redact_text(text)[0]


def complete(messages: MessagesIn, *, feature: str, db: Any = None,
             org_id: Optional[str] = None, project_id: Optional[str] = None,
             max_tokens: int = 512, temperature: float = 0.2,
             stop: Optional[List[str]] = None, redact: bool = True) -> Completion:
    """One completion. Raises :class:`LlmUnavailable` when the seam is off;
    the provider's own error passes through. With ``db``, adds a usage row
    (flushed, committed with the caller's work)."""
    p = provider()
    if p is None:
        raise LlmUnavailable(f"the language model is off ({ENV_PROVIDER} is unset)")
    msgs = _as_messages(messages)
    if redact:
        msgs = [Message(x.role, _redact(x.content)) for x in msgs]
    t0 = time.monotonic()
    ok, out = False, None
    try:
        out = p.complete(msgs, max_tokens=max_tokens, temperature=temperature, stop=stop)
        ok = True
        return out
    finally:
        if db is not None:
            from . import db as m
            db.add(m.LlmUsage(org_id=org_id, project_id=project_id, feature=feature[:40],
                              provider=str(getattr(p, "name", "?"))[:20],
                              model=str(getattr(p, "model", ""))[:200],
                              prompt_tokens=out.prompt_tokens if out else 0,
                              completion_tokens=out.completion_tokens if out else 0,
                              ms=int((time.monotonic() - t0) * 1000), ok=ok))
            db.flush()
