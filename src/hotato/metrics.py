"""``hotato.metrics``: custom metric plugins, written as plain Python functions.

A team's own checks run next to hotato's built-in ones and are reported the
same way: in ``hotato assert run``, in a conversation test's two lanes, in the
HTML/Markdown report and in CI exit codes. A plugin is a function that reads
the call's data (transcript turns, ``hotato.voice_trace.v1`` spans, the scored
timing events: the same inputs the built-in assertion kinds and the rubric
lane read) and returns ``pass`` / ``fail`` / ``unknown`` with evidence.

Discovery, pytest style:

* every ``*.py`` file (not starting with ``_``) in a ``hotato_metrics/`` folder
  in the current directory, or in a folder/file passed with ``--metrics PATH``;
  every module-level function whose name starts with ``metric_`` is a metric
  (the ``metric_`` prefix is dropped to form its name), and the optional
  :func:`metric` decorator sets its name, inputs and labels explicitly;
* installed packages that declare an entry point in the ``hotato.metrics``
  group (the entry point names a module, scanned the same way, or one
  decorated function).

The CLI loads plugin code only when a document actually references a custom
metric (``kind: custom``) or when you list them with ``hotato assert metrics``:
loading runs the plugin files, exactly like pytest importing a test module, so
only point it at code you trust.

hotato's rules hold for custom metrics too, enforced here rather than left to
the plugin author:

* **Two lanes, never blended.** A metric is ``deterministic`` (the default) or
  ``judged`` (it calls a model, or anything else that can vary run to run). A
  deterministic metric runs in the ``assert.v1`` lane as ``kind: custom`` and
  is counted with the deterministic checks. A judged metric runs only in the
  rubric lane (``rubric.v1``, ``deterministic: false``), advisory unless the run
  opts into gating; referenced from the deterministic lane it is routed out as
  INCONCLUSIVE, never counted there.
* **Deterministic is checked, not assumed.** hotato calls a deterministic
  metric twice on independent copies of the same input. Two different answers
  is a usage error (exit 2) that names the metric, never a verdict.
* **A pass needs evidence, and the evidence must match the call.** Every cited
  turn, quote, span or timing field is looked up in the call's data. A pass
  with no evidence, or any result whose evidence does not match, is reported
  INCONCLUSIVE with the reason, never as the plugin's verdict.
* **Missing data is not guessed.** A metric declares the inputs it ``needs``;
  when one was not supplied the metric is not called and the result is
  INCONCLUSIVE (``--inconclusive-policy refuse`` turns that into exit 2). A
  plugin that fails to import, raises, or returns something malformed stops
  the run with exit 2 before any verdict is printed (in the rubric lane, a
  judged metric that raises is an ERROR, which refuses with exit 2 when the
  run is gated -- the same contract a model judge that could not run has).

The core stays stdlib-only: this module imports nothing outside the standard
library, and plugins import whatever they like.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import importlib.util
import inspect
import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "ENTRY_POINT_GROUP",
    "DEFAULT_DIR",
    "INPUTS",
    "LANES",
    "Call",
    "MetricResult",
    "MetricSpec",
    "MetricError",
    "metric",
    "passed",
    "failed",
    "unknown",
    "load_plugins",
    "registry",
    "get_metric",
    "clear_registry",
    "configure_autoload",
    "ensure_loaded",
    "run_metric",
    "list_entries",
    "SPEECH_QUALITY_FIELDS",
    "speech_quality_channel",
    "speech_quality_report",
    "render_speech_quality_text",
]

ENTRY_POINT_GROUP = "hotato.metrics"
DEFAULT_DIR = "hotato_metrics"
FUNCTION_PREFIX = "metric_"
# The call data a metric may declare it needs. Mirrors assert_.Context: an input
# that was never supplied is None (absent), distinct from an empty list.
INPUTS = ("transcript", "spans", "timing")
LANES = ("deterministic", "judged")
_STATUSES = ("pass", "fail", "unknown")
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
_REASON_MAX = 500
_QUOTE_MAX = 300


class MetricError(ValueError):
    """A plugin could not be loaded or did not keep the plugin contract (bad
    return value, an exception, two different answers on the same input). A
    ``ValueError`` so every CLI surface maps it to its existing exit-2 usage
    path: hotato refuses rather than guessing a verdict."""


# =========================================================================
# What a plugin returns
# =========================================================================

@dataclass(frozen=True)
class MetricResult:
    """One metric verdict: ``status`` is ``pass`` / ``fail`` / ``unknown``,
    ``evidence`` is a list of citations into the call (see :class:`Call`'s
    ``cite_*`` helpers), ``reason`` is a short sentence, and ``measured`` is an
    optional mapping of numbers/strings the metric computed (reported as is)."""

    status: str
    evidence: Tuple[Dict[str, Any], ...] = ()
    reason: Optional[str] = None
    measured: Optional[Dict[str, Any]] = None


def passed(evidence: Sequence[Dict[str, Any]], reason: Optional[str] = None,
           measured: Optional[Dict[str, Any]] = None) -> MetricResult:
    """A pass. ``evidence`` is required: a pass without it is reported
    INCONCLUSIVE."""
    return MetricResult("pass", tuple(evidence or ()), reason, measured)


def failed(reason: str, evidence: Sequence[Dict[str, Any]] = (),
           measured: Optional[Dict[str, Any]] = None) -> MetricResult:
    """A fail, with a reason and (optionally) the evidence that shows it."""
    return MetricResult("fail", tuple(evidence or ()), reason, measured)


def unknown(reason: str, measured: Optional[Dict[str, Any]] = None) -> MetricResult:
    """The metric cannot tell from this call's data. Reported INCONCLUSIVE."""
    return MetricResult("unknown", (), reason, measured)


# =========================================================================
# What a plugin receives
# =========================================================================

class Call:
    """The call's data, as a metric sees it. Every attribute is a private deep
    copy, so a metric can never change what another check reads.

    * ``transcript``: list of ``{"role", "text", "start", "end"}`` turns, or
      ``None`` when no transcript was supplied.
    * ``spans``: list of ``hotato.voice_trace.v1`` span dicts, or ``None``.
    * ``timing``: the run's events (v1/v2 envelope ``events``), or ``None``.
      Ignore ``scorable: false`` events when computing verdict metrics.
    * ``params``: the ``params`` mapping from the assertion that referenced the
      metric (empty when none was given).
    """

    def __init__(self, transcript: Any = None, spans: Any = None,
                 timing: Any = None, params: Optional[Dict[str, Any]] = None) -> None:
        self.transcript = copy.deepcopy(transcript)
        self.spans = copy.deepcopy(spans)
        self.timing = copy.deepcopy(timing)
        self.params = copy.deepcopy(dict(params or {}))

    # -- reading helpers ---------------------------------------------------
    def turns(self, role: Optional[str] = None) -> List[Tuple[int, Dict[str, Any]]]:
        """``(index, turn)`` pairs, optionally only one ``role``. The index is
        what :meth:`cite_turn` takes."""
        return [(i, t) for i, t in enumerate(self.transcript or [])
                if role is None or t.get("role") == role]

    def spans_of(self, span_type: str, name: Optional[str] = None
                 ) -> List[Tuple[int, Dict[str, Any]]]:
        """``(index, span)`` pairs of one span ``type`` (optionally one
        ``name``), in trace order. The index is what :meth:`cite_span` takes."""
        return [(i, s) for i, s in enumerate(self.spans or [])
                if s.get("type") == span_type and (name is None or s.get("name") == name)]

    def events(self) -> List[Dict[str, Any]]:
        """The timing events as a list (a single event dict becomes a list of
        one; absent timing is an empty list)."""
        if self.timing is None:
            return []
        return list(self.timing) if isinstance(self.timing, list) else [self.timing]

    # -- citation helpers ----------------------------------------------------
    @staticmethod
    def cite_turn(index: int, quote: Optional[str] = None) -> Dict[str, Any]:
        """Cite transcript turn ``index``; ``quote`` (optional) must occur in
        that turn's text."""
        out: Dict[str, Any] = {"turn": index}
        if quote is not None:
            out["quote"] = quote
        return out

    @staticmethod
    def cite_span(index: int) -> Dict[str, Any]:
        """Cite the span at ``index`` (hotato's span id ``s_<index>``)."""
        return {"span_id": f"s_{index}"}

    @staticmethod
    def cite_timing(event: int, field_path: str, value: Any) -> Dict[str, Any]:
        """Cite timing event ``event``'s dotted ``field_path`` holding
        ``value``."""
        return {"event": event, "field": field_path, "value": value}


# =========================================================================
# The registry
# =========================================================================

@dataclass
class MetricSpec:
    """A registered metric: its function plus the labels hotato reports."""

    name: str
    func: Callable[..., Any]
    lane: str = "deterministic"
    needs: Tuple[str, ...] = ()
    description: str = ""
    dimension: Optional[str] = None
    model: Optional[str] = None
    version: int = 1
    source: str = ""
    source_sha256: Optional[str] = None
    takes_params: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def judged(self) -> bool:
        return self.lane == "judged"

    def entry(self) -> Dict[str, Any]:
        """The listing row ``hotato assert metrics`` prints."""
        out: Dict[str, Any] = {
            "name": self.name,
            "lane": self.lane,
            "needs": list(self.needs),
            "source": self.source,
            "source_sha256": self.source_sha256,
            "version": self.version,
        }
        if self.description:
            out["description"] = self.description
        if self.dimension:
            out["dimension"] = self.dimension
        if self.model:
            out["model"] = self.model
        return out


_REPORT_DIMENSIONS = ("outcome", "policy", "conversation", "speech", "reliability")
_METRIC_ATTR = "__hotato_metric__"

_REGISTRY: Dict[str, MetricSpec] = {}
_LOADED_SOURCES: List[str] = []
_AUTOLOAD: Optional[Dict[str, Any]] = None


def metric(name: Optional[str] = None, *, judged: bool = False,
           needs: Sequence[str] = (), description: Optional[str] = None,
           dimension: Optional[str] = None, model: Optional[str] = None,
           temperature: Optional[float] = None, version: int = 1
           ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Mark a function as a hotato metric and set its labels.

    * ``name``: the id an assertion references (default: the function name with
      a leading ``metric_`` dropped).
    * ``judged``: ``True`` for a metric that calls a model or can otherwise vary
      between runs. Judged metrics run only in the rubric lane and must declare
      the pinned ``model`` id they call and ``temperature=0``.
    * ``needs``: which of ``transcript`` / ``spans`` / ``timing`` must be present;
      when one is absent the metric is not called and reports INCONCLUSIVE.
    * ``description``: one line shown in listings and reports (default: the
      first line of the docstring).
    * ``dimension``: an optional report dimension (``outcome``, ``policy``,
      ``conversation``, ``speech``, ``reliability``) used when the assertion
      does not set its own.
    * ``version``: bump when the metric's logic changes (reported as provenance).

    The function is returned unchanged, so it stays directly unit-testable."""
    def wrap(func: Callable[..., Any]) -> Callable[..., Any]:
        setattr(func, _METRIC_ATTR, {
            "name": name, "judged": judged, "needs": tuple(needs),
            "description": description, "dimension": dimension, "model": model,
            "temperature": temperature, "version": version,
        })
        return func
    return wrap


def _display_source(path: str) -> str:
    """A share-safe label for a plugin file: relative to the current directory
    when it sits under it, else just its file name (never an absolute path)."""
    try:
        rel = os.path.relpath(path)
    except ValueError:
        rel = os.path.basename(path)
    if rel.startswith(".."):
        rel = os.path.basename(path)
    return rel.replace(os.sep, "/")


def _file_sha256(path: Optional[str]) -> Optional[str]:
    if not path or not os.path.isfile(path):
        return None
    from .errors import open_regular  # FIFO-safe read of a user-supplied path

    h = hashlib.sha256()
    with open_regular(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _accepts_params(func: Callable[..., Any], label: str) -> bool:
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError) as exc:
        raise MetricError(f"custom metric {label}: cannot read its signature: {exc}") from exc
    positional = [p for p in sig.parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    required = [p for p in positional if p.default is p.empty]
    if len(positional) == 1 and len(required) == 1:
        return False
    if len(positional) == 2 and len(required) >= 1:
        return True
    raise MetricError(
        f"custom metric {label}: must take (call) or (call, params), got "
        f"{len(positional)} positional parameter(s)"
    )


def _spec_from_function(func: Callable[..., Any], *, default_name: str,
                        source: str, source_sha256: Optional[str]) -> MetricSpec:
    meta = dict(getattr(func, _METRIC_ATTR, None) or {})
    name = meta.get("name") or default_name
    label = repr(name)
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise MetricError(
            f"custom metric {label} in {source}: a name is 1-64 characters, "
            "starts with a letter, and uses letters, digits, '_', '.', '-'"
        )
    judged = bool(meta.get("judged", False))
    needs = tuple(meta.get("needs") or ())
    bad = [n for n in needs if n not in INPUTS]
    if bad:
        raise MetricError(
            f"custom metric {label} in {source}: 'needs' entries must be drawn "
            f"from {INPUTS}, got {bad}"
        )
    dimension = meta.get("dimension")
    if dimension is not None and dimension not in _REPORT_DIMENSIONS:
        raise MetricError(
            f"custom metric {label} in {source}: 'dimension' must be one of "
            f"{_REPORT_DIMENSIONS}, got {dimension!r}"
        )
    version = meta.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise MetricError(f"custom metric {label} in {source}: 'version' must be an integer >= 1")
    model = meta.get("model")
    if judged:
        if not isinstance(model, str) or not model.strip() or model.strip() == "latest" \
                or model.strip().endswith(":latest"):
            raise MetricError(
                f"custom metric {label} in {source}: a judged metric must declare "
                "the pinned model id it calls (model='...'), never 'latest'"
            )
        if meta.get("temperature") != 0:
            raise MetricError(
                f"custom metric {label} in {source}: a judged metric must declare "
                "temperature=0 (hotato's judge rule)"
            )
    elif model is not None:
        raise MetricError(
            f"custom metric {label} in {source}: 'model' is only for judged "
            "metrics; a metric that calls a model must set judged=True"
        )
    description = meta.get("description")
    if description is None:
        doc = inspect.getdoc(func) or ""
        description = doc.strip().splitlines()[0] if doc.strip() else ""
    return MetricSpec(
        name=name, func=func, lane="judged" if judged else "deterministic",
        needs=needs, description=str(description)[:200], dimension=dimension,
        model=model.strip() if isinstance(model, str) else None, version=version,
        source=source, source_sha256=source_sha256,
        takes_params=_accepts_params(func, label),
    )


def _register(spec: MetricSpec) -> None:
    prior = _REGISTRY.get(spec.name)
    if prior is not None and prior.func is not spec.func:
        raise MetricError(
            f"custom metric {spec.name!r} is defined twice ({prior.source} and "
            f"{spec.source}); metric names must be unique"
        )
    _REGISTRY[spec.name] = spec


def _scan_module(module: Any, source: str, source_sha256: Optional[str]) -> int:
    found = 0
    for attr, obj in sorted(vars(module).items()):
        if not inspect.isfunction(obj) or obj.__module__ != module.__name__:
            continue
        if not (attr.startswith(FUNCTION_PREFIX) or hasattr(obj, _METRIC_ATTR)):
            continue
        default = attr[len(FUNCTION_PREFIX):] if attr.startswith(FUNCTION_PREFIX) else attr
        _register(_spec_from_function(obj, default_name=default, source=source,
                                      source_sha256=source_sha256))
        found += 1
    return found


def _load_file(path: str) -> int:
    path = os.path.abspath(path)
    source = _display_source(path)
    digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:16]
    mod_name = f"_hotato_metrics_plugin_{digest}"
    if mod_name in sys.modules:
        return _scan_module(sys.modules[mod_name], source, _file_sha256(path))
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise MetricError(f"custom metric plugin {source}: not a loadable Python file")
    module = importlib.util.module_from_spec(spec)
    folder = os.path.dirname(path)
    added = folder not in sys.path
    if added:
        sys.path.insert(0, folder)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # a broken plugin refuses the run (exit 2)
        sys.modules.pop(mod_name, None)
        raise MetricError(
            f"custom metric plugin {source} failed to import: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    finally:
        if added:
            try:
                sys.path.remove(folder)
            except ValueError:
                pass
    return _scan_module(module, source, _file_sha256(path))


def _plugin_files(path: str) -> List[str]:
    if os.path.isfile(path):
        if not path.endswith(".py"):
            raise MetricError(f"--metrics {path!r}: a plugin file must end in .py")
        return [path]
    if os.path.isdir(path):
        return [os.path.join(path, n) for n in sorted(os.listdir(path))
                if n.endswith(".py") and not n.startswith("_")
                and os.path.isfile(os.path.join(path, n))]
    raise MetricError(f"--metrics {path!r}: no such file or folder")


def _entry_points() -> List[Any]:
    from importlib import metadata

    eps = metadata.entry_points()
    if hasattr(eps, "select"):
        return list(eps.select(group=ENTRY_POINT_GROUP))
    return list(eps.get(ENTRY_POINT_GROUP, []))  # Python 3.9


def _load_entry_point(ep: Any) -> int:
    source = f"entry-point:{ep.name}"
    try:
        obj = ep.load()
    except Exception as exc:
        raise MetricError(
            f"custom metric entry point {ep.name!r} ({ep.value}) failed to load: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    if inspect.ismodule(obj):
        return _scan_module(obj, source, _file_sha256(getattr(obj, "__file__", None)))
    if inspect.isfunction(obj):
        try:
            src_file = inspect.getsourcefile(obj)
        except TypeError:
            src_file = None
        _register(_spec_from_function(obj, default_name=ep.name, source=source,
                                      source_sha256=_file_sha256(src_file)))
        return 1
    raise MetricError(
        f"custom metric entry point {ep.name!r} must name a module or a function"
    )


def load_plugins(paths: Iterable[str] = (), *, default_dir: bool = True,
                 entry_points: bool = True, cwd: Optional[str] = None) -> int:
    """Load metric plugins into the registry and return how many metrics were
    found. ``paths`` are plugin files or folders; ``default_dir`` also loads
    ``./hotato_metrics/`` (relative to ``cwd``) when it exists; ``entry_points``
    also loads installed packages' ``hotato.metrics`` entry points. Raises
    :class:`MetricError` for a missing path, an import failure, a duplicate
    name or a malformed declaration."""
    found = 0
    targets = list(paths or ())
    if default_dir:
        d = os.path.join(cwd or os.getcwd(), DEFAULT_DIR)
        if os.path.isdir(d) and os.path.abspath(d) not in [os.path.abspath(t) for t in targets]:
            targets.append(d)
    for target in targets:
        for f in _plugin_files(target):
            found += _load_file(f)
        if target not in _LOADED_SOURCES:
            _LOADED_SOURCES.append(target)
    if entry_points:
        for ep in _entry_points():
            found += _load_entry_point(ep)
    return found


def registry() -> Dict[str, MetricSpec]:
    """The registered metrics, by name (a copy)."""
    return dict(_REGISTRY)


def clear_registry() -> None:
    """Forget every registered metric and any pending autoload (for tests and
    long-lived processes that reload plugins)."""
    global _AUTOLOAD
    _REGISTRY.clear()
    _LOADED_SOURCES.clear()
    _AUTOLOAD = None


def configure_autoload(paths: Iterable[str] = (), *, default_dir: bool = True,
                       entry_points: bool = True, cwd: Optional[str] = None) -> None:
    """Arrange for :func:`load_plugins` to run the first time a document
    references a custom metric. The CLI calls this, so plugin code runs only
    when something actually asks for a custom metric. Missing ``paths`` are
    reported immediately (no plugin code runs for that check)."""
    global _AUTOLOAD
    paths = list(paths or ())
    for p in paths:
        if not os.path.exists(p):
            raise MetricError(f"--metrics {p!r}: no such file or folder")
    _AUTOLOAD = {"paths": paths, "default_dir": default_dir,
                 "entry_points": entry_points, "cwd": cwd}


def ensure_loaded() -> None:
    """Run a pending autoload (once)."""
    global _AUTOLOAD
    pending, _AUTOLOAD = _AUTOLOAD, None
    if pending is not None:
        load_plugins(pending["paths"], default_dir=pending["default_dir"],
                     entry_points=pending["entry_points"], cwd=pending["cwd"])


def get_metric(name: str) -> MetricSpec:
    """The registered metric called ``name``, running a pending autoload first.
    An unknown name is a :class:`MetricError` (exit 2) naming where hotato
    looked."""
    if name not in _REGISTRY:
        ensure_loaded()
    spec = _REGISTRY.get(name)
    if spec is None:
        known = ", ".join(sorted(_REGISTRY)) or "none"
        raise MetricError(
            f"unknown custom metric {name!r} (registered: {known}). Put plugin "
            f"files in ./{DEFAULT_DIR}/, pass --metrics PATH, or install a "
            f"package with a {ENTRY_POINT_GROUP!r} entry point"
        )
    return spec


def list_entries() -> List[Dict[str, Any]]:
    """Every registered metric's listing row, sorted by name."""
    ensure_loaded()
    return [_REGISTRY[n].entry() for n in sorted(_REGISTRY)]


# =========================================================================
# Running one metric
# =========================================================================

def _norm_text(s: str) -> str:
    return " ".join(str(s).split()).lower()


def _resolve_path(obj: Any, path: str) -> Tuple[Any, bool]:
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None, False
    return cur, True


_CITATION_KEYS = {
    "turn": frozenset({"turn", "quote"}),
    "span_id": frozenset({"span_id"}),
    "event": frozenset({"event", "field", "value"}),
}


def _check_evidence(item: Any, call: Call, for_pass: bool = False) -> Optional[str]:
    """``None`` when the citation matches the call's data, else why not.

    An item cites exactly one thing (a turn, a span or a timing event) and
    carries only that citation's keys, so nothing in it goes unchecked. When
    the result is a pass, a quote must also be long enough to support one
    (the same minimum ``hotato test run`` applies to a judge's quote)."""
    if not isinstance(item, dict) or not item:
        return "an evidence item must be a non-empty mapping"
    targets = [k for k in _CITATION_KEYS if k in item]
    if not targets:
        return "an evidence item must cite a 'turn', a 'span_id' or a timing 'event'"
    if len(targets) > 1:
        return ("an evidence item must cite one thing, not "
                + " and ".join(repr(t) for t in targets) + "; use one item per citation")
    target = targets[0]
    extra = sorted(str(k) for k in item if k not in _CITATION_KEYS[target])
    if extra:
        return f"a {target!r} citation has unknown key(s) {', '.join(map(repr, extra))}"
    if target == "turn":
        idx = item["turn"]
        turns = call.transcript
        if turns is None:
            return "cites a transcript turn but no transcript was supplied"
        if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < len(turns):
            return f"cites transcript turn {idx!r}, which does not exist"
        quote = item.get("quote")
        if quote is not None:
            if not isinstance(quote, str) or not quote.strip():
                return f"turn {idx}: a quote must be a non-empty string"
            if _norm_text(quote) not in _norm_text(turns[idx].get("text") or ""):
                return f"turn {idx}: the quoted text does not occur in that turn"
            if for_pass:
                from .sim_test import quote_supports_pass

                if not quote_supports_pass(quote):
                    return f"turn {idx}: the quote is too short to support a pass"
        return None
    if target == "span_id":
        sid = item["span_id"]
        m = re.match(r"^s_(\d+)$", sid) if isinstance(sid, str) else None
        if call.spans is None:
            return "cites a span but no trace was supplied"
        if m is None or int(m.group(1)) >= len(call.spans):
            return f"cites span {sid!r}, which does not exist in the trace"
        return None
    ev = item["event"]
    events = call.events()
    if call.timing is None:
        return "cites a timing event but no timing was supplied"
    if isinstance(ev, bool) or not isinstance(ev, int) or not 0 <= ev < len(events):
        return f"cites timing event {ev!r}, which does not exist"
    path = item.get("field")
    if not isinstance(path, str) or not path:
        return f"timing event {ev}: a 'field' path is required"
    val, found = _resolve_path(events[ev], path)
    if not found:
        return f"timing event {ev} has no field {path!r}"
    if "value" in item and val != item["value"]:
        return f"timing event {ev} field {path!r} does not hold the cited value"
    return None


def _public_evidence(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The checked citations as reported: only the citation keys, quotes
    clipped, so a report carries what was cited and nothing else."""
    out = []
    for it in items:
        if "turn" in it:
            row: Dict[str, Any] = {"turn": it["turn"]}
            if it.get("quote") is not None:
                row["quote"] = str(it["quote"])[:_QUOTE_MAX]
        elif "span_id" in it:
            row = {"span_id": it["span_id"]}
        else:
            row = {"event": it["event"], "field": it["field"]}
            if "value" in it:
                row["value"] = it["value"]
        out.append(row)
    return out


def _coerce(raw: Any, label: str) -> MetricResult:
    if isinstance(raw, MetricResult):
        res = raw
    elif isinstance(raw, dict):
        unknown_keys = set(raw) - {"status", "evidence", "reason", "measured"}
        if unknown_keys:
            raise MetricError(
                f"custom metric {label} returned unknown key(s) {sorted(unknown_keys)}; "
                "return passed()/failed()/unknown() or a dict with status, "
                "evidence, reason, measured"
            )
        ev = raw.get("evidence") or ()
        if not isinstance(ev, (list, tuple)):
            raise MetricError(f"custom metric {label}: 'evidence' must be a list")
        res = MetricResult(raw.get("status"), tuple(ev), raw.get("reason"),
                           raw.get("measured"))
    else:
        raise MetricError(
            f"custom metric {label} returned {type(raw).__name__}; return "
            "hotato.metrics.passed(...), failed(...) or unknown(...) (a bare "
            "bool carries no evidence)"
        )
    if res.status not in _STATUSES:
        raise MetricError(
            f"custom metric {label}: status must be one of {_STATUSES}, got {res.status!r}"
        )
    if res.reason is not None and not isinstance(res.reason, str):
        raise MetricError(f"custom metric {label}: 'reason' must be a string")
    if res.measured is not None:
        if not isinstance(res.measured, dict):
            raise MetricError(f"custom metric {label}: 'measured' must be a mapping")
        try:
            json.dumps(res.measured, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise MetricError(
                f"custom metric {label}: 'measured' must be plain JSON values: {exc}"
            ) from exc
    return res


def _canonical(res: MetricResult) -> str:
    return json.dumps(
        {"status": res.status, "evidence": list(res.evidence), "reason": res.reason,
         "measured": res.measured},
        sort_keys=True, default=repr,
    )


def _invoke(spec: MetricSpec, call: Call) -> Any:
    if spec.takes_params:
        return spec.func(call, call.params)
    return spec.func(call)


def run_metric(spec: MetricSpec, *, transcript: Any = None, spans: Any = None,
               timing: Any = None, params: Optional[Dict[str, Any]] = None
               ) -> Dict[str, Any]:
    """Run one metric against the call's data and return a checked outcome:
    ``{"status": PASS|FAIL|INCONCLUSIVE, "reason"?, "evidence", "measured"?}``.

    Missing ``needs`` -> INCONCLUSIVE without calling the metric. A
    deterministic metric is called twice on independent copies; different
    answers raise :class:`MetricError`. A pass with no evidence, or any
    result whose evidence does not match the call, becomes INCONCLUSIVE with
    the reason. An exception or malformed return raises :class:`MetricError`."""
    label = repr(spec.name)
    supplied = {"transcript": transcript, "spans": spans, "timing": timing}
    missing = [n for n in spec.needs if supplied[n] is None]
    if missing:
        noun = {"transcript": "transcript", "spans": "trace", "timing": "timing"}
        return {
            "status": "INCONCLUSIVE",
            "reason": (f"custom metric {spec.name} needs "
                       f"{' and '.join(noun[m] for m in missing)}, which was not "
                       "supplied; the metric was not run"),
            "evidence": [],
            "missing": missing,
        }

    def _once() -> Tuple[MetricResult, Call]:
        call = Call(transcript, spans, timing, params)
        try:
            raw = _invoke(spec, call)
        except MetricError:
            raise
        except Exception as exc:
            raise MetricError(
                f"custom metric {label} raised {type(exc).__name__}: {exc}"
            ) from exc
        return _coerce(raw, label), call

    res, call = _once()
    if not spec.judged:
        again, _ = _once()
        if _canonical(again) != _canonical(res):
            raise MetricError(
                f"custom metric {label} returned different results on two calls "
                "over the same input, so it is not deterministic; make it "
                "deterministic or declare it judged=True (rubric lane)"
            )

    status = {"pass": "PASS", "fail": "FAIL", "unknown": "INCONCLUSIVE"}[res.status]
    reason = (res.reason or "")[:_REASON_MAX] or None
    problems = [p for p in (_check_evidence(it, call, for_pass=status == "PASS")
                            for it in res.evidence) if p]
    out: Dict[str, Any] = {"status": status, "evidence": []}
    if problems:
        out["status"] = "INCONCLUSIVE"
        out["reason"] = (f"custom metric {spec.name} returned {res.status} but its "
                         f"evidence was not accepted: {problems[0]}")
        out["claimed_status"] = status
    elif status == "PASS" and not res.evidence:
        out["status"] = "INCONCLUSIVE"
        out["reason"] = (f"custom metric {spec.name} returned pass without evidence; "
                         "a pass needs at least one citation")
        out["claimed_status"] = "PASS"
    if "claimed_status" in out and out["claimed_status"] != "INCONCLUSIVE":
        # A downgraded FAIL no longer fails the run by default, so say so where
        # a CI log shows it rather than only inside the result.
        detail = problems[0] if problems else "no evidence cited"
        sys.stderr.write(
            f"hotato: warning: custom metric {spec.name} returned "
            f"{out['claimed_status']}, reported INCONCLUSIVE: {detail}\n"
        )
    else:
        out["evidence"] = _public_evidence(res.evidence)
        if reason:
            out["reason"] = reason
        elif status == "INCONCLUSIVE":
            out["reason"] = f"custom metric {spec.name} could not tell from this call"
    if res.measured is not None:
        out["measured"] = res.measured
    return out


# =========================================================================
# Built-in audio metric: the speech-quality proxy
# =========================================================================
#
# Deterministic signal measures over the same decoded audio the scorer reads,
# reported per channel: how much of the channel is clipped, how much is below
# the energy VAD gate, how loud its active frames are, and how wide their
# loudness spread is. A proxy for capture quality -- it never measures
# intelligibility, word content, or a listener's opinion score. Reuses the
# hardened WAV reader (``core._read_wav``), the reference framing
# (``_engine.audio.frame_rms`` / ``to_dbfs``), the reference energy VAD, the
# clipping counter (``trust._peak_and_clip``) and the nearest-rank percentile
# (``_stats.nearest_rank``), so every number is re-derivable by hand.

SPEECH_QUALITY_KIND = "speech-quality"

# (field, unit, description): the per-channel measures, in report order. The
# catalog (hotato.catalog) lists exactly these; a test pins that the report
# emits exactly these keys.
SPEECH_QUALITY_FIELDS: Tuple[Tuple[str, str, str], ...] = (
    ("clipping_ratio", "ratio",
     "share of samples at or above full scale (|x| >= 0.99)"),
    ("silence_ratio", "ratio",
     "share of frames whose level is below the channel's energy gate"),
    ("active_level_dbfs", "dBFS",
     "median level of the frames at or above the energy gate"),
    ("loudness_range_db", "dB",
     "95th minus 10th percentile level of the frames at or above the energy "
     "gate (nearest rank; unweighted frame RMS, not EBU R128 LRA)"),
)

# Fewer frames at or above the energy gate than this (0.2 s at the 10 ms
# reference hop) and the level and loudness-range percentiles are not reported.
# The gate is the energy VAD's own threshold (noise floor + rel_db, never below
# abs_gate_db); its hangover frames are not counted, so a pause bridged by the
# hangover never widens the loudness range.
SPEECH_QUALITY_MIN_ACTIVE_FRAMES = 20
LOUDNESS_RANGE_PERCENTILES = (0.10, 0.95)

SPEECH_QUALITY_NOTE = (
    "per-channel signal measures over energy frames: clipping_ratio is the "
    "share of samples at or above 0.99 of full scale; silence_ratio is the share of frames "
    "below the energy VAD gate level; active_level_dbfs is the median level "
    "of the frames at or above it; loudness_range_db is their 95th minus 10th "
    "percentile level. A capture-quality proxy: none of these measure intelligibility, "
    "word content, or a listener's opinion score."
)

_FEW_ACTIVE_REASON = (
    "fewer than {n} frames reached the energy VAD gate level, so there are "
    "too few active frames for a level percentile"
)


def speech_quality_channel(samples: Sequence[float], sample_rate: int, *,
                           channel: int, role: Optional[str] = None,
                           vad_params: Any = None, cfg: Any = None
                           ) -> Dict[str, Any]:
    """The speech-quality proxy for ONE channel's decoded samples (floats in
    [-1, 1]): the :data:`SPEECH_QUALITY_FIELDS` measures plus ``channel``,
    ``role``, ``duration_sec`` and ``active_frames`` (frames at or above the
    energy gate level). The two level fields are ``None`` with
    ``level_null_reason`` when fewer than
    :data:`SPEECH_QUALITY_MIN_ACTIVE_FRAMES` frames are active."""
    from . import _stats
    from ._engine.audio import frame_rms, to_dbfs
    from ._engine.score import ScoreConfig
    from ._engine.vad import VADParams, energy_vad
    from .trust import CLIP_PEAK_LIN, _peak_and_clip

    cfg = cfg or ScoreConfig()
    params = vad_params if vad_params is not None else VADParams()
    samples = list(samples)
    rms, hop = frame_rms(samples, sample_rate, cfg.frame_ms, cfg.hop_ms)
    n = len(rms)
    gate_db = energy_vad(rms, hop, params).threshold_db if rms else 0.0
    active_db = [d for d in to_dbfs(rms) if d >= gate_db]
    _, clipped = _peak_and_clip(samples, CLIP_PEAK_LIN) if samples else (0.0, 0.0)

    level = lra = None
    reason: Optional[str] = None
    if len(active_db) >= SPEECH_QUALITY_MIN_ACTIVE_FRAMES:
        lo_q, hi_q = LOUDNESS_RANGE_PERCENTILES
        level = round(_stats.nearest_rank(active_db, 0.5), 1)
        lra = round(_stats.nearest_rank(active_db, hi_q)
                    - _stats.nearest_rank(active_db, lo_q), 1)
    else:
        reason = _FEW_ACTIVE_REASON.format(n=SPEECH_QUALITY_MIN_ACTIVE_FRAMES)
    return {
        "channel": channel,
        "role": role,
        "duration_sec": round(len(samples) / sample_rate, 3) if sample_rate else 0.0,
        "active_frames": len(active_db),
        "clipping_ratio": round(clipped, 4),
        "silence_ratio": round((n - len(active_db)) / n, 4) if n else 1.0,
        "active_level_dbfs": level,
        "loudness_range_db": lra,
        "level_null_reason": reason,
    }


def speech_quality_report(path: str, *, caller_channel: int = 0,
                          agent_channel: int = 1, cfg: Any = None
                          ) -> Dict[str, Any]:
    """The speech-quality proxy for one WAV: every channel measured with
    :func:`speech_quality_channel`, in channel order. Decodes through
    ``core._read_wav`` (a corrupt or non-WAV file is the same clean
    ``ValueError`` ``run`` raises). On a recording with two or more channels
    the mapped caller and agent channels carry their role and are gated with
    the scorer's own caller/agent VAD parameters; a mono file still measures
    but carries no role (a mixed channel is nobody's channel)."""
    from ._engine.score import ScoreConfig
    from ._engine.vad import VADParams
    from .core import _read_wav

    cfg = cfg or ScoreConfig()
    signal = _read_wav(path)
    multi = signal.num_channels >= 2
    channels = []
    for idx in range(signal.num_channels):
        role: Optional[str] = None
        params = VADParams()
        if multi and idx == caller_channel:
            role, params = "caller", cfg.caller_vad
        elif multi and idx == agent_channel:
            role, params = "agent", cfg.agent_vad
        channels.append(speech_quality_channel(
            signal.get(idx), signal.sample_rate, channel=idx, role=role,
            vad_params=params, cfg=cfg))
    return {
        "tool": "hotato",
        "kind": SPEECH_QUALITY_KIND,
        "schema_version": "1",
        "source": os.path.basename(path),
        "sample_rate": signal.sample_rate,
        "note": SPEECH_QUALITY_NOTE,
        "fields": [{"field": f, "unit": u, "description": d}
                   for f, u, d in SPEECH_QUALITY_FIELDS],
        "channels": channels,
    }


def render_speech_quality_text(report: Dict[str, Any]) -> str:
    """The speech-quality report as a short text table, one row per channel."""
    def cell(v: Any, unit: str) -> str:
        if v is None:
            return "n/a"
        return f"{v:.4f}" if unit == "ratio" else f"{v:.1f}"

    lines = [f"speech-quality proxy: {report['source']} "
             f"({report['sample_rate']} Hz, {len(report['channels'])} channel(s))"]
    head = ["channel"] + [f for f, _, _ in SPEECH_QUALITY_FIELDS]
    rows = []
    for ch in report["channels"]:
        label = (f"{ch['role']} ch{ch['channel']}" if ch.get("role")
                 else f"ch{ch['channel']}")
        rows.append([label] + [cell(ch.get(f), u) for f, u, _ in SPEECH_QUALITY_FIELDS])
    widths = [max(len(r[i]) for r in [head] + rows) for i in range(len(head))]
    for r in [head] + rows:
        lines.append("  " + "  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    for ch in report["channels"]:
        if ch.get("level_null_reason"):
            lines.append(f"  ch{ch['channel']}: {ch['level_null_reason']}")
    lines.append(report["note"])
    return "\n".join(lines) + "\n"
