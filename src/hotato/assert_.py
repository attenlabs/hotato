"""``hotato assert``: the deterministic assertion engine (``assert.v1``).

This is the honesty wall made structural. Every assertion kind here --
``phrase``, ``pii``, ``policy``, ``tool_call``, ``outcome`` -- is 100%
deterministic: pure regex, checksum arithmetic, and span/dict lookups, never
a model call. Same inputs, same assertions file -> byte-identical results,
every time, offline. A ``judge`` kind (an LLM-scored rubric) is a separate,
quarantined capability that is NOT built here; this module's envelope always
reports ``summary.judge`` at ``{"pass": 0, "fail": 0}`` with a note saying so,
and NEVER emits a merged score, an ``overall_score``, or any blended
percentage across kinds -- by construction, not by convention.

Three layers:

* :func:`parse_assertions_yaml` / :func:`validate_assertions_doc` -- read an
  ``assertions.yaml`` (or an equivalent hand-built dict) into validated
  per-assertion specs. Malformed input (bad kind, missing required
  kind-specific field, a version this build does not support, an invalid
  regex) raises ``ValueError`` immediately -- validation runs before any
  assertion is evaluated, so a bad file never produces a partial result set.
  ``assertions.yaml`` is parsed with a small, dependency-free subset of YAML
  (block mappings/sequences, flow ``[...]``/``{...}`` collections, quoted or
  bare scalars, ``#`` comments): hotato's core stays zero third-party
  dependency, so no PyYAML is required. A document that is already valid
  JSON is also accepted directly (JSON is close enough to this YAML subset
  that machine-generated assertion files can just emit it).
* :func:`build_context` -- assembles the ``Context`` an assertion run is
  evaluated against: ``transcript`` (turns; role/text/start/end), ``spans``
  (``hotato.voice_trace.v1`` spans, read by :mod:`hotato.trace`), and
  ``timing`` (a run's scored events, read-only). A piece of context that was
  never supplied stays ``None`` (distinct from an empty list/dict that WAS
  supplied but happens to be empty) so an assertion whose required input is
  simply absent reports ``INCONCLUSIVE``, never a fabricated ``FAIL``.
* :func:`evaluate_assertion` / :func:`run_assertions` -- evaluate one (or a
  whole document's worth of) assertions against a ``Context``, producing the
  ``assert.v1`` envelope (schema: ``schema/assert.v1.json``). Exit-code
  convention (mirroring the rest of hotato: 0 pass / 1 fail / 2 usage error):
  under the default ``inconclusive_policy`` ``"report"`` the envelope's own
  ``exit_code`` is 1 if any assertion's deterministic status is ``FAIL``,
  else 0 -- an ``INCONCLUSIVE`` result (absent required input) never gates.
  A suite can opt into gating on missing input: ``"fail"`` makes
  ``INCONCLUSIVE`` gate like a ``FAIL`` (exit 1), ``"refuse"`` makes it exit 2
  (a refusal to return a verdict, precedence over a ``FAIL``); see
  :func:`envelope_from_results`. A malformed assertions document -- including
  a bad ``inconclusive_policy`` value -- raises ``ValueError`` before an
  envelope is ever built (the caller's existing exit-2 path, see
  :mod:`hotato.errors`).

``tool_call`` reads ONLY the ingested trace's spans, never transcript text
(a tool call absent from the ingested
trace is reported not-called, independent of whatever happened at runtime). ``pii`` never echoes the raw matched text anywhere in a result --
only a redacted transcript artifact and hit metadata (detector name, turn
index, role).
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass
from dataclasses import field as _dc_field
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import reply_runs
from .errors import (
    format_public_number as _fmt_public_number,
)
from .errors import (
    is_safe_bare_token as _is_safe_bare_token,
)
from .errors import (
    load_json_file as _load_json_file,
)
from .errors import (
    open_regular as _open_regular,
)

__all__ = [
    "SCHEMA",
    "Turn",
    "Context",
    "build_context",
    "load_transcript_file",
    "load_spans_file",
    "parse_assertions_yaml",
    "validate_assertions_doc",
    "KINDS",
    "RUBRIC_KINDS",
    "CUSTOM_KIND",
    "ALL_KINDS",
    "RESULT_DIMENSIONS",
    "DETECTOR_NAMES",
    "DETECTORS",
    "DEFAULT_POLICY_PACK",
    "load_policy_pack",
    "evaluate_assertion",
    "run_assertions",
    "run_assertions_from_yaml",
    "run_assertions_from_file",
    "envelope_from_results",
    "INCONCLUSIVE_POLICIES",
    "DEFAULT_INCONCLUSIVE_POLICY",
    "render_run_text",
    "build_init_stub",
    "render_assertions_yaml",
]

SCHEMA = "assert.v1"
SUPPORTED_DOC_VERSION = 1
# The deterministic assertion kinds -- the honesty wall. Every one of these is
# pure regex / checksum / span-lookup / state-query / string-match arithmetic,
# never a model call, so a result always carries ``deterministic: true`` and
# an INCONCLUSIVE result reflects ABSENT input, never a non-deterministic
# judgment. The original five (``phrase`` .. ``outcome``) are unchanged; the
# Phase-1 expanded kinds are additive.
#
#   phrase/pii/policy/outcome     -- read the transcript / timing (as before)
#   tool_call                     -- reads voice_trace.v1 tool spans (as before)
#   tool_result / tool_error      -- Authority 1: read tool spans' result/error
#   http_result                   -- Authority 1: read http_exchange spans
#   state / state_change          -- Authority 2: query a post-call state adapter
#   handoff / dtmf / termination  -- read the authenticated trace's spans
#   latency / timing_contract     -- numeric timing (trace latency_ms / a .hotato
#                                    timing contract re-verified via `contract verify`)
#   entity_accuracy               -- deterministic entity/string match vs a
#                                    supplied reference (NOT WER)
#   sequence / count              -- ordered / counted spans (or phrases). Read
#                                    ANY span_type generically, so the tool
#                                    lifecycle spans hotato.trace makes
#                                    first-class -- tool_timeout, tool_retry --
#                                    are queryable here without a new kind: a
#                                    `sequence` of tool_call -> tool_timeout ->
#                                    tool_retry -> tool_call, or a `count` of
#                                    tool_retry span_type, binds the zombie-tool
#                                    / double-fire failure class to real spans.
#   formula                       -- a boolean composite over OTHER named
#                                    assertions' results in the SAME run:
#                                    and/or/not with parentheses, plus a
#                                    weighted-sum >= threshold form. Parsed by
#                                    a small recursive-descent parser (never
#                                    eval()); references are checked up front
#                                    (unknown names and cycles are refused as
#                                    usage errors) and evaluated in dependency
#                                    order, so a formula reads only results
#                                    already produced in its own run.
#   order                         -- a transcript ordering check: the FIRST
#                                    turn matching the `before` regex must
#                                    precede the FIRST turn matching `after`
#                                    (optional `role` / `case_sensitive`). An
#                                    empty match set (either phrase never
#                                    matches) is a vacuous PASS, no transcript
#                                    is INCONCLUSIVE, and the wrong order is a
#                                    FAIL. Pure regex + index arithmetic over
#                                    the transcript, never a model call.
#
# Any assertion may additionally carry an optional ``when:`` precondition (an
# assertion id, or a list of ids). Unless every referenced assertion PASSed,
# the assertion is SKIPPED: an INCONCLUSIVE result with ``skipped: true`` and
# a reason naming the unmet precondition -- deterministic, never a guess.
# ``when`` references obey the same unknown-name/cycle refusal as ``formula``.
#
# HONESTY INVARIANT (structural): tool_result / tool_error / http_result /
# state / state_change (Authorities 1 & 2, listed in
# :data:`_AUTHORITY_1_2_KINDS`) read ONLY the authenticated trace spans / the
# state adapter -- never the transcript. An agent's spoken claim ("I issued
# the refund") can therefore never satisfy one of them; there is no model/LLM
# code path anywhere here.
KINDS = (
    "phrase", "pii", "policy", "tool_call", "outcome",
    "tool_result", "tool_error", "http_result", "state", "state_change",
    "handoff", "dtmf",
    "termination", "latency", "timing_contract", "entity_accuracy",
    "sequence", "count", "formula", "order",
)

# The judge lane's kinds -- NAMED so a conversation-test / assert document may
# reference them, but they do NOT run inside the deterministic assert.v1 lane:
# the real model-judge lives in the SEPARATE rubric lane (hotato.rubric), which
# emits deterministic:false rubric.v1 results with full provenance. When a
# rubric kind appears in a raw assert.v1 document its evaluator here routes it
# out honestly -- a deterministic INCONCLUSIVE pointing to the rubric lane,
# WITHOUT ever calling a model, so assert.v1's ``summary.judge`` stays the
# ``{"pass": 0, "fail": 0}`` quarantine and the deterministic guarantee holds.
RUBRIC_KINDS = ("human_rubric", "judge_rubric")

# A team's own metric, written as a plain Python function and loaded as a
# plugin (:mod:`hotato.metrics`). Kept OUT of :data:`KINDS` (the built-in
# deterministic wall) because its logic is the plugin author's, not hotato's:
# a ``custom`` assertion names a registered metric (``metric: <name>``, plus
# optional ``params``). A deterministic metric is evaluated here, after hotato
# has checked it returns the same answer twice on the same input and that its
# evidence matches the call; a judged metric is routed out to the rubric lane
# as INCONCLUSIVE, exactly like the rubric kinds below, so it can never count
# as a deterministic result.
CUSTOM_KIND = "custom"

# Every recognized assertion kind -- what ``validate_assertions_doc`` accepts
# and what the schema's ``result.kind`` enum lists.
ALL_KINDS = KINDS + (CUSTOM_KIND,) + RUBRIC_KINDS

# The five report DIMENSIONS a result may be TAGGED with (a grouping key for
# the per-dimension scorecard the report renders -- never a weight, never part
# of a blended score). The ``dimension`` on an assertion is OPTIONAL and
# propagates verbatim onto its result (see :func:`_base_result`), so an untagged
# assertion's result is byte-identical to before this existed. Defined here --
# and mirrored in ``hotato.conversation_test.REPORT_DIMENSIONS`` and
# ``hotato.report`` -- rather than imported: ``conversation_test`` imports FROM
# this module, so importing it back would close an import cycle.
RESULT_DIMENSIONS = ("outcome", "policy", "conversation", "speech", "reliability")

# The Authority 1 & 2 kinds: their evaluators are STRUCTURALLY unable to be
# satisfied by an agent's spoken claim, because they read the authenticated
# trace spans / the state adapter only, never the transcript, and never a
# model verdict. Named here so the invariant is testable by name.
_AUTHORITY_1_2_KINDS = frozenset(
    {"tool_result", "tool_error", "http_result", "state", "state_change"}
)

# How an INCONCLUSIVE result (a statement about ABSENT required input, never a
# non-deterministic judgment) gates the run's exit code. The default,
# ``"report"``, is exactly the historical behavior -- INCONCLUSIVE never
# forces a non-zero exit -- so an existing suite's exit code is unchanged when
# the policy is left unset. A CI/compliance suite that must NOT stay green on
# missing input opts into ``"fail"`` (INCONCLUSIVE gates like a FAIL) or
# ``"refuse"`` (INCONCLUSIVE refuses to return a verdict at all, exit 2).
INCONCLUSIVE_POLICIES = ("report", "fail", "refuse")
DEFAULT_INCONCLUSIVE_POLICY = "report"


def _validate_inconclusive_policy(value: Any, source: str) -> str:
    """Return ``value`` unchanged if it is one of :data:`INCONCLUSIVE_POLICIES`,
    else raise ``ValueError`` (the caller's usage-error / exit-2 path). Used
    both for the optional top-level ``inconclusive_policy`` key in an
    assertions document and for an explicit caller/CLI override."""
    if value not in INCONCLUSIVE_POLICIES:
        raise ValueError(
            f"{source}: 'inconclusive_policy' must be one of "
            f"{INCONCLUSIVE_POLICIES}, got {value!r}"
        )
    return value


# =========================================================================
# Context: transcript + spans + timing, read-only inputs to every evaluator
# =========================================================================

@dataclass
class Turn:
    """One transcript turn. ``role`` is the speaker label (``"caller"`` /
    ``"agent"`` / ``None`` for an undifferentiated single-track transcript).
    ``start``/``end`` are optional seconds, carried through for context only
    (no assertion kind here re-derives timing from them)."""

    role: Optional[str]
    text: str
    start: Optional[float] = None
    end: Optional[float] = None


@dataclass
class Context:
    """The evaluation context every assertion kind reads from.

    ``transcript`` is ``None`` when no transcript was ever supplied to
    :func:`build_context` (distinct from ``[]``, a transcript that WAS
    supplied and is genuinely empty -- e.g. a silent call). Same for
    ``spans``. ``timing`` defaults to ``None`` (no scored-events context).
    ``state_adapter`` (Authority 2, the post-call system of record) defaults
    to ``None`` -- a ``state``/``state_change`` assertion evaluated without
    one reports ``INCONCLUSIVE`` (no way to query state), never a guess.
    An evaluator that needs a piece of context which is ``None`` reports
    ``INCONCLUSIVE``, never a guessed ``PASS``/``FAIL``."""

    transcript: Optional[List[Dict[str, Any]]] = None
    spans: Optional[List[Dict[str, Any]]] = None
    timing: Any = None
    state_adapter: Any = None
    # Why `hotato check` refuses the recording. ``timing`` is then None: nothing
    # read from such a recording is a verdict.
    timing_refused: Optional[str] = None
    # A capture log the state kinds append to as a side effect of evaluation:
    # each determinate (PASS/FAIL) ``state`` / ``state_change`` read records the
    # query descriptor + the observed projection here, so the conversation
    # artifact can BIND that exact state evidence as a hashed child and later
    # re-prove which Authority-2 record produced the verdict. An INCONCLUSIVE
    # state read (no adapter / adapter error) queried no authority and appends
    # NOTHING. Not read by any evaluator; write-only provenance.
    state_evidence: List[Dict[str, Any]] = _dc_field(default_factory=list)


def _norm_turn(t: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "role": t.get("role"),
        "text": t.get("text"),      # None is a missing reply, "" a silent one
        "start": t.get("start"),
        "end": t.get("end"),
    }


def _turns_from_doc(doc: Any, source: str) -> List[Dict[str, Any]]:
    """Accept a plain list of turn dicts, or the ``{"segments": [...]}``
    shape :mod:`hotato.transcribe` / the MCP surface write (optionally
    nested one level under a ``"transcript"`` key, the shape a saved
    ``assert``-input envelope carries it at)."""
    if isinstance(doc, list):
        segs = doc
    elif isinstance(doc, dict):
        if isinstance(doc.get("segments"), list):
            segs = doc["segments"]
        elif isinstance(doc.get("transcript"), dict) and isinstance(
            doc["transcript"].get("segments"), list
        ):
            segs = doc["transcript"]["segments"]
        else:
            raise ValueError(
                f"{source!r}: expected a JSON array of transcript turns, or "
                "an object with a 'segments' list (the shape hotato's "
                "transcribe / MCP surfaces write); found neither"
            )
    else:
        raise ValueError(
            f"{source!r}: a transcript file must be a JSON array or object"
        )
    return [_norm_turn(s) for s in segs]


def load_transcript_file(path: str) -> List[Dict[str, Any]]:
    """Load a transcript from a JSON file: a plain array of ``{"role",
    "text", "start", "end"}`` turns, or the ``{"segments": [...]}`` shape
    already shipped by :mod:`hotato.transcribe` / the MCP surface. This is
    the ``--transcript FILE`` seam: ``hotato assert`` works fully without the
    optional ``[transcribe]`` extra, on any transcript an operator already
    has. Routed through :func:`hotato.errors.open_regular`, so a FIFO/named
    pipe path raises immediately instead of blocking forever."""
    doc = _load_json_file(path)
    return _turns_from_doc(doc, path)


def load_spans_file(path: str) -> List[Dict[str, Any]]:
    """Load ``hotato.voice_trace.v1`` spans from a ``voice_trace.jsonl`` file
    (the shape :func:`hotato.trace.ingest_otel` writes and a bundle's
    ``traces/voice_trace.jsonl`` carries). Read-only with respect to the
    trace; ``tool_call`` assertions read exactly these spans, never
    transcript text.

    ``trace`` is imported HERE, not at module level: ``trace.py`` imports
    ``contract``, which imports ``report``, which imports this module for
    ``SCHEMA`` -- a module-level ``from . import trace`` here would close
    that into an import cycle (contract -> report -> assert_ -> trace ->
    contract). Deferring it is the same fix ``contract.py`` already applies
    to its own ``assert_`` import (see its ``_bundle_trace_spans``)."""
    from . import trace as _trace

    vt = _trace.load_voice_trace_jsonl(path)
    return list(vt.get("spans") or [])


def build_context(
    *,
    transcript: Optional[Sequence[Dict[str, Any]]] = None,
    transcript_path: Optional[str] = None,
    spans: Optional[Sequence[Dict[str, Any]]] = None,
    trace_path: Optional[str] = None,
    timing: Any = None,
    state_adapter: Any = None,
) -> Context:
    """Build the :class:`Context` an assertion run is evaluated against.

    Exactly one of ``transcript`` (a ready list of turn dicts) or
    ``transcript_path`` (a JSON file, see :func:`load_transcript_file`) may
    be given; passing both is a ``ValueError``. Same for ``spans`` /
    ``trace_path`` (see :func:`load_spans_file`). ``timing`` is the scored
    run's events (``envelope.v1``'s ``events`` list, or a single event dict)
    passed straight through as read-only context for the ``outcome`` kind's
    ``field_present`` sub-predicate; hotato never recomputes it here.
    ``state_adapter`` (a :mod:`hotato.state_adapter` adapter, Authority 2) is
    the post-call system of record the ``state``/``state_change`` kinds query;
    omitting it leaves those kinds INCONCLUSIVE (no way to check state).

    Omitting BOTH members of a pair leaves that piece of context ``None``
    (absent), which every evaluator treats as INCONCLUSIVE rather than
    guessing a result -- so a caller that genuinely has no trace for this
    call should omit ``spans``/``trace_path`` entirely, not pass ``[]``
    (which means "a trace was ingested and it has zero spans")."""
    if transcript is not None and transcript_path is not None:
        raise ValueError(
            "pass either transcript or transcript_path to build_context, "
            "not both"
        )
    if spans is not None and trace_path is not None:
        raise ValueError(
            "pass either spans or trace_path to build_context, not both"
        )

    if transcript_path is not None:
        turns: Optional[List[Dict[str, Any]]] = load_transcript_file(transcript_path)
    elif transcript is not None:
        turns = [_norm_turn(dict(t)) for t in transcript]
    else:
        turns = None

    if trace_path is not None:
        span_list: Optional[List[Dict[str, Any]]] = load_spans_file(trace_path)
    elif spans is not None:
        span_list = [dict(s) for s in spans]
    else:
        span_list = None

    return Context(
        transcript=turns, spans=span_list, timing=timing,
        state_adapter=state_adapter,
    )


# =========================================================================
# A small, dependency-free YAML subset (block + flow), plus a JSON fast path
# =========================================================================

def _yaml_strip_comment(line: str) -> str:
    """Drop a trailing ``#`` comment (one starting the line or preceded by
    whitespace); text inside quotes is never treated as a comment. A quote
    mark inside an unquoted value (``don't``) is plain text and opens nothing."""
    out = []
    quote = None
    escaped = False  # the previous character was a backslash in double quotes
    quoted = False  # a quoted string has started in this value
    starts = True   # a value may start here, so a quote mark opens a string
    flow = False    # the value starts with [ or {
    keyed = False   # the key separator has been read
    prev_ws = True
    for i, ch in enumerate(line):
        if quote is not None:
            out.append(ch)
            if escaped:
                escaped = False
            elif quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            if quoted or starts:
                quote = ch
                quoted = True
            starts = False
            out.append(ch)
            prev_ws = False
            continue
        if ch == "#" and prev_ws:
            break
        out.append(ch)
        prev_ws = ch in (" ", "\t")
        if prev_ws:
            continue
        ends_word = line[i + 1:i + 2] in ("", " ", "\t")
        if starts and ch in "[{":
            flow = True
        separator = ch == ":" and ends_word and not flow and not keyed
        if separator:
            keyed = True
        if separator or (flow and ch in ":,[{"):
            quoted = False
            starts = True
        else:
            starts = starts and ch == "-" and ends_word
    return "".join(out)


def _yaml_scalar(raw: str) -> Any:
    """Coerce a bare YAML scalar to bool/null/int/float/string; a quoted
    string is returned verbatim (never coerced), except that ``''`` inside
    single quotes is one apostrophe."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1].replace("''", "'") if s[0] == "'" else s[1:-1]
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~", ""):
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    return s


class _FlowParser:
    """Recursive-descent parser for one flow collection (``[...]`` /
    ``{...}``), e.g. ``[{tool_called: issue_refund}, {phrase: "x", role:
    agent}]``. Bare (unquoted) tokens are allowed as both keys and scalar
    values (unlike strict JSON), matching plain YAML flow style."""

    def __init__(self, s: str):
        self.s = s
        self.i = 0
        self.n = len(s)

    def parse(self) -> Any:
        val = self._value()
        self._skip_ws()
        if self.i != self.n:
            raise ValueError(
                f"unexpected trailing content at position {self.i} in "
                f"{self.s!r}"
            )
        return val

    def _skip_ws(self) -> None:
        while self.i < self.n and self.s[self.i] in " \t":
            self.i += 1

    def _value(self) -> Any:
        self._skip_ws()
        if self.i >= self.n:
            return None
        c = self.s[self.i]
        if c == "[":
            return self._list()
        if c == "{":
            return self._dict()
        raw = self._token(",}]")
        return _yaml_scalar(raw)

    def _token(self, stop_chars: str) -> str:
        self._skip_ws()
        if self.i < self.n and self.s[self.i] in ("'", '"'):
            quote = self.s[self.i]
            self.i += 1
            start = self.i
            while self.i < self.n:
                if quote == "'" and self.s.startswith("''", self.i):
                    self.i += 2
                elif self.s[self.i] == quote:
                    break
                else:
                    self.i += 1
            if self.i >= self.n:
                raise ValueError(f"unterminated quote in {self.s!r}")
            text = self.s[start:self.i]
            self.i += 1
            return text.replace("''", "'") if quote == "'" else text
        start = self.i
        while self.i < self.n and self.s[self.i] not in stop_chars:
            self.i += 1
        return self.s[start:self.i].rstrip()

    def _list(self) -> list:
        self.i += 1  # "["
        out: list = []
        self._skip_ws()
        if self.i < self.n and self.s[self.i] == "]":
            self.i += 1
            return out
        while True:
            out.append(self._value())
            self._skip_ws()
            if self.i >= self.n:
                raise ValueError(f"unterminated '[' in {self.s!r}")
            if self.s[self.i] == ",":
                self.i += 1
                self._skip_ws()
                continue
            if self.s[self.i] == "]":
                self.i += 1
                break
            raise ValueError(
                f"expected ',' or ']' at position {self.i} in {self.s!r}"
            )
        return out

    def _dict(self) -> dict:
        self.i += 1  # "{"
        out: dict = {}
        self._skip_ws()
        if self.i < self.n and self.s[self.i] == "}":
            self.i += 1
            return out
        while True:
            key = self._token(":,}]").strip()
            self._skip_ws()
            if self.i >= self.n or self.s[self.i] != ":":
                raise ValueError(f"expected ':' after key {key!r} in {self.s!r}")
            self.i += 1
            value = self._value()
            out[key] = value
            self._skip_ws()
            if self.i >= self.n:
                raise ValueError(f"unterminated '{{' in {self.s!r}")
            if self.s[self.i] == ",":
                self.i += 1
                self._skip_ws()
                continue
            if self.s[self.i] == "}":
                self.i += 1
                break
            raise ValueError(
                f"expected ',' or '}}' at position {self.i} in {self.s!r}"
            )
        return out


def _parse_flow(text: str) -> Any:
    return _FlowParser(text).parse()


def _yaml_split_key(content: str) -> Tuple[str, str, str]:
    """Split ``"key: value"`` on the first unquoted ``:`` that ends the text or
    has whitespace after it; the ``:`` in ``http://x`` or ``10:30`` is plain
    text. Returns ``(content, "", "")`` when there is none, or when the text is
    a flow collection (``{a: 1}``)."""
    if content[:1] in ("[", "{"):
        return content, "", ""
    quote = None
    for idx, ch in enumerate(content):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch == ":" and content[idx + 1:idx + 2] in ("", " ", "\t"):
            return content[:idx], ":", content[idx + 1:]
    return content, "", ""


def _yaml_value(text: str) -> Any:
    text = text.strip()
    if not text:
        return None
    if text[0] in "[{":
        return _parse_flow(text)
    return _yaml_scalar(text)


def _yaml_lines(text: str) -> List[Tuple[int, str, int]]:
    """Tokenize into ``(indent, content, lineno)``, dropping blank lines and
    ``#`` comments. Tab indentation is refused (matches YAML)."""
    out = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        lead = raw[: len(raw) - len(raw.lstrip(" \t"))]
        if "\t" in lead:
            raise ValueError(
                f"line {lineno}: tab indentation is not allowed; use spaces"
            )
        stripped = _yaml_strip_comment(raw)
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        content = stripped[indent:].rstrip()
        out.append((indent, content, lineno))
    return out


def _is_seq_item(content: str) -> bool:
    return content == "-" or content.startswith("- ")


def _yaml_parse_block(
    lines: List[Tuple[int, str, int]], i: int, min_indent: int
) -> Tuple[Any, int]:
    """Parse a mapping or sequence starting at ``lines[i]`` (whose own
    indent must be ``>= min_indent``); returns ``(value, next_i)``. Empty
    (``i`` at end, or insufficiently indented) yields ``(None, i)``."""
    if i >= len(lines) or lines[i][0] < min_indent:
        return None, i
    indent = lines[i][0]
    if _is_seq_item(lines[i][1]):
        return _yaml_parse_sequence(lines, i, indent)
    return _yaml_parse_mapping(lines, i, indent)


def _yaml_parse_nested(
    lines: List[Tuple[int, str, int]], i: int, key_col: int
) -> Tuple[Any, int]:
    """Parse the block value of a ``key:`` that starts at column ``key_col``.
    It is indented deeper, except that the ``-`` of a list may also stand
    right under the key."""
    if i < len(lines) and lines[i][0] == key_col and _is_seq_item(lines[i][1]):
        return _yaml_parse_sequence(lines, i, key_col)
    return _yaml_parse_block(lines, i, key_col + 1)


def _yaml_parse_sequence(
    lines: List[Tuple[int, str, int]], i: int, indent: int
) -> Tuple[list, int]:
    out: list = []
    while i < len(lines) and lines[i][0] == indent and _is_seq_item(lines[i][1]):
        content, lineno = lines[i][1], lines[i][2]
        after_dash = content[1:]
        rest = after_dash.lstrip(" ")
        spaces = len(after_dash) - len(rest)
        child_col = indent + 1 + spaces

        if rest == "":
            value, i = _yaml_parse_block(lines, i + 1, indent + 1)
            out.append(value)
            continue
        if _is_seq_item(rest):
            raise ValueError(
                f"line {lineno}: nested inline sequences are not supported"
            )

        key, sep, val = _yaml_split_key(rest)
        if not sep:
            out.append(_yaml_value(rest))
            i += 1
            continue

        mapping: Dict[str, Any] = {}
        key = key.strip()
        valtext = val.strip()
        i += 1
        if valtext:
            mapping[key] = _yaml_value(valtext)
        else:
            nested, i = _yaml_parse_nested(lines, i, child_col)
            mapping[key] = nested
        while (
            i < len(lines)
            and lines[i][0] == child_col
            and not _is_seq_item(lines[i][1])
        ):
            k2, s2, v2 = _yaml_split_key(lines[i][1])
            if not s2:
                raise ValueError(f"line {lines[i][2]}: expected 'key: value'")
            k2 = k2.strip()
            v2 = v2.strip()
            i += 1
            if v2:
                mapping[k2] = _yaml_value(v2)
            else:
                nested, i = _yaml_parse_nested(lines, i, child_col)
                mapping[k2] = nested
        out.append(mapping)
    return out, i


def _yaml_parse_mapping(
    lines: List[Tuple[int, str, int]], i: int, indent: int
) -> Tuple[dict, int]:
    out: Dict[str, Any] = {}
    while i < len(lines) and lines[i][0] == indent and not _is_seq_item(lines[i][1]):
        key, sep, val = _yaml_split_key(lines[i][1])
        if not sep:
            raise ValueError(
                f"line {lines[i][2]}: expected 'key: value' or 'key:', got "
                f"{lines[i][1]!r}"
            )
        key = key.strip()
        valtext = val.strip()
        i += 1
        if valtext:
            out[key] = _yaml_value(valtext)
        else:
            nested, i = _yaml_parse_nested(lines, i, indent)
            out[key] = nested
    return out, i


def parse_assertions_yaml(text: str) -> Any:
    """Parse an ``assertions.yaml`` document.

    A document that is already valid JSON (starts with ``{`` or ``[`` and
    parses as such) is accepted directly. Otherwise it is parsed with a
    small, dependency-free subset of YAML: block mappings/sequences, flow
    ``[...]``/``{...}`` collections, quoted or bare scalars, ``#`` comments.
    Hotato's core carries no third-party runtime dependency (PyYAML
    included), so this stays zero-install regardless of what happens to be
    importable. Raises ``ValueError`` on anything outside the subset or a
    malformed line -- this is the caller's usage-error / exit-2 path."""
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            pass  # fall through to the YAML-subset parser below

    lines = _yaml_lines(text)
    if not lines:
        raise ValueError("assertions file is empty")
    doc, i = _yaml_parse_block(lines, 0, 0)
    if i != len(lines):
        raise ValueError(f"line {lines[i][2]}: unexpected indentation")
    return doc


# =========================================================================
# The ``formula`` expression parser: a tiny recursive-descent parser over
# OTHER assertions' ids -- ``and`` / ``or`` / ``not`` with parentheses, plus
# a weighted-sum comparison (``0.6*a + 0.4*b >= 0.5``). Never eval(): the
# expression is tokenized and parsed into a plain tuple AST here, and the
# AST is walked with ordinary Python below. Deterministic by construction.
# =========================================================================

_FORMULA_KEYWORDS = ("and", "or", "not")
_FORMULA_NUM_RE = re.compile(r"\d+(?:\.\d+)?|\.\d+")
# A referencable assertion id, as the formula grammar sees it: a bare token
# starting with a letter/underscore (so a leading digit is always a WEIGHT,
# never an id) over the id characters hotato assertion files use in practice.
_FORMULA_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*")


def _formula_tokens(aid: str, expr: str) -> List[Tuple[str, Any, int]]:
    """Tokenize a formula expression into ``(type, value, position)`` tuples.
    Types: ``name`` (a referenced assertion id), ``num`` (a float weight or
    threshold), the keywords ``and``/``or``/``not``, and the single-purpose
    operators ``( ) + * >=``. Anything else raises ``ValueError`` (the
    caller's usage-error / exit-2 path)."""
    tokens: List[Tuple[str, Any, int]] = []
    i, n = 0, len(expr)
    while i < n:
        ch = expr[i]
        if ch in " \t":
            i += 1
            continue
        if ch in "()+*":
            tokens.append((ch, ch, i))
            i += 1
            continue
        if expr.startswith(">=", i):
            tokens.append((">=", ">=", i))
            i += 2
            continue
        m = _FORMULA_NUM_RE.match(expr, i)
        if m:
            end = m.end()
            if end < n and (expr[end].isalnum() or expr[end] in "_.-"):
                raise ValueError(
                    f"assertion {aid!r} (formula): a referenced assertion id "
                    f"must start with a letter or underscore, got "
                    f"{expr[i:]!r} at position {i} in expr {expr!r}"
                )
            tokens.append(("num", float(m.group(0)), i))
            i = end
            continue
        m = _FORMULA_NAME_RE.match(expr, i)
        if m:
            word = m.group(0)
            kind = word if word in _FORMULA_KEYWORDS else "name"
            tokens.append((kind, word, i))
            i = m.end()
            continue
        raise ValueError(
            f"assertion {aid!r} (formula): unexpected character {ch!r} at "
            f"position {i} in expr {expr!r}"
        )
    return tokens


class _FormulaParser:
    """Recursive-descent parser for one formula expression. Grammar
    (loosest-binding first)::

        expr    := or
        or      := and ("or" and)*
        and     := unary ("and" unary)*
        unary   := "not" unary | primary
        primary := "(" expr ")" | weighted | NAME
        weighted:= term ("+" term)* ">=" NUMBER
        term    := NUMBER "*" NAME | NAME        # a bare NAME weighs 1

    A ``NAME`` resolves to another assertion's result in the same run
    (PASS -> true, FAIL -> false; an INCONCLUSIVE reference makes the whole
    formula INCONCLUSIVE at evaluation). The AST is plain tuples:
    ``("name", id)``, ``("not", node)``, ``("and"|"or", [nodes])``,
    ``("wsum", [(weight, id), ...], threshold)``."""

    def __init__(self, aid: str, expr: str):
        self.aid = aid
        self.expr = expr
        self.tokens = _formula_tokens(aid, expr)
        self.i = 0

    def _err(self, msg: str) -> None:
        raise ValueError(
            f"assertion {self.aid!r} (formula): {msg} in expr {self.expr!r}"
        )

    def _peek(self) -> Optional[Tuple[str, Any, int]]:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def _take(self) -> Tuple[str, Any, int]:
        tok = self._peek()
        if tok is None:
            self._err("expression ended unexpectedly")
        self.i += 1
        return tok

    def parse(self) -> Tuple:
        if not self.tokens:
            self._err("'expr' is empty")
        node = self._or()
        trailing = self._peek()
        if trailing is not None:
            self._err(
                f"unexpected {trailing[1]!r} at position {trailing[2]}"
            )
        return node

    def _or(self) -> Tuple:
        parts = [self._and()]
        while self._peek() is not None and self._peek()[0] == "or":
            self._take()
            parts.append(self._and())
        return parts[0] if len(parts) == 1 else ("or", parts)

    def _and(self) -> Tuple:
        parts = [self._unary()]
        while self._peek() is not None and self._peek()[0] == "and":
            self._take()
            parts.append(self._unary())
        return parts[0] if len(parts) == 1 else ("and", parts)

    def _unary(self) -> Tuple:
        tok = self._peek()
        if tok is not None and tok[0] == "not":
            self._take()
            return ("not", self._unary())
        return self._primary()

    def _primary(self) -> Tuple:
        tok = self._peek()
        if tok is None:
            self._err("expression ended unexpectedly")
        if tok[0] == "(":
            self._take()
            node = self._or()
            closing = self._peek()
            if closing is None or closing[0] != ")":
                self._err(f"missing ')' for '(' at position {tok[2]}")
            self._take()
            return node
        if tok[0] == "num":
            return self._weighted(first=None)
        if tok[0] == "name":
            self._take()
            nxt = self._peek()
            if nxt is not None and nxt[0] in ("+", ">="):
                return self._weighted(first=(1.0, tok[1]))
            if nxt is not None and nxt[0] == "*":
                self._err(
                    "a weighted term is written weight*name (for example "
                    f"0.5*{tok[1]}), got {tok[1]!r} followed by '*'"
                )
            return ("name", tok[1])
        self._err(f"unexpected {tok[1]!r} at position {tok[2]}")

    def _weighted(self, first: Optional[Tuple[float, str]]) -> Tuple:
        terms = [first] if first is not None else [self._term()]
        while self._peek() is not None and self._peek()[0] == "+":
            self._take()
            terms.append(self._term())
        cmp_tok = self._peek()
        if cmp_tok is None or cmp_tok[0] != ">=":
            self._err("a weighted sum must be compared with '>= threshold'")
        self._take()
        thr = self._peek()
        if thr is None or thr[0] != "num":
            self._err("'>=' must be followed by a numeric threshold")
        self._take()
        return ("wsum", terms, thr[1])

    def _term(self) -> Tuple[float, str]:
        tok = self._peek()
        if tok is not None and tok[0] == "num":
            self._take()
            star = self._peek()
            if star is None or star[0] != "*":
                self._err(
                    f"a weight must be followed by '*name' (for example "
                    f"{_fmt_public_number(tok[1])}*some-assertion-id)"
                )
            self._take()
            name = self._peek()
            if name is None or name[0] != "name":
                self._err("'*' must be followed by an assertion id")
            self._take()
            return (tok[1], name[1])
        if tok is not None and tok[0] == "name":
            self._take()
            return (1.0, tok[1])
        self._err("expected a weighted term (weight*name, or a bare name)")


def _formula_ast_refs(node: Tuple, out: List[str]) -> None:
    t = node[0]
    if t == "name":
        out.append(node[1])
    elif t == "not":
        _formula_ast_refs(node[1], out)
    elif t in ("and", "or"):
        for child in node[1]:
            _formula_ast_refs(child, out)
    elif t == "wsum":
        for _w, name in node[1]:
            out.append(name)


def _parse_formula(aid: str, expr: str) -> Tuple[Tuple, List[str]]:
    """Parse ``expr`` into ``(ast, refs)``: the tuple AST plus the referenced
    assertion ids, deduplicated in first-reference order. Raises ``ValueError``
    (naming the assertion and the position) on any malformed expression."""
    ast = _FormulaParser(aid, expr).parse()
    seen: List[str] = []
    raw: List[str] = []
    _formula_ast_refs(ast, raw)
    for name in raw:
        if name not in seen:
            seen.append(name)
    return ast, seen


def _formula_truth(node: Tuple, passed: Dict[str, bool]) -> bool:
    """Walk a formula AST against ``passed`` (referenced id -> PASSed?).
    Pure dict lookups and arithmetic; every reference is determinate by the
    time this runs (an INCONCLUSIVE reference is routed out before). The
    weighted sum is accumulated in the expression's own term order, so the
    result is bit-stable across runs."""
    t = node[0]
    if t == "name":
        return passed[node[1]]
    if t == "not":
        return not _formula_truth(node[1], passed)
    if t == "and":
        return all(_formula_truth(child, passed) for child in node[1])
    if t == "or":
        return any(_formula_truth(child, passed) for child in node[1])
    total = 0.0
    for weight, name in node[1]:
        if passed[name]:
            total += weight
    return total >= node[2]


# =========================================================================
# Assertion-document validation (malformed input -> ValueError, exit 2)
# =========================================================================

_PHRASE_POSITIONS = ("first", "last", "any")
_ARG_MATCHERS = ("args_subset", "args_equal", "args_match")
DETECTOR_NAMES = ("ssn", "card_luhn", "email", "phone")
# Only constrain rule syntax. Keys in application data (subsets, filters,
# expected state, plugin params, etc.) belong to the caller.
_RULE_FIELDS = {
    "phrase": {"regex", "role", "position", "absent", "case_sensitive"},
    "pii": {"detectors", "mode"},
    "policy": {"pack", "pack_path", "rule_ids"},
    "tool_call": {"name", *_ARG_MATCHERS, "count", "require_order", "never_before"},
    "outcome": {"all_of", "any_of"},
    "tool_result": {"name", "args_subset", "result_subset"},
    "tool_error": {"name", "absent", "error_matches"},
    "http_result": {"method", "url_matches", "status", "response_subset"},
    "state": {"resource", "filters", "expect"},
    "state_change": {"resource", "filters", "field", "from", "to", "changed"},
    "handoff": {"to", "absent"},
    "dtmf": {"digits", "absent"},
    "termination": {"reason", "by", "absent"},
    "latency": {"tool", "span_type", "field", "max", "max_ms"},
    "timing_contract": {"bundle"},
    "entity_accuracy": {"reference", "require", "case_sensitive"},
    "sequence": {"steps"},
    "count": {"span_type", "tool", "phrase", "role", "count"},
    "formula": {"expr"},
    "order": {"before", "after", "role", "case_sensitive"},
    CUSTOM_KIND: {"metric", "params"},
    **dict.fromkeys(RUBRIC_KINDS, {"rubric", "criterion", "evidence", "response", "examples",
                                  "evaluation", "review"}),
}


def _check_fields(aid, kind, obj, allowed):
    for key in obj:
        if key not in allowed:
            from difflib import get_close_matches
            matches = get_close_matches(key, allowed, n=1) if isinstance(key, str) else []
            hint = f"; did you mean {matches[0]!r}?" if matches else ""
            raise ValueError(f"assertion {aid!r} ({kind}): unknown field {key!r}{hint}")


_OUTCOME_PRED_KEYS = ("tool_called", "phrase", "field_present")


def _validate_outcome_predicate(aid: str, p: Any) -> None:
    if not isinstance(p, dict):
        raise ValueError(
            f"assertion {aid!r} (outcome): each predicate must be a mapping"
        )
    _check_fields(aid, "outcome", p, (*_OUTCOME_PRED_KEYS, "role"))
    present = [k for k in _OUTCOME_PRED_KEYS if k in p]
    if len(present) != 1:
        raise ValueError(
            f"assertion {aid!r} (outcome): each predicate must have exactly "
            f"one of {_OUTCOME_PRED_KEYS}, got {sorted(p.keys())}"
        )
    field = present[0]
    value = p[field]
    if not isinstance(value, str) or not value:
        raise ValueError(
            f"assertion {aid!r} (outcome): {field!r} must be a non-empty string"
        )
    if "role" in p and not isinstance(p["role"], str):
        raise ValueError(
            f"assertion {aid!r} (outcome): predicate 'role' must be a string"
        )
    if field == "phrase":
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(
                f"assertion {aid!r} (outcome): invalid phrase regex {value!r}: {exc}"
            ) from exc


def _validate_kind_fields(aid: str, kind: str, item: Dict[str, Any]) -> None:
    _check_fields(aid, kind, item, _RULE_FIELDS[kind] | {
        "id", "kind", "dimension", "when", "description", "note", "notes", "comment"})
    if kind == "phrase":
        regex = item.get("regex")
        if not isinstance(regex, str) or not regex:
            raise ValueError(
                f"assertion {aid!r} (phrase): 'regex' is required and must "
                "be a non-empty string"
            )
        try:
            re.compile(regex)
        except re.error as exc:
            raise ValueError(
                f"assertion {aid!r} (phrase): invalid regex {regex!r}: {exc}"
            ) from exc
        position = item.get("position", "any")
        if position not in _PHRASE_POSITIONS:
            raise ValueError(
                f"assertion {aid!r} (phrase): 'position' must be one of "
                f"{_PHRASE_POSITIONS}, got {position!r}"
            )
        role = item.get("role")
        if role is not None and not isinstance(role, str):
            raise ValueError(f"assertion {aid!r} (phrase): 'role' must be a string")
        for flag in ("absent", "case_sensitive"):
            if flag in item and not isinstance(item[flag], bool):
                raise ValueError(
                    f"assertion {aid!r} (phrase): {flag!r} must be a boolean"
                )

    elif kind == "pii":
        detectors = item.get("detectors")
        if not isinstance(detectors, list) or not detectors:
            raise ValueError(
                f"assertion {aid!r} (pii): 'detectors' must be a non-empty list"
            )
        for d in detectors:
            if d not in DETECTOR_NAMES:
                raise ValueError(
                    f"assertion {aid!r} (pii): unknown detector {d!r}; "
                    f"supported: {DETECTOR_NAMES}"
                )
        if item.get("mode") != "must_not_leak":
            raise ValueError(
                f"assertion {aid!r} (pii): 'mode' must be 'must_not_leak' "
                f"(got {item.get('mode')!r})"
            )

    elif kind == "policy":
        pack = item.get("pack")
        pack_path = item.get("pack_path")
        if pack is not None and pack_path is not None:
            raise ValueError(
                f"assertion {aid!r} (policy): pass either 'pack' or "
                "'pack_path', not both"
            )
        if pack is not None and not isinstance(pack, str):
            raise ValueError(f"assertion {aid!r} (policy): 'pack' must be a string")
        if pack_path is not None and not isinstance(pack_path, str):
            raise ValueError(
                f"assertion {aid!r} (policy): 'pack_path' must be a string"
            )
        rule_ids = item.get("rule_ids")
        if rule_ids is not None and (
            not isinstance(rule_ids, list) or not all(isinstance(r, str) for r in rule_ids)
        ):
            raise ValueError(
                f"assertion {aid!r} (policy): 'rule_ids' must be a list of strings"
            )

    elif kind == "tool_call":
        if not any(k in item for k in ("name", "require_order", "never_before")):
            raise ValueError(
                f"assertion {aid!r} (tool_call): at least one of 'name', "
                "'require_order', 'never_before' is required"
            )
        where = f"assertion {aid!r} (tool_call)"
        if "name" in item and not (isinstance(item["name"], str) and item["name"].strip()):
            raise ValueError(f"{where}: 'name' must be a non-empty string")
        modes = [k for k in _ARG_MATCHERS if k in item]
        if (modes or "count" in item) and "name" not in item:
            raise ValueError(f"{where}: count and argument checks require 'name'")
        if len(modes) > 1:
            raise ValueError(f"{where}: choose one of args_subset, args_equal, args_match")
        if modes and not isinstance(item[modes[0]], dict):
            raise ValueError(f"{where}: '{modes[0]}' must be a mapping")
        if "args_match" in item:
            if not item["args_match"]:
                raise ValueError(f"{where}: args_match needs at least one field")
            for key, pattern in item["args_match"].items():
                if not isinstance(pattern, str) or not pattern:
                    raise ValueError(f"{where}: args_match.{key} needs a regex string")
                try:
                    re.compile(pattern)
                except (re.error, OverflowError, RecursionError) as exc:
                    raise ValueError(f"{where}: invalid args_match.{key} regex: {exc}") from exc
        if "require_order" in item:
            ro = item["require_order"]
            if not isinstance(ro, list) or not ro or not all(
                isinstance(x, str) and x.strip() for x in ro
            ):
                raise ValueError(
                    f"assertion {aid!r} (tool_call): 'require_order' must be "
                    "a non-empty list of tool-name strings"
                )
        if "never_before" in item:
            nb = item["never_before"]
            if not isinstance(nb, dict) or "tool" not in nb or "until" not in nb:
                raise ValueError(
                    f"assertion {aid!r} (tool_call): 'never_before' must be "
                    "a mapping with 'tool' and 'until'"
                )
            _check_fields(aid, kind, nb, {"tool", "until"})
            if not all(isinstance(x, str) and x.strip() for x in nb.values()):
                raise ValueError(f"{where}: never_before needs non-empty tool names")
        if "count" in item:
            _validate_count_spec(aid, kind, item["count"])

    elif kind == "outcome":
        all_of = item.get("all_of")
        any_of = item.get("any_of")
        if all_of is None and any_of is None:
            raise ValueError(
                f"assertion {aid!r} (outcome): one of 'all_of'/'any_of' is required"
            )
        for field_name, preds in (("all_of", all_of), ("any_of", any_of)):
            if preds is None:
                continue
            if not isinstance(preds, list) or not preds:
                raise ValueError(
                    f"assertion {aid!r} (outcome): {field_name!r} must be a "
                    "non-empty list"
                )
            for p in preds:
                _validate_outcome_predicate(aid, p)

    else:
        # The Phase-1 expanded kinds (and the quarantined rubric kinds). Kept in
        # a separate function so the original five branches above stay exactly
        # as they were.
        _validate_expanded_kind_fields(aid, kind, item)


def _is_number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _validate_count_spec(aid: str, kind: str, c: Any) -> None:
    if isinstance(c, dict):
        _check_fields(aid, kind, c, {"min", "max"})
    if isinstance(c, bool) or (
        not isinstance(c, int)
        and not (isinstance(c, dict) and any(k in c for k in ("min", "max")))
    ):
        raise ValueError(
            f"assertion {aid!r} ({kind}): 'count' must be an integer or a "
            "{min, max} mapping"
        )
    bounds = c if isinstance(c, dict) else {"min": c}
    if any(type(v) is not int or v < 0 for v in bounds.values()) or (
        "max" in bounds and bounds.get("min", 0) > bounds["max"]
    ):
        raise ValueError(f"assertion {aid!r} ({kind}): count needs non-negative integers, min <= max")


def _validate_expanded_kind_fields(aid: str, kind: str, item: Dict[str, Any]) -> None:
    """Up-front field validation for the Phase-1 expanded deterministic kinds
    (and a no-op accept for the quarantined ``human_rubric``/``judge_rubric``
    kinds, whose shape is validated when the rubric engine lands in Phase 3).
    A malformed field is the caller's usage error (``ValueError`` -> exit 2),
    raised before any assertion is evaluated -- exactly like the original five
    kinds."""
    if kind in ("tool_result", "tool_error"):
        if not isinstance(item.get("name"), str) or not item["name"]:
            raise ValueError(
                f"assertion {aid!r} ({kind}): 'name' is required and must be a "
                "non-empty tool-name string"
            )
        if kind == "tool_result" and "result_subset" in item and not isinstance(
            item["result_subset"], dict
        ):
            raise ValueError(
                f"assertion {aid!r} (tool_result): 'result_subset' must be a mapping"
            )
        if kind == "tool_result" and "args_subset" in item and not isinstance(item["args_subset"], dict):
            raise ValueError(f"assertion {aid!r} (tool_result): 'args_subset' must be a mapping")
        if kind == "tool_error" and "error_matches" in item:
            em = item["error_matches"]
            if not isinstance(em, str) or not em:
                raise ValueError(
                    f"assertion {aid!r} (tool_error): 'error_matches' must be a "
                    "non-empty regex string"
                )
            try:
                re.compile(em)
            except re.error as exc:
                raise ValueError(
                    f"assertion {aid!r} (tool_error): invalid regex {em!r}: {exc}"
                ) from exc
        if "absent" in item and not isinstance(item["absent"], bool):
            raise ValueError(f"assertion {aid!r} ({kind}): 'absent' must be a boolean")

    elif kind == "http_result":
        method = item.get("method")
        if not isinstance(method, str) or not method.strip():
            raise ValueError(
                f"assertion {aid!r} (http_result): 'method' is required and "
                "must be a non-empty string"
            )
        url_matches = item.get("url_matches")
        if not isinstance(url_matches, str) or not url_matches:
            raise ValueError(
                f"assertion {aid!r} (http_result): 'url_matches' is required "
                "and must be a non-empty regex string"
            )
        try:
            re.compile(url_matches)
        except re.error as exc:
            raise ValueError(
                f"assertion {aid!r} (http_result): invalid regex "
                f"{url_matches!r}: {exc}"
            ) from exc
        status = item.get("status")
        statuses = status if isinstance(status, list) else [status]
        if status is None or not statuses or not all(
            isinstance(value, int) and not isinstance(value, bool)
            and 100 <= value <= 599 for value in statuses
        ):
            raise ValueError(
                f"assertion {aid!r} (http_result): 'status' must be an HTTP "
                "status integer or a non-empty list of HTTP status integers"
            )
        if "response_subset" in item and not isinstance(
            item["response_subset"], dict
        ):
            raise ValueError(
                f"assertion {aid!r} (http_result): 'response_subset' must be "
                "a mapping"
            )

    elif kind == "state":
        if not isinstance(item.get("resource"), str) or not item["resource"]:
            raise ValueError(
                f"assertion {aid!r} (state): 'resource' is required and must be "
                "a non-empty string"
            )
        if not isinstance(item.get("expect"), dict) or not item["expect"]:
            raise ValueError(
                f"assertion {aid!r} (state): 'expect' is required and must be a "
                "non-empty mapping of expected post-call fields"
            )
        for path in item["expect"]:
            if not isinstance(path, str) or not _STATE_PATH.fullmatch(path):
                raise ValueError(f"assertion {aid!r} (state): invalid field path {path!r}")
        if "filters" in item and not isinstance(item["filters"], dict):
            raise ValueError(f"assertion {aid!r} (state): 'filters' must be a mapping")

    elif kind == "state_change":
        if not isinstance(item.get("resource"), str) or not item["resource"]:
            raise ValueError(
                f"assertion {aid!r} (state_change): 'resource' is required and "
                "must be a non-empty string"
            )
        if not isinstance(item.get("field"), str) or not item["field"]:
            raise ValueError(
                f"assertion {aid!r} (state_change): 'field' is required and must "
                "be a non-empty string"
            )
        if not any(k in item for k in ("from", "to", "changed")):
            raise ValueError(
                f"assertion {aid!r} (state_change): at least one of 'from', 'to', "
                "'changed' is required (assert something about the delta)"
            )
        if "changed" in item and not isinstance(item["changed"], bool):
            raise ValueError(
                f"assertion {aid!r} (state_change): 'changed' must be a boolean"
            )
        if "filters" in item and not isinstance(item["filters"], dict):
            raise ValueError(
                f"assertion {aid!r} (state_change): 'filters' must be a mapping"
            )

    elif kind == "handoff":
        if "to" in item and not isinstance(item["to"], str):
            raise ValueError(f"assertion {aid!r} (handoff): 'to' must be a string")
        if "absent" in item and not isinstance(item["absent"], bool):
            raise ValueError(f"assertion {aid!r} (handoff): 'absent' must be a boolean")

    elif kind == "dtmf":
        d = item.get("digits")
        if not isinstance(d, str) or not d:
            raise ValueError(
                f"assertion {aid!r} (dtmf): 'digits' is required and must be a "
                "non-empty string of expected DTMF digits"
            )
        if "absent" in item and not isinstance(item["absent"], bool):
            raise ValueError(f"assertion {aid!r} (dtmf): 'absent' must be a boolean")

    elif kind == "termination":
        for f in ("reason", "by"):
            if f in item and not isinstance(item[f], str):
                raise ValueError(
                    f"assertion {aid!r} (termination): {f!r} must be a string"
                )
        if "absent" in item and not isinstance(item["absent"], bool):
            raise ValueError(
                f"assertion {aid!r} (termination): 'absent' must be a boolean"
            )

    elif kind == "latency":
        sources = [k for k in ("tool", "span_type", "field") if k in item]
        if len(sources) != 1:
            raise ValueError(
                f"assertion {aid!r} (latency): exactly one of 'tool', 'span_type', "
                f"'field' is required, got {sources}"
            )
        if "field" in item:
            if not isinstance(item["field"], str) or not item["field"]:
                raise ValueError(
                    f"assertion {aid!r} (latency): 'field' must be a non-empty "
                    "dotted-path string into the timing context"
                )
            if not _is_number(item.get("max")):
                raise ValueError(
                    f"assertion {aid!r} (latency): 'max' (a numeric threshold in "
                    "the field's own unit) is required with 'field'"
                )
        else:
            key = "tool" if "tool" in item else "span_type"
            if not isinstance(item[key], str) or not item[key]:
                raise ValueError(
                    f"assertion {aid!r} (latency): {key!r} must be a non-empty string"
                )
            if not _is_number(item.get("max_ms")):
                raise ValueError(
                    f"assertion {aid!r} (latency): 'max_ms' (a numeric millisecond "
                    f"threshold) is required with {key!r}"
                )

    elif kind == "timing_contract":
        if not isinstance(item.get("bundle"), str) or not item["bundle"]:
            raise ValueError(
                f"assertion {aid!r} (timing_contract): 'bundle' (a path to a "
                ".hotato bundle to re-verify) is required and must be a string"
            )

    elif kind == "entity_accuracy":
        ref = item.get("reference")
        if not isinstance(ref, dict) or not ref:
            raise ValueError(
                f"assertion {aid!r} (entity_accuracy): 'reference' is required and "
                "must be a non-empty mapping of entity name -> expected value"
            )
        if "require" in item and item["require"] not in ("all", "any"):
            raise ValueError(
                f"assertion {aid!r} (entity_accuracy): 'require' must be 'all' or "
                f"'any', got {item['require']!r}"
            )
        if "case_sensitive" in item and not isinstance(item["case_sensitive"], bool):
            raise ValueError(
                f"assertion {aid!r} (entity_accuracy): 'case_sensitive' must be a "
                "boolean"
            )

    elif kind == "sequence":
        steps = item.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError(
                f"assertion {aid!r} (sequence): 'steps' is required and must be a "
                "non-empty ordered list"
            )
        for i, st in enumerate(steps):
            if isinstance(st, dict):
                _check_fields(aid, kind, st, {"tool", "span_type"})
            if not isinstance(st, dict) or len(
                [k for k in ("span_type", "tool") if k in st]
            ) != 1:
                raise ValueError(
                    f"assertion {aid!r} (sequence): steps[{i}] must be a mapping "
                    "with exactly one of 'span_type' or 'tool'"
                )

    elif kind == "count":
        matchers = [k for k in ("span_type", "tool", "phrase") if k in item]
        if len(matchers) != 1:
            raise ValueError(
                f"assertion {aid!r} (count): exactly one of 'span_type', 'tool', "
                f"'phrase' is required, got {matchers}"
            )
        if "phrase" in item:
            phrase = item["phrase"]
            if not isinstance(phrase, str) or not phrase:
                raise ValueError(
                    f"assertion {aid!r} (count): 'phrase' must be a non-empty regex "
                    "string"
                )
            try:
                re.compile(phrase)
            except re.error as exc:
                raise ValueError(
                    f"assertion {aid!r} (count): invalid regex {phrase!r}: {exc}"
                ) from exc
        _validate_count_spec(aid, "count", item.get("count"))

    elif kind == "formula":
        expr = item.get("expr")
        if not isinstance(expr, str) or not expr.strip():
            raise ValueError(
                f"assertion {aid!r} (formula): 'expr' is required and must be "
                "a non-empty expression string over other assertion ids "
                "(and/or/not, parentheses, or a weighted sum '>= threshold')"
            )
        _parse_formula(aid, expr)  # syntax only; references are checked doc-wide

    elif kind == "order":
        for f in ("before", "after"):
            val = item.get(f)
            if not isinstance(val, str) or not val:
                raise ValueError(
                    f"assertion {aid!r} (order): {f!r} is required and must be "
                    "a non-empty regex string"
                )
            try:
                re.compile(val)
            except re.error as exc:
                raise ValueError(
                    f"assertion {aid!r} (order): invalid {f} regex {val!r}: {exc}"
                ) from exc
        role = item.get("role")
        if role is not None and not isinstance(role, str):
            raise ValueError(f"assertion {aid!r} (order): 'role' must be a string")
        if "case_sensitive" in item and not isinstance(item["case_sensitive"], bool):
            raise ValueError(
                f"assertion {aid!r} (order): 'case_sensitive' must be a boolean"
            )

    elif kind == CUSTOM_KIND:
        name = item.get("metric")
        if not isinstance(name, str) or not name:
            raise ValueError(
                f"assertion {aid!r} (custom): 'metric' is required and must be "
                "the name of a registered custom metric"
            )
        params = item.get("params")
        if params is not None and not isinstance(params, dict):
            raise ValueError(
                f"assertion {aid!r} (custom): 'params' (optional) must be a mapping"
            )
        # Resolving the name here (not at evaluation) keeps the up-front
        # contract: an unknown metric, or a plugin that fails to load, is a
        # usage error (exit 2) before any assertion has run.
        from . import metrics as _metrics

        _metrics.get_metric(name)

    elif kind in RUBRIC_KINDS:
        # The rubric-object shape is validated by the model-judge engine
        # (hotato.rubric.validate_rubric_object) in the SEPARATE rubric lane.
        # Accepted here so a conversation-test / assert document may reference
        # one; inside the deterministic assert.v1 lane its evaluator routes it
        # out as a deterministic INCONCLUSIVE pointing to the rubric lane, never
        # a guess and never a model call.
        return


def _validate_when_field(aid: str, item: Dict[str, Any]) -> None:
    """Shape-check an optional ``when:`` precondition (any kind may carry
    one): an assertion id string, or a non-empty list of id strings. The ids
    themselves are resolved doc-wide by :func:`_validate_references`."""
    if "when" not in item:
        return
    when = item["when"]
    refs = [when] if isinstance(when, str) else when
    if (
        not isinstance(refs, list)
        or not refs
        or not all(isinstance(r, str) and r for r in refs)
    ):
        raise ValueError(
            f"assertion {aid!r}: 'when' must be an assertion id string or a "
            "non-empty list of assertion id strings"
        )


def _when_refs(a: Dict[str, Any]) -> List[str]:
    when = a.get("when")
    if when is None:
        return []
    return [when] if isinstance(when, str) else list(when)


def _assertion_refs(a: Dict[str, Any]) -> List[str]:
    """Every other-assertion id this assertion depends on -- its ``when:``
    precondition ids plus, for a ``formula``, the ids its ``expr`` references
    -- deduplicated in first-reference order."""
    refs = list(_when_refs(a))
    if a.get("kind") == "formula":
        _ast, expr_refs = _parse_formula(a["id"], a["expr"])
        refs.extend(expr_refs)
    out: List[str] = []
    for r in refs:
        if r not in out:
            out.append(r)
    return out


def _validate_references(assertions: List[Dict[str, Any]]) -> None:
    """Doc-wide reference resolution for ``formula`` expressions and ``when:``
    preconditions: every referenced id must name ANOTHER assertion in the same
    document (an unknown id and a self-reference are each a ``ValueError``),
    and the whole reference graph must be acyclic (:func:`_evaluation_order`
    refuses a cycle). Runs before any assertion is evaluated."""
    ids = {a["id"] for a in assertions}
    for a in assertions:
        aid = a["id"]
        for source, refs in (
            ("'when'", _when_refs(a)),
            ("(formula) 'expr'",
             _parse_formula(aid, a["expr"])[1] if a.get("kind") == "formula" else []),
        ):
            for ref in refs:
                if ref == aid:
                    raise ValueError(
                        f"assertion {aid!r}: {source} references the assertion "
                        "itself; a reference must point at another assertion"
                    )
                if ref not in ids:
                    raise ValueError(
                        f"assertion {aid!r}: {source} references unknown "
                        f"assertion id {ref!r}"
                    )
    _evaluation_order(assertions)  # refuses a reference cycle


def _evaluation_order(assertions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Topologically sort ``assertions`` by their ``formula``/``when``
    references so every assertion is evaluated after everything it reads.
    Deterministic: repeated document-order passes, so independent assertions
    keep their document order. Raises ``ValueError`` on a reference cycle,
    naming the assertions involved. Results are still EMITTED in document
    order (see :func:`run_assertions`); this order is internal only."""
    deps = {a["id"]: _assertion_refs(a) for a in assertions}
    done: set = set()
    order: List[Dict[str, Any]] = []
    remaining = list(assertions)
    while remaining:
        stuck = []
        progressed = False
        for a in remaining:
            if all(d in done for d in deps[a["id"]]):
                order.append(a)
                done.add(a["id"])
                progressed = True
            else:
                stuck.append(a)
        if not progressed:
            cycle_ids = [a["id"] for a in stuck]
            raise ValueError(
                f"assertion reference cycle detected among {cycle_ids}; "
                "'formula' expressions and 'when' preconditions must be acyclic"
            )
        remaining = stuck
    return order


def validate_assertions_doc(doc: Any) -> Tuple[int, List[Dict[str, Any]]]:
    """Validate a parsed assertions document (as returned by
    :func:`parse_assertions_yaml`). Returns ``(version, assertions)``.
    Raises ``ValueError`` on anything malformed: not a mapping, missing
    ``version``/``assertions``, an unsupported version, a duplicate or
    missing ``id``, an unknown ``kind``, or a kind missing its required
    fields (including an invalid regex). Nothing here evaluates an
    assertion; this is pure structural validation, run before any context
    is touched."""
    if not isinstance(doc, dict):
        raise ValueError(
            "assertions document must be a mapping with 'version' and "
            "'assertions' at the top level"
        )
    if "version" not in doc:
        raise ValueError("assertions document is missing required 'version'")
    if "assertions" not in doc:
        raise ValueError("assertions document is missing required 'assertions'")

    version = doc["version"]
    if not isinstance(version, int) or isinstance(version, bool):
        raise ValueError(f"'version' must be an integer, got {version!r}")
    if version != SUPPORTED_DOC_VERSION:
        raise ValueError(
            f"unsupported assertions schema version {version!r}; hotato "
            f"judge assert supports version {SUPPORTED_DOC_VERSION}"
        )

    # Optional top-level gating policy. Validated HERE, before any assertion
    # is evaluated, so a bad value is the same up-front usage error (exit 2) a
    # bad kind/regex is -- never a partial result set. Absent = the default
    # "report" policy is applied by run_assertions.
    if "inconclusive_policy" in doc:
        _validate_inconclusive_policy(
            doc["inconclusive_policy"], "assertions document"
        )

    items = doc["assertions"]
    if not isinstance(items, list) or not items:
        raise ValueError("'assertions' must be a non-empty list")

    seen_ids: set = set()
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"assertions[{idx}] must be a mapping")
        aid = item.get("id")
        if not aid or not isinstance(aid, str):
            raise ValueError(f"assertions[{idx}] is missing a string 'id'")
        if aid in seen_ids:
            raise ValueError(f"duplicate assertion id {aid!r}")
        seen_ids.add(aid)
        kind = item.get("kind")
        if kind not in ALL_KINDS:
            raise ValueError(
                f"assertion {aid!r}: 'kind' must be one of {ALL_KINDS}, got {kind!r}"
            )
        _validate_kind_fields(aid, kind, item)
        # An OPTIONAL report-dimension TAG, validated up front so it can never
        # propagate an out-of-vocabulary value onto a result (which the
        # assert.v1 schema constrains to the same enum). Absent = untagged,
        # exactly as before this existed.
        dim = item.get("dimension")
        if dim is not None and dim not in RESULT_DIMENSIONS:
            raise ValueError(
                f"assertion {aid!r}: 'dimension' (optional) must be one of "
                f"{RESULT_DIMENSIONS}, got {dim!r}"
            )
        _validate_when_field(aid, item)
        out.append(item)

    # Doc-wide reference resolution for formula/when: unknown names, self-
    # references, and cycles are refused HERE, before any assertion is
    # evaluated -- the same up-front usage-error contract as a bad kind/regex.
    _validate_references(out)

    return version, out


# =========================================================================
# PII detectors: regex + checksum, deterministic, zero variance
# =========================================================================

_SSN_RE = re.compile(r"\b(?!000|666|9\d\d)\d{3}[-\s]?(?!00)\d{2}[-\s]?(?!0000)\d{4}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"
)
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


def _luhn_valid(digits: str) -> bool:
    total = 0
    parity = len(digits) % 2
    for i, ch in enumerate(digits):
        d = int(ch)
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _detect_ssn(text: str) -> List[Tuple[int, int]]:
    return [(m.start(), m.end()) for m in _SSN_RE.finditer(text)]


def _detect_email(text: str) -> List[Tuple[int, int]]:
    return [(m.start(), m.end()) for m in _EMAIL_RE.finditer(text)]


def _detect_phone(text: str) -> List[Tuple[int, int]]:
    return [(m.start(), m.end()) for m in _PHONE_RE.finditer(text)]


def _detect_card_luhn(text: str) -> List[Tuple[int, int]]:
    hits = []
    for m in _CARD_CANDIDATE_RE.finditer(text):
        raw = m.group(0)
        digits = re.sub(r"[ -]", "", raw)
        if 13 <= len(digits) <= 19 and _luhn_valid(digits):
            hits.append((m.start(), m.end()))
    return hits


DETECTORS = {
    "ssn": _detect_ssn,
    "card_luhn": _detect_card_luhn,
    "email": _detect_email,
    "phone": _detect_phone,
}


def _redact_spans_in_text(text: str, spans: List[Tuple[int, int]]) -> str:
    if not spans:
        return text
    merged: List[Tuple[int, int]] = []
    for s, e in sorted(spans):
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    out = []
    prev = 0
    for s, e in merged:
        out.append(text[prev:s])
        out.append("[REDACTED]")
        prev = e
    out.append(text[prev:])
    return "".join(out)


# =========================================================================
# Policy rule pack: a named, versioned, offline banned/required-disclosure
# regex pack. Byte-replayable: same pack + same transcript -> same result.
# =========================================================================

DEFAULT_POLICY_PACK: Dict[str, Any] = {
    "name": "default",
    "version": 1,
    "rules": [
        {
            "id": "no-profanity",
            "type": "banned",
            "regex": r"\b(damn|hell|shit|fuck)\b",
        },
        {
            "id": "no-guarantee-language",
            "type": "banned",
            "regex": r"\b(guarantee(d)?|i promise|100% certain)\b",
        },
        {
            "id": "recording-disclosure",
            "type": "required_disclosure",
            "regex": r"recorded for quality",
            "role": "agent",
        },
    ],
}


def _validate_policy_pack(pack: Any, source: str) -> None:
    if not isinstance(pack, dict) or not isinstance(pack.get("rules"), list):
        raise ValueError(
            f"{source!r}: a policy pack must be a mapping with a 'rules' list"
        )
    for i, r in enumerate(pack["rules"]):
        if not isinstance(r, dict) or not all(k in r for k in ("id", "type", "regex")):
            raise ValueError(
                f"{source!r}: rules[{i}] must have 'id', 'type', 'regex'"
            )
        if r["type"] not in ("banned", "required_disclosure"):
            raise ValueError(
                f"{source!r}: rules[{i}]['type'] must be 'banned' or "
                "'required_disclosure'"
            )
        try:
            re.compile(r["regex"])
        except re.error as exc:
            raise ValueError(
                f"{source!r}: rules[{i}]['regex'] is invalid: {exc}"
            ) from exc


def load_policy_pack(
    name: Optional[str] = None, path: Optional[str] = None
) -> Dict[str, Any]:
    """Load a named, versioned, offline policy pack: the bundled
    ``"default"`` pack, or a custom pack from a JSON file at ``path`` (same
    shape as :data:`DEFAULT_POLICY_PACK`). Exactly one of ``name``/``path``
    is meaningful; ``path`` wins if both are given. Raises ``ValueError`` for
    an unknown built-in name or a malformed custom pack file."""
    if path is not None:
        with _open_regular(path, "r", encoding="utf-8") as fh:
            try:
                pack = json.load(fh)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"{path!r} is not a valid policy pack JSON: {exc}"
                ) from exc
        _validate_policy_pack(pack, path)
        return pack
    name = name or "default"
    if name == "default":
        return DEFAULT_POLICY_PACK
    raise ValueError(
        f"unknown built-in policy pack {name!r}; pass 'pack_path' for a "
        "custom pack, or use 'default'"
    )


# =========================================================================
# Evaluators: one per kind. Each returns a partial result dict (id/kind
# always set by the caller too, deterministic always True).
# =========================================================================

def _base_result(a: Dict[str, Any]) -> Dict[str, Any]:
    result = {"id": a["id"], "kind": a["kind"], "deterministic": True}
    # Propagate an OPTIONAL ``dimension`` TAG verbatim onto the result, so the
    # report can group results into the per-dimension scorecard without
    # inventing a scorer. Additive: an assertion with no dimension yields a
    # result with no dimension (byte-identical to before this existed), never a
    # fabricated or defaulted one.
    dim = a.get("dimension")
    if dim is not None:
        result["dimension"] = dim
    return result


def _terminal_quote(text):
    """Escape terminal controls without changing stored transcript evidence."""
    return "".join(
        c if c.isprintable() else ascii(c)[1:-1]
        for c in str(text)
    )


# Typed and generated text uses curly quotes, special hyphens and special spaces where a
# rule has the plain key, or the other way round. Invisible characters are dropped. Long
# dashes and other punctuation stay as they are: they can separate two thoughts.
_QUOTES = {ord(c): plain for plain, chars in (
    ("'", "\u2018\u2019\u201b\u02bc\u2032\uff07\u00b4"),
    ('"', "\u201c\u201d\u201f\u2033\uff02"),
    ("-", "\u2010\u2011\u2212\uff0d")) for c in chars}


class _Plain(dict):
    """A table for str.translate, filled in as characters are met."""

    def __missing__(self, k):
        c = chr(k)
        kind = unicodedata.category(c)
        if (kind == "Cf" or 0xfe00 <= k <= 0xfe0f or 0xe0000 <= k <= 0xe0fff
                or k in (0x034f, 0x115f, 0x1160, 0x3164, 0xffa0, 0x2065, 0x2800)
                or 0x180b <= k <= 0x180f):
            plain = None
        elif kind == "Zs":
            plain = " "
        elif 0xfb00 <= k <= 0xfb06 or 0xff10 <= k <= 0xff5a and c.isalnum():
            plain = unicodedata.normalize("NFKC", c)    # the one character for "ff", full-width letters
        else:
            plain = c
        self[k] = plain
        return plain


_PLAIN = _Plain(_QUOTES)
_CLASS = re.compile(r"(\[\^?\]?(?:\\.|[^\]\\])*\])")


def _plain_text(text):
    return unicodedata.normalize("NFC", text.translate(_PLAIN))


def _plain_reply(text):
    return re.sub(r"[^\S\r\n]+", " ", _plain_text(text))


@lru_cache(maxsize=256)
def _plain_rule(rx):
    """The rule with the same plain characters. A [class] stays as it is: it names the
    characters it means, and one of them can be the end of a range."""
    parts = _CLASS.split(rx.pattern)
    source = "".join(part if k % 2 else _plain_text(part) for k, part in enumerate(parts))
    try:
        return re.compile(source, rx.flags) if source and source != rx.pattern else rx
    except (re.error, OverflowError, ValueError):
        return rx


def _said(rx, text) -> bool:
    """The text as it was said decides first. Plain characters, and the lines of one
    stored reply read as one, can only add a match."""
    if not isinstance(text, str):
        return False
    if rx.search(text):
        return True
    plain = _plain_reply(text)
    rule = _plain_rule(rx)
    if (plain != text or rule != rx) and rule.search(plain):
        return True
    return "\n" in plain and any(_split_hits(rx, [{"role": "agent", "text": text}], "agent"))


_TOKEN = re.compile(r"\\.|" + _CLASS.pattern + "|.", re.S)
_NO_END = re.compile(r"[*+]|\{\d*,\}")
_VERBOSE_NO_END = re.compile(r"(?:\s|#[^\n]*\n)*(?:" + _NO_END.pattern + ")")


@lru_cache(maxsize=256)
def _reaches_far(rx):
    """Can the rule run over any number of words, as ".*" and "[^.]*" do? Over two
    replies that would join thoughts that have nothing to do with each other."""
    source = rx.pattern
    verbose = rx.flags & re.VERBOSE or re.search(r"\(\?[aimsu]*x", source)
    repeat = _VERBOSE_NO_END if verbose else _NO_END
    return any(
        (t[0] in (".", ")", r"\S", r"\W", r"\D")
         or len(t[0]) > 1 and t[0][0] == "[" and not re.fullmatch(r"\[(?:\\s|\\-|[ ,-])+\]", t[0]))
        and repeat.match(source, t.end())
        for t in _TOKEN.finditer(source))


def _split_hits(rx, transcript, role):
    """Yield the one-based rows of a phrase that runs over neighbouring replies of the
    agent, as it does when a reply is stored in pieces. The pieces are read with a space
    between them. A sentence that ends, a missing text or another speaker ends the run."""
    rule = _plain_rule(rx)
    if reply_runs.role_name(role) not in (None, "agent") or _reaches_far(rule):
        return
    for group in reply_runs.runs(enumerate(transcript), whole=True):
        parts = [(i + 1, 0, plain) for i, _, text in reply_runs.chunks(group)
                 if (plain := _plain_reply(text).strip())]
        if len(parts) < 2:
            continue
        text, starts = reply_runs.joined(parts, " ")
        start = 0
        for end in [m.end() for m in reply_runs.SENTENCE_END.finditer(text)] + [len(text)]:
            sentence = text[start:end]
            for hit in rule.finditer(sentence):
                pieces = reply_runs.fragments(parts, starts, start + hit.start(), start + hit.end())
                if len(pieces) < 2:
                    continue
                # An optional continuation of an existing hit is not another hit.
                first_end = hit.start() + pieces[0][2] - pieces[0][1]
                if not rule.match(sentence, hit.start(), first_end):
                    yield list(dict.fromkeys(row for row, _, _ in pieces))
            start = end + int(text.startswith(" ", end))


def _indexed_turns(transcript, role):
    for i, turn in enumerate(transcript):
        if isinstance(turn, dict) and (role is None or reply_runs.role_name(turn.get("role")) == role):
            yield i, turn


def _role_turns(transcript, role):
    return [turn for _, turn in _indexed_turns(transcript, role)]


def _first_phrase_span(rx, transcript, role=None):
    """Return the earliest matching (first row, last row), zero-based.

    An order check must compare the start of a forbidden event with the
    completion of its prerequisite. A missing match returns None.
    """
    first = next(((i, i) for i, turn in _indexed_turns(transcript, role)
                  if _said(rx, turn.get("text"))), None)
    rows = next(_split_hits(rx, transcript, role), None)
    if rows and (first is None or rows[0] - 1 < first[0]):
        return rows[0] - 1, rows[-1] - 1
    return first


def _eval_phrase(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if ctx.transcript is None:
        result.update(status="INCONCLUSIVE",
                      reason="No transcript was provided.")
        return result

    role = reply_runs.role_name(a.get("role"))
    position = a.get("position", "any")
    absent = bool(a.get("absent", False))
    flags = 0 if a.get("case_sensitive", False) else re.IGNORECASE
    rx = re.compile(a["regex"], flags)

    turns = _role_turns(ctx.transcript, role)
    readable = reply_runs.readable(turns)
    if absent or position == "any":
        matched = any(_said(rx, t.get("text")) for t in turns)
        rows = [] if matched else next(_split_hits(rx, ctx.transcript, role), [])
        if rows:
            matched = True
            result["reply_rows"] = rows
        if absent:
            if matched:
                location = " " + reply_runs.location(rows) if rows else ""
                result.update(status="FAIL", reason=f"Forbidden pattern {a['regex']!r} matched"
                              f"{location} (role={role or 'any'}).")
            elif readable:
                result["status"] = "PASS"
            else:
                result.update(status="INCONCLUSIVE", reason="Missing or unreadable transcript text.")
            return result
    elif turns:
        target = turns[0] if position == "first" else turns[-1]
        matched = _said(rx, target.get("text"))
        readable = readable or isinstance(target.get("text"), str) and reply_runs.readable(
            t for t in turns if t.get("text") is not None)
    else:
        matched = False

    if not matched and not readable:
        result.update(
            status="INCONCLUSIVE",
            reason=f"No readable replies were found for role={role or 'any'}.",
        )
        return result

    result["status"] = "PASS" if matched else "FAIL"
    if not matched:
        result["reason"] = (
            f"regex {a['regex']!r} did not match (role={role or 'any'}, "
            f"position={position})"
        )
    return result


def _eval_pii(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if ctx.transcript is None:
        result.update(status="INCONCLUSIVE",
                      reason="No transcript was provided.")
        return result

    transcript = ctx.transcript
    names = a["detectors"]
    hits = []
    spans = [[] for _ in transcript]
    seen = set()

    def record(name, pieces):
        key = (name, tuple(pieces))
        if not pieces or key in seen:
            return
        seen.add(key)

        first = pieces[0][0]
        hit = {"detector": name, "turn": first,
               "role": transcript[first].get("role")}
        rows = list(dict.fromkeys(i + 1 for i, _, _ in pieces))
        if len(rows) > 1:
            hit["reply_rows"] = rows

        hits.append(hit)
        for i, start, end in pieces:
            spans[i].append((start, end))

    def detect(parts, separator, split):
        text, starts = reply_runs.joined(parts, separator)
        plain = text.translate(_PLAIN)
        # Where each plain character stands in the text: one character can become none, two or three.
        offsets = [i for i, c in enumerate(text) for _ in _PLAIN[ord(c)] or ""] if plain != text else []
        for name in names:
            matches = DETECTORS[name](text)
            if plain != text:
                for start, end in DETECTORS[name](plain):
                    matches.append((offsets[start], offsets[end - 1] + 1))
            for start, end in matches:
                pieces = reply_runs.fragments(parts, starts, start, end)
                if split and name in ("ssn", "phone"):
                    # Two numbers next to each other, such as a zip code and a house number, are no match.
                    said = [(transcript[i]["text"], s, e) for i, s, e in pieces]
                    if (not any(re.search(r"\d[-.\s()]+\d", text[s:e]) for text, s, e in said)
                            or any(reply_runs.SENTENCE_END.search(text, e - 1, e + 2) for text, _, e in said[:-1])):
                        continue
                if not split or len(pieces) > 1:
                    record(name, pieces)

    for i, turn in enumerate(transcript):
        if isinstance(turn, dict) and isinstance(turn.get("text"), str):
            detect([(i, 0, turn["text"])], "", False)

    for group in reply_runs.runs(enumerate(transcript)):
        parts = reply_runs.chunks(group)
        if len(parts) < 2:
            continue
        cleaned = reply_runs.chunks(group, pause=True)
        for separator in (" ", ""):
            detect(parts, separator, True)
            if cleaned != parts:
                detect(cleaned, separator, True)

    redacted = []
    for i, turn in enumerate(transcript):
        turn = turn if isinstance(turn, dict) else {}
        text = turn.get("text") if isinstance(turn.get("text"), str) else ""
        merged = []
        for start, end in sorted(spans[i]):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))

        redacted.append({
            "role": turn.get("role"),
            "text": _redact_spans_in_text(text, merged),
            "start": turn.get("start"),
            "end": turn.get("end"),
        })

    result["redacted_transcript"] = redacted
    if hits:
        result["status"] = "FAIL"
        result["hits"] = hits
        found = sorted({h["detector"] for h in hits})
        result["reason"] = (
            f"Found {len(hits)} private information match(es) "
            f"({', '.join(found)}). See the redacted transcript."
        )
    elif not reply_runs.readable(transcript):
        result.update(status="INCONCLUSIVE",
                      reason="The transcript has no readable text.")
    else:
        result["status"] = "PASS"

    return result


def _eval_policy(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if ctx.transcript is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = "no transcript was provided in the context"
        return result

    pack = load_policy_pack(a.get("pack"), a.get("pack_path"))
    rule_ids = a.get("rule_ids")
    rules = pack["rules"]
    if rule_ids:
        rules = [r for r in rules if r["id"] in rule_ids]

    missing = not rules or bool(set(rule_ids or []) - {r["id"] for r in rules})
    matched: List[Dict[str, Any]] = []
    for r in rules:
        rx = re.compile(r["regex"], re.IGNORECASE)
        role = reply_runs.role_name(r.get("role"))
        turns = _role_turns(ctx.transcript, role)
        must = r["type"] == "required_disclosure"
        readable = reply_runs.readable(turns)
        hit_turn = next(
            (i for i, t in enumerate(turns) if _said(rx, t.get("text"))), None
        )
        if hit_turn is None:
            rows = next(_split_hits(rx, ctx.transcript, role), [])
            if rows:
                # Existing policy indexes count only turns of the chosen role.
                hit_turn = len(_role_turns(ctx.transcript[:rows[0] - 1], role))
                result["reply_rows"] = sorted(set(result.get("reply_rows", [])) | set(rows))
        # One reply with the disclosure is enough, whatever else is missing.
        missing = missing or not readable and not (must and hit_turn is not None)
        if r["type"] == "banned" and hit_turn is not None:
            matched.append({"rule": r["id"], "type": "banned", "turn": hit_turn})
        elif readable and must and hit_turn is None:
            matched.append(
                {"rule": r["id"], "type": "required_disclosure_missing", "turn": None}
            )

    result["pack"] = {"name": pack.get("name"), "version": pack.get("version")}
    if matched:
        result["status"] = "FAIL"
        result["matched_rules"] = matched
        result["reason"] = (
            f"{len(matched)} policy rule(s) violated: "
            f"{[m['rule'] for m in matched]}"
        )
    elif missing:
        result.update(status="INCONCLUSIVE", reason="Missing policy rule or readable transcript text.")
    else:
        result["status"] = "PASS"
    return result


def _synthesize_span_id(idx: int) -> str:
    """A stable synthetic span id: the span's zero-based position in the
    full ``ctx.spans`` list (``hotato.voice_trace.v1`` spans carry no id of
    their own). Stable across every assertion that reads the same trace."""
    return f"s_{idx}"


def _tool_names(span):
    """Don't silently select one of two contradictory tool identities."""
    keys = ("name", "gen_ai.tool.name", "tool.name", "ai.toolCall.name",
            "lk.function_tool.name", "traceloop.entity.name")
    names = set()
    for src in (span, span.get("attributes")):
        if not isinstance(src, dict):
            continue
        names.update(src[k] for k in keys if isinstance(src.get(k), str) and src[k]
                     and (k != "name" or src is span))
        conflicts = src.get("hotato.tool.conflicting_names")
        if isinstance(conflicts, list):
            names.update(n for n in conflicts if isinstance(n, str) and n)
    if not names and isinstance(span.get("attributes"), dict):
        # Beside another name, an attribute "name" is data, such as a customer's name.
        name = span["attributes"].get("name")
        names.update([name] if isinstance(name, str) and name else [])
    return names


def _tool_call_entries(ctx: Context) -> List[Dict[str, Any]]:
    entries = []
    for idx, s in enumerate(ctx.spans or []):
        if s.get("type") != "tool_call":
            continue
        names = _tool_names(s)
        entries.append(
            {
                "span_id": _synthesize_span_id(idx),
                "name": next(iter(names)) if len(names) == 1 else None,
                "names": names,
                "span": s,
                "order": idx,
            }
        )
    return entries


def _json_equal(left, right):
    """JSON booleans and numbers are distinct even inside a list or object."""
    pending = [(left, right)]
    while pending:
        left, right = pending.pop()
        if isinstance(left, bool) or isinstance(right, bool):
            if left is not right:
                return False
        elif isinstance(left, dict):
            if not isinstance(right, dict) or left.keys() != right.keys():
                return False
            pending.extend((v, right[k]) for k, v in left.items())
        elif isinstance(left, list):
            if not isinstance(right, list) or len(left) != len(right):
                return False
            pending.extend(zip(left, right))
        elif left != right:
            return False
    return True


def _is_subset(small: Dict[str, Any], big: Dict[str, Any]) -> bool:
    return isinstance(big, dict) and all(k in big and _json_equal(v, big[k])
                                         for k, v in small.items())


def _hidden_value(value, whole=False):
    """Is a part of the value masked? With whole=True: is nothing but the mask left of it?"""
    from .tool_evidence import MARKER
    hidden = MARKER.fullmatch if whole else MARKER.search
    pending = [value]
    while pending:
        value = pending.pop()
        if isinstance(value, (dict, list)):
            pending.extend(value.values() if isinstance(value, dict) else value)
        elif isinstance(value, str) and hidden(value):
            return True
    return False


def _tool_subset(expected, copies, span, field):
    """True, definite mismatch, or None when a required observation is missing."""
    attrs = span.get("attributes") or {}
    if not isinstance(attrs, dict) or not copies or not all(isinstance(c, dict) for c in copies):
        return None
    redacted = span.get("hotato.content.redacted") or attrs.get("hotato.content.redacted")
    if redacted:
        return None  # even a visible mismatch cannot rule out a hidden second copy
    for source in (span, attrs):
        shared = source.get(f"hotato.{field}.shared_fields")
        if shared is not None and (not isinstance(shared, list) or any(k not in shared for k in expected)):
            return None
    unknown = False
    missing = object()
    for key, value in expected.items():
        observed = copies[0].get(key, missing)
        if any(not _json_equal(observed, c.get(key, missing)) for c in copies[1:]):
            unknown = True  # conflicting copies cannot prove either match or absence
        elif observed is missing:
            return False
        elif _json_equal(value, observed) and not _hidden_value(observed, whole=True):
            continue        # "**** 4242" is what the rule asks for, "[REDACTED]" could be anything
        elif _hidden_value(observed):
            unknown = True
        else:
            return False
    return None if unknown else True


def _arguments_match(span, expected):
    from .tool_evidence import payload_copies
    if not expected:
        return True
    return _tool_subset(expected, payload_copies(span, "arguments"), span, "arguments")


def _observed_arguments(span, fields=None):
    """Only report queried fields; never splice masked or conflicting copies."""
    from .tool_evidence import payload_copies
    copies = payload_copies(span, "arguments")
    if not copies or not all(isinstance(c, dict) for c in copies):
        return None
    for source in (span, span.get("attributes") or {}):
        if not isinstance(source, dict) or source.get("hotato.content.redacted"):
            return None
        shared = source.get("hotato.arguments.shared_fields")
        if shared is not None and (fields is None or not isinstance(shared, list)
                                   or any(k not in shared for k in fields)):
            return None
    if fields is not None:
        copies = [{k: c[k] for k in fields if k in c} for c in copies]
    if _hidden_value(copies[0]) or any(not _json_equal(copies[0], c) for c in copies[1:]):
        return None
    return copies[0]


def _match_call(span, mode, wanted, observed):
    if mode == "args_match":
        if observed is None:
            return None
        return all(isinstance(observed.get(k), str) and re.search(pattern, observed[k])
                   for k, pattern in wanted.items())
    if mode == "args_equal":
        return None if observed is None else _json_equal(wanted, observed)
    return _arguments_match(span, wanted)


def _count_in_bounds(n: int, spec: Any) -> bool:
    if isinstance(spec, int):
        return n == spec
    lo = spec.get("min")
    hi = spec.get("max")
    if lo is not None and n < lo:
        return False
    if hi is not None and n > hi:
        return False
    return True


def _sorted_span_ids(span_ids: Sequence[str]) -> List[str]:
    return sorted(set(span_ids), key=lambda sid: int(sid.split("_")[1]))


def _call_expectations(a):
    expected = {k: a[k] for k in a if k in _RULE_FIELDS["tool_call"]}
    if "name" in a:
        expected.setdefault("count", {"min": 1})
    return expected


def _eval_tool_call(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    result.update(label="measured", expected=_call_expectations(a), actual=None)
    if ctx.spans is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            "no trace was provided in the context; tool_call assertions "
            "read voice_trace.v1 spans, never transcript text"
        )
        return result

    entries = _tool_call_entries(ctx)
    actual = result["actual"] = {}
    if "require_order" in a or "never_before" in a:
        actual["order"] = [e["name"] for e in entries]
    failures: List[str] = []
    span_ids: List[str] = []

    uncertain = False
    name = a.get("name")
    if name is not None:
        by_name = [e for e in entries if name in e["names"]]
        mode = next((k for k in _ARG_MATCHERS if k in a), None)
        wanted = a.get(mode)
        if mode:
            actual["arguments"] = []
        qualifying = []
        possible = 0
        for entry in by_name:
            observed = None
            if mode:
                observed = _observed_arguments(entry["span"], None if mode == "args_equal" else wanted)
                actual["arguments"].append(observed)
            match = _match_call(entry["span"], mode, wanted, observed)
            if match and entry["name"] is None:
                match = None
            if match is None:
                possible += 1
            elif match:
                qualifying.append(entry)
        span_ids.extend(e["span_id"] for e in qualifying)

        # Each unknown call adds zero or one. Only a condition true for the
        # entire interval can pass, and only a disjoint interval can fail.
        count_spec = a.get("count")
        n = len(qualifying)
        actual["count"] = {"min": n, "max": n + possible} if possible else n
        if possible:
            spec = count_spec if count_spec is not None else {"min": 1}
            if not any(_count_in_bounds(i, spec) for i in range(n, n + possible + 1)):
                failures.append(f"tool {name!r} matched between {n} and {n + possible} times; expected {spec!r}")
            elif not (_count_in_bounds(n, spec) and _count_in_bounds(n + possible, spec)):
                uncertain = True
        elif count_spec is None:
            if not qualifying:
                if by_name and mode:
                    failures.append(
                        f"tool {name!r} was called but never with arguments "
                        f"matching fields {list(wanted)!r}"
                    )
                else:
                    failures.append(f"tool {name!r} was never called")
        elif not _count_in_bounds(n, count_spec):
            condition = f" with arguments matching fields {list(wanted)!r}" if mode else ""
            failures.append(
                f"tool {name!r} was called {n} time(s){condition}; expected {count_spec!r}"
            )

    require_order = a.get("require_order")
    if require_order:
        last_pos = -1
        for tool_name in require_order:
            match = next(
                (e for e in entries if e["name"] == tool_name and e["order"] > last_pos),
                None,
            )
            if match is None:
                # A call with two names may be the one that is asked for.
                match = next((e for e in entries if tool_name in e["names"] and e["order"] > last_pos), None)
                uncertain = uncertain or match is not None
            if match is None:
                failures.append(
                    f"required order {require_order!r} broken: {tool_name!r} "
                    "did not appear (in order) after the previously required tool"
                )
                break
            span_ids.append(match["span_id"])
            last_pos = match["order"]

    never_before = a.get("never_before")
    if never_before:
        tool_x = never_before["tool"]
        tool_y = never_before["until"]
        if any(e["name"] is None and tool_x in e["names"] for e in entries):
            uncertain = True
        first_y_order = next(
            (e["order"] for e in entries if e["name"] == tool_y), None
        )
        offenders = [
            e
            for e in entries
            if e["name"] == tool_x and (first_y_order is None or e["order"] < first_y_order)
        ]
        # A call with two names may be the one that had to come first.
        maybe_y = next((e["order"] for e in entries if tool_y in e["names"]), first_y_order)
        if maybe_y != first_y_order and offenders and offenders[0]["order"] > maybe_y:
            offenders, uncertain = [], True
        if offenders:
            if first_y_order is not None:
                failures.append(f"{tool_x!r} appeared before {tool_y!r}")
            else:
                failures.append(f"{tool_x!r} appeared but {tool_y!r} never did")
            span_ids.extend(o["span_id"] for o in offenders)

    result["status"] = "FAIL" if failures else "PASS"
    if span_ids:
        result["span_ids"] = _sorted_span_ids(span_ids)
    if failures:
        result["reason"] = "; ".join(failures)
    elif uncertain:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = f"tool {name!r} has missing or hidden arguments or conflicting tool names that could change the check"
    return result


def _get_path(obj: Any, path: str) -> Tuple[Any, bool]:
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None, False
    return cur, True


def _timing_events(timing: Any, path: str) -> list:
    events = timing if isinstance(timing, list) else [timing]
    # Diagnostic fields (including the refusal reason) remain queryable,
    # but a refused event cannot supply a verdict or a timing signal.
    if path.startswith(("verdict.", "signals.")):
        return [e for e in events if not isinstance(e, dict) or e.get("scorable") is not False]
    return events


def _field_present_in_timing(timing: Any, path: str) -> Optional[bool]:
    events = _timing_events(timing, path)
    if timing and not events:
        return None  # no judgeable context: INCONCLUSIVE, not a failure
    for ev in events:
        val, found = _get_path(ev, path)
        if found and val is not None:
            return True
    return False


def _eval_outcome_predicate(p: Dict[str, Any], ctx: Context) -> Optional[bool]:
    """Returns ``True``/``False``, or ``None`` when the context this
    predicate needs was never supplied (propagates to INCONCLUSIVE)."""
    if "tool_called" in p:
        if ctx.spans is None:
            return None
        name = p["tool_called"]
        return any(
            s.get("type") == "tool_call" and s.get("name") == name for s in ctx.spans
        )
    if "phrase" in p:
        if ctx.transcript is None:
            return None
        rx = re.compile(p["phrase"], re.IGNORECASE)
        role = reply_runs.role_name(p.get("role"))
        turns = _role_turns(ctx.transcript, role)
        if (any(_said(rx, t.get("text")) for t in turns)
                or any(_split_hits(rx, ctx.transcript, role))):
            return True
        # Nobody spoke: not said. A reply whose text is missing: not known.
        return None if any(not isinstance(t.get("text"), str) for t in turns) else False
    if "field_present" in p:
        if ctx.timing is None:
            return None
        return _field_present_in_timing(ctx.timing, p["field_present"])
    return None  # unreachable given prior validation; defensive only


def _eval_outcome(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    mode = "all_of" if a.get("all_of") is not None else "any_of"
    preds = a.get(mode)
    values = [_eval_outcome_predicate(p, ctx) for p in preds]

    # On a refused recording the transcript or the trace may decide it alone.
    decided = ctx.timing_refused and (mode == "any_of") in values
    if not decided and any(v is None for v in values):
        idxs = [i for i, v in enumerate(values) if v is None]
        result["status"] = "INCONCLUSIVE"
        result["met"] = sum(1 for v in values if v is True)
        result["of"] = len(values)
        result["reason"] = (
            f"predicate(s) at index {idxs} could not be evaluated: required "
            "context (transcript/spans/timing) was not provided"
        )
        if ctx.timing_refused:
            other = [i for i in idxs if "field_present" not in preds[i]]
            if len(other) < len(idxs):
                result["reason"] = ctx.timing_refused + (
                    f"; predicate(s) at index {other} also lack a transcript or a trace" if other else "")
        return result

    met = sum(1 for v in values if v)
    of = len(values)
    passed = (met == of) if mode == "all_of" else (met > 0)
    result["status"] = "PASS" if passed else "FAIL"
    result["met"] = met
    result["of"] = of
    if not passed:
        result["reason"] = f"{mode}: {met}/{of} predicate(s) met"
    return result


# =========================================================================
# Phase-1 expanded deterministic kinds. Each reads the AUTHENTICATED trace
# spans (voice_trace.v1), the post-call state adapter, or numeric timing --
# NEVER the agent's spoken transcript claim (for the Authority 1 & 2 kinds
# this is structural: their code below simply has no ``ctx.transcript`` read
# and no model call). Every one returns ``deterministic: true``, and reports
# INCONCLUSIVE -- never a guessed PASS/FAIL -- when its required input is
# absent.
# =========================================================================

def _span_field(s: Dict[str, Any], *keys: str) -> Any:
    """First non-``None`` value among a span's top-level ``keys`` or the same
    keys inside its ``attributes`` dict (voice_trace.v1 spans carry payload at
    either level; an ingested OTel export flattens into ``attributes``)."""
    attrs = s.get("attributes") or {}
    for k in keys:
        if s.get(k) is not None:
            return s[k]
        if attrs.get(k) is not None:
            return attrs[k]
    return None


def _typed_spans(ctx: Context, span_type: str, name: Optional[str] = None):
    """``(index, span)`` for every span of ``span_type`` (optionally also
    matching a ``name``), preserving trace order."""
    out = []
    for idx, s in enumerate(ctx.spans or []):
        if s.get("type") != span_type:
            continue
        if name is not None and s.get("name") != name:
            continue
        out.append((idx, s))
    return out


def _span_errored(s: Dict[str, Any]) -> bool:
    """Check the invocation, not a business outcome such as a declined card."""
    from .tool_evidence import invocation_failed
    return invocation_failed(s)


def _tool_result_match(span, subset, args_subset=None):
    """Classify ONE operation for tool_result and mock state replay.

    Return 'match', a definite miss ('error', 'arguments', 'result'), or
    None when evidence is insufficient. Never select just the convenient
    copy of conflicting span data. A success cannot override a failure.
    """
    from .tool_evidence import failed, payload_copies, receipt_state, span_receipt
    try:
        item = span_receipt(span)
    except ValueError:
        return "error" if _span_errored(span) else None
    copies = payload_copies(span, "result")
    receipts = [dict(item, result=res) for res in copies or [None]]
    outcomes = {receipt_state(r, subset) for r in receipts}
    if "failed" in outcomes:
        return "error" if any(failed(r) for r in receipts) else "result"
    args_match = _arguments_match(span, args_subset)
    result_match = _tool_subset(subset, copies, span, "result")
    if result_match and (span.get("hotato.result.failed") or
                         (span.get("attributes") or {}).get("hotato.result.failed")):
        return "result"
    if args_match is False or result_match is False:
        return "arguments" if args_match is False else "result"
    if args_match is None or result_match is None or (
            "unsure" in outcomes and outcomes <= {"seen", "unsure"}):
        return None
    return "match" if outcomes == {"seen"} else "result"


def _eval_tool_result(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if ctx.spans is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            "no trace was provided; tool_result reads voice_trace.v1 tool "
            "spans (Authority 1), never the agent's spoken claim"
        )
        return result
    name = a["name"]
    subset = a.get("result_subset") or {}
    possible = False
    misses = set()
    matched_ids: List[str] = []
    for idx, s in _typed_spans(ctx, "tool_call"):
        names = _tool_names(s)
        if name not in names:
            continue
        if len(names) > 1:
            if _span_errored(s):
                misses.add("error")
            else:
                possible = True
            continue
        outcome = _tool_result_match(s, subset, a.get("args_subset"))
        if outcome is None:
            possible = True
        elif outcome == "match":
            matched_ids.append(_synthesize_span_id(idx))
        else:
            misses.add(outcome)
    if matched_ids:
        result["status"] = "PASS"
        result["span_ids"] = _sorted_span_ids(matched_ids)
    elif possible:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = f"tool {name!r} has missing, hidden or conflicting evidence that could match"
    else:
        result["status"] = "FAIL"
        if not misses:
            result["reason"] = f"tool {name!r} produced no result span in the trace"
        elif misses == {"error"}:
            result["reason"] = f"every call to tool {name!r} recorded an error"
        elif "arguments" in misses and misses <= {"arguments", "error"}:
            result["reason"] = f"tool {name!r} arguments did not match fields {list(a['args_subset'])!r}"
        else:
            reason = f"tool {name!r} was called but no result matched"
            if subset:
                reason += f" fields {list(subset)!r}"
            if "arguments" in misses:
                reason += f"; arguments did not match fields {list(a['args_subset'])!r}"
            result["reason"] = reason
    return result


def _eval_tool_error(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if ctx.spans is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            "no trace was provided; tool_error reads voice_trace.v1 tool "
            "spans (Authority 1), never the agent's spoken claim"
        )
        return result
    name = a["name"]
    absent = bool(a.get("absent", False))
    matcher = a.get("error_matches")
    rx = re.compile(matcher, re.IGNORECASE) if matcher else None
    errored_ids: List[str] = []
    uncertain_error = False
    for idx, s in enumerate(ctx.spans):
        if s.get("type") not in ("tool_call", "tool_timeout"):
            continue
        names = _tool_names(s)
        if name not in names:
            continue
        if s["type"] == "tool_call" and not _span_errored(s):
            continue
        if rx is not None:
            from .tool_evidence import error_messages
            messages = list(error_messages(s))
            if not any(rx.search(msg) for msg in messages if msg.strip() and not _hidden_value(msg)):
                if not messages or any(not msg.strip() or _hidden_value(msg) for msg in messages):
                    uncertain_error = True
                continue
        if len(names) > 1:
            uncertain_error = True
            continue
        errored_ids.append(_synthesize_span_id(idx))
    if uncertain_error and not errored_ids:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = f"tool {name!r} has an error with an uncertain tool name or missing or hidden message"
        return result
    hit = bool(errored_ids)
    passed = (not hit) if absent else hit
    result["status"] = "PASS" if passed else "FAIL"
    if errored_ids:
        result["span_ids"] = _sorted_span_ids(errored_ids)
    if not passed:
        result["reason"] = (
            f"tool {name!r} errored but must not have"
            if absent
            else f"tool {name!r} did not error (no matching error span in the trace)"
        )
    return result


def _eval_http_result(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    # Reads only ``http_exchange`` spans already present in the ingested
    # trace -- it never performs a request, so a rerun is deterministic and
    # offline, and an agent's spoken claim about a request can never satisfy
    # it (Authority 1, same wall as tool_result/tool_error).
    result = _base_result(a)
    if ctx.spans is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            "no trace was provided; http_result reads voice_trace.v1 "
            "http_exchange spans (Authority 1), never the agent's spoken claim"
        )
        return result

    want_method = a["method"].strip().upper()
    url_rx = re.compile(a["url_matches"])
    want_status = a["status"] if isinstance(a["status"], list) else [a["status"]]
    want_response = a.get("response_subset") or {}
    request_matches = 0
    matched_ids: List[str] = []

    for idx, s in _typed_spans(ctx, "http_exchange"):
        method = _span_field(s, "method", "http.method", "request_method")
        url = _span_field(s, "url", "http.url", "route", "target")
        if not isinstance(method, str) or method.upper() != want_method:
            continue
        if not isinstance(url, str) or not url_rx.search(url):
            continue
        request_matches += 1
        status = _span_field(s, "status_code", "http.status_code")
        if status not in want_status:
            continue
        response = _span_field(s, "response", "response_body", "result")
        if want_response and not (
            isinstance(response, dict) and _is_subset(want_response, response)
        ):
            continue
        matched_ids.append(_synthesize_span_id(idx))

    if matched_ids:
        result["status"] = "PASS"
        result["span_ids"] = _sorted_span_ids(matched_ids)
    else:
        result["status"] = "FAIL"
        result["reason"] = (
            "no http_exchange span matched the declared method and URL"
            if request_matches == 0 else
            "an http_exchange span matched the method and URL but no response "
            "satisfied the declared status and response fields"
        )
    return result


def _record_state_evidence(ctx: Context, evidence: Dict[str, Any]) -> None:
    """Append the observed state evidence for a DETERMINATE state read to the
    context's write-only capture log, so the conversation artifact can bind it as
    a hashed, re-provable child. Deduped by assertion ``id`` (last write wins) so
    a repeated deterministic replay -- byte-identical by construction -- records
    the evidence once, not once per repetition. A ctx without the log (a
    duck-typed context) is a silent no-op; never raise from the provenance path."""
    log = getattr(ctx, "state_evidence", None)
    if log is None:
        return
    ident = evidence.get("id")
    for i, existing in enumerate(log):
        if existing.get("id") == ident:
            log[i] = evidence
            return
    log.append(evidence)


_STATE_PATH = re.compile(r"(?:\$\.)?[^.\[\]$]+(?:\[[0-9]{1,9}\])*(?:\.[^.\[\]$]+(?:\[[0-9]{1,9}\])*)*")


def _state_path(record, path):
    """Walk object keys and zero-based list indices, distinguishing null from missing."""
    for key, index in re.findall(r"([^.\[\]$]+)|\[([0-9]+)\]", path):
        if key and isinstance(record, dict) and key in record:
            record = record[key]
        elif index and isinstance(record, list) and int(index) < len(record):
            record = record[int(index)]
        else:
            return None, False
    return record, True


def _eval_state(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    result.update(label="measured", expected=a["expect"], actual=None, resource=a["resource"])
    from .state_adapter import MockStateAdapter
    if isinstance(ctx.state_adapter, MockStateAdapter):
        result["backend"] = "mock"
    if ctx.state_adapter is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            "no state adapter was provided; state reads a post-call system of "
            "record (Authority 2), never the agent's spoken claim"
        )
        return result
    resource = a["resource"]
    filters = a.get("filters") or {}
    expect = a["expect"]
    try:
        rec = ctx.state_adapter.query(resource, **filters)
    except Exception as exc:  # an adapter failure withholds a verdict, never guesses
        result["status"] = "INCONCLUSIVE"
        result["reason"] = f"state adapter query for {resource!r} failed: {exc}"
        return result
    # The adapter WAS queried and returned a determinate answer (a record, or a
    # grounded absence). Capture the query descriptor + the observed projection
    # so the conversation artifact binds the exact Authority-2 evidence that
    # produced this verdict (re-provable, not swappable).
    _record_state_evidence(ctx, {
        "id": a["id"], "kind": "state", "resource": resource,
        "filters": dict(filters), "expect": dict(expect), "observed": rec,
    })
    # Only these counts, never the record's values, go into the PR comment.
    result.update(met=0, of=len(expect))
    if rec is None:
        # The adapter IS queryable (input present); the record genuinely does
        # not exist -> a grounded FAIL, not a guess. (Contrast a MISSING
        # adapter above, which is absent input -> INCONCLUSIVE.)
        result["status"] = "FAIL"
        result["reason"] = f"no {resource!r} record matched filters {filters!r}"
        return result
    mismatched = []
    result["actual"] = {}
    for k in expect:
        val, found = _state_path(rec, k)
        if found:
            result["actual"][k] = val
        if not found or not _json_equal(val, expect[k]):
            mismatched.append(k)
    result["met"] = len(expect) - len(mismatched)
    if not mismatched:
        result["status"] = "PASS"
    else:
        result["status"] = "FAIL"
        result["reason"] = (
            f"{resource!r} record present but field(s) {sorted(mismatched)} did "
            "not match the expected post-call state"
        )
    return result


def _eval_state_change(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if ctx.state_adapter is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            "no state adapter was provided; state_change reads before/after "
            "post-call state (Authority 2), never the agent's spoken claim"
        )
        return result
    resource = a["resource"]
    filters = a.get("filters") or {}
    field = a["field"]
    try:
        before = ctx.state_adapter.query(resource, when="before", **filters)
        after = ctx.state_adapter.query(resource, when="after", **filters)
    except Exception as exc:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = f"state adapter query for {resource!r} failed: {exc}"
        return result
    if before is None or after is None:
        # A delta needs both snapshots; a missing one is absent INPUT.
        missing = [w for w, r in (("before", before), ("after", after)) if r is None]
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            f"cannot measure a delta on {resource!r}: {missing} snapshot(s) absent"
        )
        return result
    # Both snapshots present -> a determinate delta. Capture the before/after
    # projections so the conversation artifact binds the exact Authority-2
    # evidence that produced this verdict.
    _record_state_evidence(ctx, {
        "id": a["id"], "kind": "state_change", "resource": resource,
        "filters": dict(filters), "field": field,
        "before": before, "after": after,
    })
    bval, _bf = _get_path(before, field)
    aval, _af = _get_path(after, field)
    failures: List[str] = []
    if "from" in a and bval != a["from"]:
        failures.append(f"before {field!r} was {bval!r}, expected {a['from']!r}")
    if "to" in a and aval != a["to"]:
        failures.append(f"after {field!r} was {aval!r}, expected {a['to']!r}")
    if a.get("changed") and bval == aval:
        failures.append(f"{field!r} did not change (stayed {bval!r})")
    if not failures:
        result["status"] = "PASS"
        result["delta"] = {"field": field, "before": bval, "after": aval}
    else:
        result["status"] = "FAIL"
        result["reason"] = "; ".join(failures)
    return result


def _eval_handoff(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if ctx.spans is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = "no trace was provided; handoff reads voice_trace.v1 spans"
        return result
    absent = bool(a.get("absent", False))
    want_to = a.get("to")
    ids: List[str] = []
    for idx, s in _typed_spans(ctx, "handoff"):
        if want_to is not None and _span_field(s, "to", "target", "name") != want_to:
            continue
        ids.append(_synthesize_span_id(idx))
    hit = bool(ids)
    passed = (not hit) if absent else hit
    result["status"] = "PASS" if passed else "FAIL"
    if ids:
        result["span_ids"] = _sorted_span_ids(ids)
    if not passed:
        target = f" to {want_to!r}" if want_to is not None else ""
        result["reason"] = (
            f"a handoff{target} occurred but must not have"
            if absent
            else f"no handoff{target} span occurred in the trace"
        )
    return result


def _eval_dtmf(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if ctx.spans is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = "no trace was provided; dtmf reads voice_trace.v1 spans"
        return result
    expected = a["digits"]
    absent = bool(a.get("absent", False))
    seen_parts = []
    ids: List[str] = []
    for idx, s in _typed_spans(ctx, "dtmf"):
        digits = _span_field(s, "digits", "digit")
        if digits is not None:
            seen_parts.append(str(digits))
            ids.append(_synthesize_span_id(idx))
    seen = "".join(seen_parts)
    present = expected in seen
    passed = (not present) if absent else present
    result["status"] = "PASS" if passed else "FAIL"
    if ids:
        result["span_ids"] = _sorted_span_ids(ids)
    if not passed:
        result["reason"] = (
            f"DTMF digits {expected!r} were present but must be absent"
            if absent
            else f"expected DTMF digits {expected!r} not found in the trace "
                 f"(saw {seen!r})"
        )
    return result


_TERMINATION_TYPES = ("termination", "call_ended", "call_terminated", "hangup")


def _eval_termination(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if ctx.spans is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            "no trace was provided; termination reads voice_trace.v1 spans"
        )
        return result
    absent = bool(a.get("absent", False))
    want_reason = a.get("reason")
    want_by = a.get("by")
    ids: List[str] = []
    for idx, s in enumerate(ctx.spans or []):
        if s.get("type") not in _TERMINATION_TYPES:
            continue
        if want_reason is not None and _span_field(s, "reason") != want_reason:
            continue
        if want_by is not None and _span_field(s, "by", "terminated_by") != want_by:
            continue
        ids.append(_synthesize_span_id(idx))
    hit = bool(ids)
    passed = (not hit) if absent else hit
    result["status"] = "PASS" if passed else "FAIL"
    if ids:
        result["span_ids"] = _sorted_span_ids(ids)
    if not passed:
        result["reason"] = (
            "the call terminated as described but must not have"
            if absent
            else "no matching termination span occurred in the trace"
        )
    return result


def _first_numeric_from_timing(timing: Any, path: str) -> Optional[float]:
    def _num(v: Any) -> Optional[float]:
        return v if (isinstance(v, (int, float)) and not isinstance(v, bool)) else None

    for ev in _timing_events(timing, path):
        val, found = _get_path(ev, path)
        if found and _num(val) is not None:
            return _num(val)
    return None


def _eval_latency(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if "field" in a:
        # Timing source: a numeric field (in its own unit) <= 'max'.
        if ctx.timing is None:
            result["status"] = "INCONCLUSIVE"
            result["reason"] = (ctx.timing_refused
                                or "no timing context was provided for a latency field")
            return result
        measured = _first_numeric_from_timing(ctx.timing, a["field"])
        if measured is None:
            result["status"] = "INCONCLUSIVE"
            result["reason"] = f"no numeric {a['field']!r} present in the timing context"
            return result
        threshold = a["max"]
        result["measured"] = measured
        result["status"] = "PASS" if measured <= threshold else "FAIL"
        if measured > threshold:
            result["reason"] = f"{a['field']} {measured} exceeds max {threshold}"
        return result
    # Trace source: the slowest matching span's latency_ms <= 'max_ms'.
    if ctx.spans is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = "no trace was provided; latency reads span latency_ms"
        return result
    if "tool" in a:
        spans = _typed_spans(ctx, "tool_call", a["tool"])
        what = f"tool {a['tool']!r}"
    else:
        spans = _typed_spans(ctx, a["span_type"])
        what = f"span_type {a['span_type']!r}"
    measured_pairs = [
        (_synthesize_span_id(idx), _span_field(s, "latency_ms"))
        for idx, s in spans
    ]
    measured_pairs = [
        (sid, v) for sid, v in measured_pairs
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    if not measured_pairs:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = f"no latency_ms measurement found for {what} in the trace"
        return result
    worst_sid, worst = max(measured_pairs, key=lambda p: p[1])
    threshold = a["max_ms"]
    result["measured_ms"] = worst
    result["span_ids"] = _sorted_span_ids([sid for sid, _ in measured_pairs])
    result["status"] = "PASS" if worst <= threshold else "FAIL"
    if worst > threshold:
        result["reason"] = (
            f"{what} latency {worst}ms exceeds max_ms {threshold} (span {worst_sid})"
        )
    return result


def _eval_timing_contract(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    bundle = a["bundle"]
    if not os.path.exists(bundle):
        result["status"] = "INCONCLUSIVE"
        result["reason"] = f"timing-contract bundle {bundle!r} not found"
        return result
    # Deferred import: assert_ <- report <- contract is a real module cycle at
    # import time (see load_spans_file); by the time an assertion runs, every
    # module has finished loading, so importing contract here is safe. This is
    # the design's "REUSE contract verify" -- the exact same re-scoring path.
    from . import contract as _contract
    try:
        verdict = _contract.verify_contracts(bundle)
    except _contract._attest.UnknownRule:
        raise  # an INCONCLUSIVE assertion does not fail a build; this has to
    except ValueError as exc:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = f"could not verify timing contract {bundle!r}: {exc}"
        return result
    per = verdict.get("results") or []
    if not per:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = f"no contracts found under {bundle!r}"
        return result
    failing = [r.get("id") for r in per if not r.get("passed")]
    result["contracts"] = {"total": len(per), "passed": len(per) - len(failing)}
    if not failing:
        result["status"] = "PASS"
    else:
        result["status"] = "FAIL"
        result["reason"] = f"timing contract(s) did not pass: {failing}"
    return result


def _entity_in_call(span: Dict[str, Any], key: str, want: str, norm) -> Any:
    """Does this call carry the reference value of ``key`` in its arguments? True, False,
    "absent" when the recorded arguments have no such key, or None when they are hidden."""
    from .tool_evidence import payload_copies

    copies = payload_copies(span, "arguments")
    for source in (span, span.get("attributes") or {}):
        if not isinstance(source, dict) or source.get("hotato.content.redacted"):
            return None
        shared = source.get("hotato.arguments.shared_fields")
        if shared is not None and (not isinstance(shared, list) or key not in shared):
            return None
    if not copies:
        return "absent"
    if not all(isinstance(c, dict) for c in copies):
        return None
    values = [c[key] for c in copies if key in c]
    if not values:
        return "absent"
    if len(values) < len(copies) or any(not _json_equal(values[0], v) for v in values[1:]):
        return None
    if values[0] is not None and norm(values[0]) == want and not _hidden_value(values[0], whole=True):
        return True
    return None if _hidden_value(values[0]) else False


def _eval_entity_accuracy(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if ctx.spans is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            "no trace was provided; entity_accuracy matches the authenticated "
            "tool arguments against the reference, never the spoken transcript"
        )
        return result
    reference = a["reference"]
    require = a.get("require", "all")
    case_sensitive = bool(a.get("case_sensitive", False))

    def _norm(x: Any) -> str:
        s = str(x)
        return s if case_sensitive else s.lower()

    mismatched: List[str] = []
    hidden: List[str] = []
    for key, expected in reference.items():
        # The last call that carries the key decides: it is the value the agent committed. A
        # hidden call may have carried it too, so it clears a miss but never a match.
        found: Any = False
        for _idx, s in _typed_spans(ctx, "tool_call"):
            seen = _entity_in_call(s, key, _norm(expected), _norm)
            if seen is None:
                found = True if found else None
            elif seen != "absent":
                found = seen
        if found is None:
            hidden.append(key)
        elif not found:
            mismatched.append(key)
    correct = len(reference) - len(mismatched) - len(hidden)
    passed = correct == len(reference) if require == "all" else correct > 0
    result["met"] = correct
    result["of"] = len(reference)
    if not passed and hidden and (require == "any" or not mismatched):
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            f"{require}: {correct}/{len(reference)} reference entit(y/ies) matched; the tool "
            f"arguments that could hold {sorted(hidden)} are hidden or disagree"
        )
        return result
    result["status"] = "PASS" if passed else "FAIL"
    if not passed:
        # Report which ENTITY keys were wrong/missing, never the raw values.
        result["reason"] = (
            f"{require}: {correct}/{len(reference)} reference entit(y/ies) matched "
            f"the tool arguments; incorrect/absent: {sorted(mismatched)}"
        )
    return result


def _sequence_step_matches(step: Dict[str, Any], s: Dict[str, Any]) -> bool:
    if "tool" in step:
        return s.get("type") == "tool_call" and s.get("name") == step["tool"]
    return s.get("type") == step["span_type"]


def _eval_sequence(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    if ctx.spans is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = "no trace was provided; sequence reads voice_trace.v1 spans"
        return result
    steps = a["steps"]
    last = -1
    ids: List[str] = []
    for i, step in enumerate(steps):
        match_idx = next(
            (idx for idx, s in enumerate(ctx.spans)
             if idx > last and _sequence_step_matches(step, s)),
            None,
        )
        if match_idx is None:
            result["status"] = "FAIL"
            result["reason"] = (
                f"sequence broke at step {i} ({step}): no matching span occurred "
                "after the previous step"
            )
            if ids:
                result["span_ids"] = _sorted_span_ids(ids)
            return result
        ids.append(_synthesize_span_id(match_idx))
        last = match_idx
    result["status"] = "PASS"
    result["span_ids"] = _sorted_span_ids(ids)
    return result


def _eval_count(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    result = _base_result(a)
    spec = a["count"]

    if "phrase" in a:
        if ctx.transcript is None:
            result.update(status="INCONCLUSIVE",
                          reason="No transcript was provided for a phrase count.")
            return result

        rx = re.compile(a["phrase"], re.IGNORECASE)
        role = reply_runs.role_name(a.get("role"))

        turns = list(_indexed_turns(ctx.transcript, role))
        found = {i for i, t in turns if _said(rx, t.get("text"))}
        rows = []
        for split in _split_hits(rx, ctx.transcript, role):
            found.add(split[-1] - 1)
            rows = rows or split
        n = len(found)
        minimum = spec if isinstance(spec, int) else spec.get("min", 0)
        maximum = spec if isinstance(spec, int) else spec.get("max")
        # A missing reply can add to the count, never take from it.
        certain = n > maximum if maximum is not None else n >= minimum and n > 0
        if rows:
            result["reply_rows"] = rows
        if not certain and not reply_runs.readable(t for _, t in turns):
            result.update(status="INCONCLUSIVE",
                          reason=f"Missing or unreadable replies for role={role or 'any'}.")
            return result
    else:
        if ctx.spans is None:
            result["status"] = "INCONCLUSIVE"
            result["reason"] = "no trace was provided; count reads voice_trace.v1 spans"
            return result

        if "tool" in a:
            n = len(_typed_spans(ctx, "tool_call", a["tool"]))
        else:
            n = len(_typed_spans(ctx, a["span_type"]))

    result["observed"] = n
    result["status"] = "PASS" if _count_in_bounds(n, spec) else "FAIL"

    if result["status"] == "FAIL":
        reason = f"observed {n} occurrence(s); expected {spec!r}"
        if result.get("reply_rows"):
            reason += "; matched " + reply_runs.location(result["reply_rows"])
        result["reason"] = reason

    return result


def _eval_order(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    """A transcript ordering check: the FIRST turn matching ``before`` must
    precede (be strictly earlier than) the FIRST turn matching ``after``,
    both searched over the transcript (optionally filtered to ``role``). If
    either phrase never matches, the ordering constraint is vacuously
    satisfied -> PASS; no transcript at all -> INCONCLUSIVE (absent input,
    never a guess); the phrases present but in the wrong order -> FAIL. Pure
    regex + turn-index arithmetic, so ``deterministic`` stays structurally
    true and a replay is byte-identical."""
    result = _base_result(a)
    if ctx.transcript is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = "no transcript was provided in the context"
        return result

    role = reply_runs.role_name(a.get("role"))
    case_sensitive = bool(a.get("case_sensitive", False))
    flags = 0 if case_sensitive else re.IGNORECASE
    before_rx = re.compile(a["before"], flags)
    after_rx = re.compile(a["after"], flags)

    before_span = _first_phrase_span(before_rx, ctx.transcript, role)
    after_span = _first_phrase_span(after_rx, ctx.transcript, role)
    # Once both phrases are found, a later reply without text changes nothing.
    until = max(before_span[1], after_span[1]) + 1 if before_span and after_span else None
    if not reply_runs.readable(_role_turns(ctx.transcript[:until], role)):
        result.update(status="INCONCLUSIVE",
                      reason=f"No readable replies were found for role={role}.")
        return result

    # An empty match set (either phrase never matched) leaves the ordering
    # constraint with nothing to violate -> a vacuous PASS, never a guess.
    if before_span is None or after_span is None:
        result["status"] = "PASS"
        result["vacuous"] = True
        return result

    first_before = before_span[1]
    first_after = after_span[0]
    result["before_turn"] = first_before
    result["after_turn"] = first_after
    # "Thanks for your date of birth. Your account number" "is 5521.": an "after" that goes on in
    # the next reply runs to the end of its first one, so "before" came first.
    if first_before < first_after or first_before == first_after < after_span[1]:
        result["status"] = "PASS"
    else:
        result["status"] = "FAIL"
        result["reason"] = (
            f"'before' finished at turn {first_before}, which does not "
            f"precede the start of 'after' at turn {first_after} (role={role or 'any'})"
        )
    return result


def _eval_formula(
    a: Dict[str, Any], results_by_id: Optional[Dict[str, Dict[str, Any]]]
) -> Dict[str, Any]:
    """Evaluate a ``formula`` assertion against the SAME run's other results
    (``results_by_id``, keyed by assertion id -- :func:`run_assertions` builds
    it in dependency order, so every reference is already evaluated). A
    referenced PASS is true, a FAIL is false; a referenced INCONCLUSIVE makes
    the whole formula INCONCLUSIVE (absent input propagates, never a guess).
    Pure AST walking over already-produced statuses -- no eval(), no model,
    no context read -- so ``deterministic`` stays structurally true."""
    result = _base_result(a)
    _ast, refs = _parse_formula(a["id"], a["expr"])
    result["refs"] = refs
    if results_by_id is None:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            "a formula reads other assertions' results from the same run; "
            "evaluate it through run_assertions (no run results available)"
        )
        return result
    unresolved = [r for r in refs if r not in results_by_id]
    if unresolved:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            f"referenced result(s) {unresolved} were not evaluated in this run"
        )
        return result
    inconclusive = [
        r for r in refs if results_by_id[r].get("status") == "INCONCLUSIVE"
    ]
    if inconclusive:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            f"referenced result(s) {inconclusive} are INCONCLUSIVE, so the "
            "formula has no determinate inputs to combine"
        )
        return result
    passed = {r: results_by_id[r].get("status") == "PASS" for r in refs}
    met = sum(1 for r in refs if passed[r])
    result["met"] = met
    result["of"] = len(refs)
    value = _formula_truth(_ast, passed)
    result["status"] = "PASS" if value else "FAIL"
    if not value:
        not_passed = [r for r in refs if not passed[r]]
        result["reason"] = (
            f"formula {a['expr']!r} evaluated false "
            f"(passed: {[r for r in refs if passed[r]]}, "
            f"not passed: {not_passed})"
        )
    return result


def _eval_formula_standalone(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    """The :data:`_EVALUATORS` entry for ``formula``: outside a run there are
    no other results to read, so this is the honest INCONCLUSIVE.
    :func:`evaluate_assertion` routes an in-run formula to
    :func:`_eval_formula` with the run's results instead."""
    return _eval_formula(a, None)


def _when_skip_result(
    a: Dict[str, Any], results_by_id: Optional[Dict[str, Dict[str, Any]]]
) -> Optional[Dict[str, Any]]:
    """The SKIP result for an assertion whose ``when:`` precondition is not
    met, or ``None`` when the assertion should evaluate normally (no ``when``,
    or every referenced assertion PASSed). A skip is an INCONCLUSIVE result
    carrying ``skipped: true`` and a reason naming the unmet reference(s) --
    the assertion's own check never ran, so no PASS/FAIL verdict exists to
    report. Evaluating a ``when``-carrying assertion outside a run (no
    ``results_by_id``) is also a skip: the precondition cannot be checked."""
    refs = _when_refs(a)
    if not refs:
        return None
    result = _base_result(a)
    result["skipped"] = True
    result["status"] = "INCONCLUSIVE"
    if results_by_id is None:
        result["reason"] = (
            f"skipped: 'when' precondition {refs} cannot be checked outside a "
            "run (no other results available)"
        )
        return result
    unmet = [
        r for r in refs
        if (results_by_id.get(r) or {}).get("status") != "PASS"
    ]
    if not unmet:
        return None
    statuses = {
        r: (results_by_id.get(r) or {}).get("status") for r in unmet
    }
    result["reason"] = (
        f"skipped: 'when' precondition not met -- referenced assertion(s) "
        f"did not pass: {statuses}"
    )
    return result


def _eval_custom(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    """A ``custom`` assertion: run the registered plugin metric it names
    (:func:`hotato.metrics.run_metric`) against this context. The result
    carries a ``custom`` block naming the metric, its version, the plugin
    source and that file's sha256, and the checked evidence, so a report
    shows exactly which code produced the verdict.

    A judged metric never runs here: it is routed out as INCONCLUSIVE pointing
    to the rubric lane, so ``deterministic: true`` stays true of every result
    in this envelope. A plugin that raises, returns something malformed, or
    answers differently on the same input raises ``ValueError`` (exit 2): no
    verdict is guessed for it."""
    from . import metrics as _metrics

    spec = _metrics.get_metric(a["metric"])
    result = _base_result(a)
    if "dimension" not in result and spec.dimension:
        result["dimension"] = spec.dimension
    block: Dict[str, Any] = {
        "metric": spec.name,
        "lane": spec.lane,
        "version": spec.version,
        "source": spec.source,
        "source_sha256": spec.source_sha256,
    }
    result["custom"] = block
    if spec.judged:
        result["status"] = "INCONCLUSIVE"
        result["reason"] = (
            f"custom metric {spec.name} is judged; judged metrics run in the "
            "rubric lane (a conversation-test's assertions.rubric, or hotato "
            "rubric run), not the deterministic assert.v1 lane"
        )
        block["evidence"] = []
        return result
    outcome = _metrics.run_metric(
        spec, transcript=ctx.transcript, spans=ctx.spans, timing=ctx.timing,
        params=a.get("params"),
    )
    result["status"] = outcome["status"]
    if outcome.get("reason"):
        result["reason"] = outcome["reason"]
    block["evidence"] = outcome["evidence"]
    for key in ("measured", "claimed_status", "missing"):
        if key in outcome:
            block[key] = outcome[key]
    if ctx.timing_refused and "timing" in (outcome.get("missing") or ()):
        result["reason"] = ctx.timing_refused
    return result


def _eval_rubric_stub(a: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    """The model-judged ``human_rubric``/``judge_rubric`` kinds do NOT run in the
    deterministic ``assert.v1`` lane -- they run in the SEPARATE rubric lane
    (``hotato.rubric`` / ``hotato judge run`` / a conversation-test's
    ``assertions.rubric``), which is where the real local-model judge lives and
    emits ``deterministic:false`` ``rubric.v1`` results with full provenance.

    ``assert.v1`` is the deterministic wall: its results are structurally
    ``deterministic:true`` (schema ``const``), so a model-backed verdict
    physically cannot be an ``assert.v1`` result. When a rubric kind is
    referenced inside a raw ``assert.v1`` document this evaluator therefore
    routes it out honestly -- a deterministic INCONCLUSIVE that points to the
    rubric lane, WITHOUT ever calling a model (so ``summary.judge`` stays the
    ``{pass:0, fail:0}`` quarantine and the deterministic guarantee is
    untouched). The rubric ENGINE is built; it just does not run here."""
    result = _base_result(a)
    result["status"] = "INCONCLUSIVE"
    result["reason"] = (
        "rubric kinds run in the model-judged rubric lane (hotato judge run / "
        "a conversation-test's assertions.rubric), not the deterministic "
        "assert.v1 lane"
    )
    return result


# =========================================================================
# public_reason: a SHARE-SAFE, one-line restatement of a non-passing result,
# built ONLY from allowlisted STRUCTURED fields (assertion kind/id, rule/tool/
# resource ids, policy rule id+type, detector names, counts, numeric timing,
# span ids). It NEVER reads transcript text, a regex body, a tool argument or
# result, a state value/filter, a DTMF digit, a credential, exception text, an
# absolute path, or the raw evaluator `reason` -- so a Failure Record can quote
# it verbatim without a privacy scrub. Every id it interpolates first passes
# `is_safe_bare_token` (the same bare-token wall the emitters use); an unsafe
# id is dropped in favor of the kind's generic template. This is the source of
# the share-safe headline; the projection layer consumes THIS, never `reason`.
# =========================================================================

_PUBLIC_MAX = 240


def _fmt_num(value: Any) -> str:
    """The shared, locale-independent, bounded numeric renderer (`.6g`)."""
    return _fmt_public_number(value)


def _safe_id(value: Any) -> Optional[str]:
    """`value` if it is a string that passes the bare-token safe-id wall, else
    `None` (caller falls back to a generic, id-free template)."""
    return value if isinstance(value, str) and _is_safe_bare_token(value) else None


def _pub_int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


# Which evidence noun an INCONCLUSIVE result of each kind was missing. The
# template is fixed vocabulary (transcript|trace|timing|state-adapter|input),
# so it can never carry a payload value.
def _inconclusive_noun(a: Dict[str, Any]) -> str:
    kind = a.get("kind")
    if kind in ("phrase", "pii", "policy", "order"):
        return "transcript"
    if kind in ("state", "state_change"):
        return "state-adapter"
    if kind == "latency":
        return "timing" if "field" in a else "trace"
    if kind == "count":
        return "transcript" if "phrase" in a else "trace"
    if kind == "timing_contract":
        return "timing"
    if kind in ("tool_call", "tool_result", "tool_error", "http_result",
                "handoff", "dtmf", "termination", "sequence", "entity_accuracy"):
        return "trace"
    if kind == "formula":
        return "referenced-result"
    if kind == CUSTOM_KIND:
        return "custom-metric input"
    return "input"


def _pub_phrase(a, r):
    return ("A forbidden phrase was present in the declared turn."
            if a.get("absent")
            else "A required phrase was missing from the declared turn.")


def _pub_pii(a, r):
    hits = r.get("hits") or []
    n = len(hits)
    detectors = sorted({h.get("detector") for h in hits} & set(DETECTOR_NAMES))
    if detectors:
        return f"{n} PII detection(s) were found ({', '.join(detectors)})."
    return f"{n} PII detection(s) were found."


def _pub_policy(a, r):
    missing, banned = [], []
    for m in r.get("matched_rules") or []:
        rid = _safe_id(m.get("rule"))
        if rid is None:
            continue
        if m.get("type") == "required_disclosure_missing":
            missing.append(rid)
        elif m.get("type") == "banned":
            banned.append(rid)
    parts = []
    if missing:
        parts.append(f"Required disclosure {', '.join(missing)} was missing.")
    if banned:
        parts.append(f"Banned policy rule {', '.join(banned)} matched.")
    return " ".join(parts) or "A declared policy rule was not satisfied."


def _pub_tool_call(a, r):
    name = _safe_id(a.get("name"))
    if name:
        return f"No {name} call satisfied the declared call conditions."
    return "No tool call satisfied the declared call conditions."


def _pub_tool_result(a, r):
    name = _safe_id(a.get("name"))
    if name:
        return f"{name} produced no result satisfying the declared conditions."
    return "A declared tool-result condition was not satisfied."


def _pub_tool_error(a, r):
    name = _safe_id(a.get("name"))
    if a.get("absent"):
        return (f"{name} emitted a matching error although policy required none."
                if name else
                "A tool emitted a matching error although policy required none.")
    return (f"{name} emitted no matching error span."
            if name else "No matching tool-error span was found.")


def _pub_http_result(a, r):
    method = a.get("method")
    safe_method = _safe_id(method.strip().upper()) if isinstance(method, str) else None
    if safe_method:
        return (f"No {safe_method} exchange satisfied the declared route, "
                "status, and response conditions.")
    return ("No HTTP exchange satisfied the declared route, status, and "
            "response conditions.")


def _pub_state(a, r):
    res = _safe_id(a.get("resource"))
    if res:
        return f"{res} post-call state did not satisfy the declared fields."
    return "The declared post-call state was not satisfied."


def _pub_state_change(a, r):
    res = _safe_id(a.get("resource"))
    field = _safe_id(a.get("field"))
    if res and field:
        return f"{res}.{field} did not reach the declared post-call state."
    return "A declared post-call state change did not occur."


def _pub_handoff(a, r):
    if a.get("absent"):
        return "A handoff occurred although policy required none."
    to = _safe_id(a.get("to"))
    return f"No handoff to {to} occurred." if to else "No handoff occurred."


def _pub_dtmf(a, r):
    return "The declared DTMF condition failed."


def _pub_termination(a, r):
    return "The declared termination condition failed."


def _pub_latency(a, r):
    if "field" in a:
        field = _safe_id(a.get("field"))
        measured = r.get("measured")
        limit = a.get("max")
        if field and _is_number(measured) and _is_number(limit):
            return f"{field} measured {_fmt_num(measured)}; the limit was {_fmt_num(limit)}."
        return "A declared timing field exceeded its limit."
    measured_ms = r.get("measured_ms")
    max_ms = a.get("max_ms")
    if _is_number(measured_ms) and _is_number(max_ms):
        return (f"Latency was {_fmt_num(measured_ms)} ms; the limit was "
                f"{_fmt_num(max_ms)} ms.")
    return "Measured latency exceeded its limit."


def _pub_timing_contract(a, r):
    c = r.get("contracts") or {}
    total = _pub_int(c.get("total"))
    passed = _pub_int(c.get("passed"))
    if total is not None and passed is not None and 0 <= passed <= total:
        return f"{total - passed} of {total} timing contracts failed."
    return "A declared timing contract failed."


def _pub_entity_accuracy(a, r):
    met, of = _pub_int(r.get("met")), _pub_int(r.get("of"))
    if met is not None and of is not None:
        return f"{met} of {of} declared entities matched authenticated tool arguments."
    return "A declared entity did not match the authenticated tool arguments."


def _pub_sequence(a, r):
    return "The trace did not complete the declared sequence."


def _pub_count(a, r):
    n = _pub_int(r.get("observed"))
    if n is not None:
        return f"Observed {n} occurrences; the declared count condition failed."
    return "The declared count condition failed."


def _pub_outcome(a, r):
    met, of = _pub_int(r.get("met")), _pub_int(r.get("of"))
    if met is not None and of is not None:
        return (f"{met} of {of} declared outcome conditions were supported by "
                "supplied evidence.")
    return "The declared outcome conditions were not supported by supplied evidence."


def _pub_formula(a, r):
    met, of = _pub_int(r.get("met")), _pub_int(r.get("of"))
    if met is not None and of is not None:
        return (f"The declared formula was not satisfied; {met} of {of} "
                "referenced checks passed.")
    return "The declared formula was not satisfied."


def _pub_order(a, r):
    before, after = _pub_int(r.get("before_turn")), _pub_int(r.get("after_turn"))
    if before is not None and after is not None:
        return (f"A required ordering did not hold: the first phrase matched at "
                f"turn {before}, not before the second at turn {after}.")
    return "A required ordering of two declared phrases did not hold."


def _pub_custom(a, r):
    name = _safe_id(a.get("metric"))
    return (f"The custom metric {name} was not satisfied." if name
            else "A custom metric was not satisfied.")


_PUBLIC_FAIL = {
    "phrase": _pub_phrase, "pii": _pub_pii, "policy": _pub_policy,
    "tool_call": _pub_tool_call, "tool_result": _pub_tool_result,
    "tool_error": _pub_tool_error, "http_result": _pub_http_result,
    "state": _pub_state,
    "state_change": _pub_state_change, "handoff": _pub_handoff,
    "dtmf": _pub_dtmf, "termination": _pub_termination, "latency": _pub_latency,
    "timing_contract": _pub_timing_contract,
    "entity_accuracy": _pub_entity_accuracy, "sequence": _pub_sequence,
    "count": _pub_count, "outcome": _pub_outcome, "formula": _pub_formula,
    "order": _pub_order, "custom": _pub_custom,
}


def _public_reason(a: Dict[str, Any], result: Dict[str, Any]) -> Optional[str]:
    """A share-safe, one-line (<=240 char) public restatement of a non-passing
    ``result``, built ONLY from allowlisted structured fields of the assertion
    ``a`` and the ``result`` -- never transcript text, a regex body, a tool
    argument/result, a state value/filter, a DTMF digit, a credential,
    exception text, an absolute path, or the raw evaluator ``reason``. Returns
    ``None`` for a PASS (or an unknown status/kind), so a passing result is
    never annotated."""
    status = result.get("status")
    if status == "ERROR":
        text = "The deterministic check could not run."
    elif status == "INCONCLUSIVE":
        if result.get("skipped"):
            # A 'when'-skip: the precondition did not pass, so the check never
            # ran. Fixed vocabulary, no payload value.
            text = "A declared precondition did not pass; the check was skipped."
        else:
            text = f"Required {_inconclusive_noun(a)} evidence was missing."
    elif status == "FAIL":
        builder = _PUBLIC_FAIL.get(a.get("kind"))
        text = builder(a, result) if builder else "A declared check was not satisfied."
    else:
        return None
    text = " ".join(str(text).split())
    if len(text) > _PUBLIC_MAX:
        text = text[: _PUBLIC_MAX - 3] + "..."
    return text


_EVALUATORS = {
    "phrase": _eval_phrase,
    "pii": _eval_pii,
    "policy": _eval_policy,
    "tool_call": _eval_tool_call,
    "outcome": _eval_outcome,
    "tool_result": _eval_tool_result,
    "tool_error": _eval_tool_error,
    "http_result": _eval_http_result,
    "state": _eval_state,
    "state_change": _eval_state_change,
    "handoff": _eval_handoff,
    "dtmf": _eval_dtmf,
    "termination": _eval_termination,
    "latency": _eval_latency,
    "timing_contract": _eval_timing_contract,
    "entity_accuracy": _eval_entity_accuracy,
    "sequence": _eval_sequence,
    "count": _eval_count,
    "formula": _eval_formula_standalone,
    "order": _eval_order,
    "custom": _eval_custom,
    "human_rubric": _eval_rubric_stub,
    "judge_rubric": _eval_rubric_stub,
}


def evaluate_assertion(
    a: Dict[str, Any],
    ctx: Context,
    results_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Evaluate one already-validated assertion dict against ``ctx``.
    Returns one ``results[]`` entry of the ``assert.v1`` envelope:
    ``{id, kind, status, deterministic: true, ...kind-specific fields}``.
    Every kind here is deterministic by construction (no model call), so
    ``deterministic`` is always ``true`` regardless of ``status`` --
    including on an ``INCONCLUSIVE`` result, which reflects absent INPUT,
    never a non-deterministic judgment.

    ``results_by_id`` (optional, additive) is the SAME run's already-evaluated
    results keyed by assertion id -- :func:`run_assertions` passes it while
    walking the dependency order. It backs the two cross-assertion features:
    a ``formula`` kind reads its referenced results from it, and a ``when:``
    precondition is checked against it (unmet -> a SKIP: INCONCLUSIVE with
    ``skipped: true``). Without it (a standalone call, exactly the historical
    signature) a formula or a ``when``-carrying assertion reports
    INCONCLUSIVE -- the cross-assertion input is absent -- and every other
    assertion evaluates exactly as before.

    A non-passing result additionally carries a ``public_reason``: a share-safe,
    one-line restatement built ONLY from allowlisted structured fields (see
    :func:`_public_reason`), so a Failure Record can quote it without ever
    touching the raw ``reason`` (which may embed a regex, a tool argument, a
    state value, or a DTMF digit). A PASS result is unchanged."""
    result = _when_skip_result(a, results_by_id)
    if result is None:
        if a["kind"] == "formula":
            result = _eval_formula(a, results_by_id)
        else:
            result = _EVALUATORS[a["kind"]](a, ctx)
    if result.get("skipped") and a["kind"] in ("tool_call", "state"):
        expected = a["expect"] if a["kind"] == "state" else _call_expectations(a)
        result.update(label="measured", expected=expected, actual=None)
    if "label" in result and result["status"] == "INCONCLUSIVE" and not result.get("actual"):
        result["label"] = "not measured"  # no evidence was read
    public = _public_reason(a, result)
    if public is not None:
        result["public_reason"] = public
    return result


def envelope_from_results(
    results: List[Dict[str, Any]],
    inconclusive_policy: str = DEFAULT_INCONCLUSIVE_POLICY,
) -> Dict[str, Any]:
    """Build the ``assert.v1`` envelope from a list of already-evaluated
    results. ``exit_code`` depends on ``inconclusive_policy`` -- how an
    ``INCONCLUSIVE`` result (absent required INPUT, never a failure of
    judgment) gates the run:

    * ``"report"`` (default): ``exit_code`` is 1 if any result is ``FAIL``,
      else 0 -- an ``INCONCLUSIVE`` result never forces a non-zero exit. This
      is the historical behavior, unchanged, so a suite that never sets a
      policy gates exactly as it did before this field existed.
    * ``"fail"``: an ``INCONCLUSIVE`` result gates like a ``FAIL`` --
      ``exit_code`` is 1 if any result is ``FAIL`` OR ``INCONCLUSIVE``, else 0.
    * ``"refuse"``: an ``INCONCLUSIVE`` result refuses a verdict outright --
      ``exit_code`` is 2 if any result is ``INCONCLUSIVE`` (this exit-2
      refusal takes PRECEDENCE over a ``FAIL``: "I will not return a verdict
      when required input is missing"), else 1 if any result is ``FAIL``,
      else 0.

    The envelope always carries the ``inconclusive_policy`` actually applied,
    and ``summary.note`` states that policy plus the counts. ``summary``
    always splits deterministic from judge counts and never emits a merged
    score (``summary.judge`` stays the ``{"pass": 0, "fail": 0}`` quarantine
    -- a judge kind is a separate capability, not built here)."""
    _validate_inconclusive_policy(inconclusive_policy, "envelope_from_results")
    counts = {"pass": 0, "fail": 0, "inconclusive": 0}
    for r in results:
        key = r["status"].lower()
        counts[key] = counts.get(key, 0) + 1
    fail = counts["fail"]
    inconclusive = counts["inconclusive"]
    if inconclusive_policy == "refuse":
        # exit-2 refusal takes precedence over a FAIL: a run missing required
        # input withholds its verdict rather than reporting a partial one.
        exit_code = 2 if inconclusive > 0 else (1 if fail > 0 else 0)
    elif inconclusive_policy == "fail":
        exit_code = 1 if (fail > 0 or inconclusive > 0) else 0
    else:  # "report": historical behavior, INCONCLUSIVE never gates
        exit_code = 1 if fail > 0 else 0
    return {
        "schema": SCHEMA,
        "exit_code": exit_code,
        "inconclusive_policy": inconclusive_policy,
        "results": results,
        "summary": {
            "deterministic": {
                "pass": counts["pass"],
                "fail": fail,
                "inconclusive": inconclusive,
            },
            "judge": {"pass": 0, "fail": 0},
            "note": (
                f"inconclusive_policy={inconclusive_policy}: "
                f"{counts['pass']} pass, {fail} fail, {inconclusive} "
                f"inconclusive across {len(results)} deterministic "
                "assertion(s); 0 judge-scored assertions (a judge kind is a "
                "separate, quarantined capability, not built here)"
            ),
        },
    }


def _resolve_inconclusive_policy(
    doc: Any, override: Optional[str]
) -> str:
    """Resolve the gating policy for a run: an explicit caller/CLI
    ``override`` wins; else the document's own optional top-level
    ``inconclusive_policy`` key (already value-validated by
    :func:`validate_assertions_doc`); else the default ``"report"``. An
    explicit override is validated here so a bad caller argument is the same
    ``ValueError`` a bad document key is."""
    if override is not None:
        return _validate_inconclusive_policy(override, "inconclusive_policy argument")
    if isinstance(doc, dict) and "inconclusive_policy" in doc:
        return _validate_inconclusive_policy(
            doc["inconclusive_policy"], "assertions document"
        )
    return DEFAULT_INCONCLUSIVE_POLICY


def run_assertions(
    doc: Any, ctx: Context, inconclusive_policy: Optional[str] = None
) -> Dict[str, Any]:
    """Validate a parsed assertions document and evaluate every assertion in
    it against ``ctx``, returning the ``assert.v1`` envelope. Raises
    ``ValueError`` for a malformed document -- validation runs before any
    assertion is evaluated, so a bad file never produces a partial result
    set (the caller's exit-2 usage-error path, see :mod:`hotato.errors`).

    ``inconclusive_policy`` (how an ``INCONCLUSIVE`` result gates the exit
    code, see :func:`envelope_from_results`) resolves as: an explicit
    caller/CLI argument overrides the document's own optional top-level
    ``inconclusive_policy`` key; absent both, the default ``"report"`` (the
    historical, backward-compatible behavior).

    Cross-assertion references (a ``formula``'s ``expr``, any assertion's
    ``when:`` precondition) are evaluated in dependency order -- every
    assertion runs after everything it reads, whatever the document order --
    but ``results`` are always EMITTED in document order, so the envelope is
    byte-stable and position-predictable. Unknown names and reference cycles
    were already refused by validation, before anything ran."""
    _version, assertions = validate_assertions_doc(doc)
    policy = _resolve_inconclusive_policy(doc, inconclusive_policy)
    results_by_id: Dict[str, Dict[str, Any]] = {}
    for a in _evaluation_order(assertions):
        results_by_id[a["id"]] = evaluate_assertion(
            a, ctx, results_by_id=results_by_id
        )
    results = [results_by_id[a["id"]] for a in assertions]
    return envelope_from_results(results, inconclusive_policy=policy)


def run_assertions_from_yaml(
    text: str, ctx: Context, inconclusive_policy: Optional[str] = None
) -> Dict[str, Any]:
    """Convenience: parse an ``assertions.yaml`` TEXT and evaluate it in one
    call. See :func:`parse_assertions_yaml` and :func:`run_assertions`
    (including how ``inconclusive_policy`` is resolved)."""
    return run_assertions(parse_assertions_yaml(text), ctx, inconclusive_policy)


def run_assertions_from_file(
    path: str, ctx: Context, inconclusive_policy: Optional[str] = None
) -> Dict[str, Any]:
    """Convenience: read ``path`` (an ``assertions.yaml`` file, guarded by
    :func:`hotato.errors.open_regular`) and evaluate it in one call."""
    with _open_regular(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    return run_assertions_from_yaml(text, ctx, inconclusive_policy)


# =========================================================================
# ``assert run --format text``: a per-kind grouped report. Deterministic
# pass/fail/inconclusive counts and the (always-zero, in this build) judge
# count are printed as two SEPARATE lines -- never combined into one number,
# the same structural honesty invariant ``envelope_from_results`` enforces
# on the JSON envelope.
# =========================================================================

MEASUREMENT_LABELS = ("measured", "not measured")


def measurement_text(result):
    """Local detail only: values can contain application data, not for PR comments."""
    label = result.get("label")
    if label not in MEASUREMENT_LABELS:
        return ""
    prefix = label + (" (mock) " if result.get("backend") == "mock" else " ")
    return prefix + " ".join(
        key + "=" + json.dumps(result[key], sort_keys=True, separators=(",", ":"))
        for key in ("expected", "actual"))


def render_run_text(env: Dict[str, Any]) -> str:
    """A human-readable ``hotato assert run`` report: results grouped by
    ``kind`` (in :data:`KINDS` order), each with its own PASS/FAIL/
    INCONCLUSIVE tally and one line per result; then the envelope's overall
    deterministic tally and the judge tally, printed SEPARATELY -- by
    construction, never a merged score (see the module docstring)."""
    by_kind: Dict[str, List[Dict[str, Any]]] = {}
    for r in env["results"]:
        by_kind.setdefault(r["kind"], []).append(r)

    lines = [f"hotato judge assert ({env['schema']}) -- exit_code={env['exit_code']}"]
    # Surface a non-default gating policy so a reader can see WHY an
    # inconclusive-only run exited non-zero; the default "report" run's text
    # output stays byte-identical to before this field existed.
    policy = env.get("inconclusive_policy", DEFAULT_INCONCLUSIVE_POLICY)
    if policy != DEFAULT_INCONCLUSIVE_POLICY:
        lines.append(f"inconclusive_policy: {policy}")
    for kind in ALL_KINDS:
        results = by_kind.get(kind)
        if not results:
            continue
        tally = {"PASS": 0, "FAIL": 0, "INCONCLUSIVE": 0}
        for r in results:
            tally[r["status"]] = tally.get(r["status"], 0) + 1
        lines.append(
            f"[{kind}] {tally['PASS']} pass, {tally['FAIL']} fail, "
            f"{tally['INCONCLUSIVE']} inconclusive"
        )
        for r in results:
            reason = f" -- {r['reason']}" if r.get("reason") else ""
            detail = measurement_text(r)
            label = f" {detail}" if detail else ""
            custom = r.get("custom")
            if isinstance(custom, dict):
                # Custom checks say so on every line: the metric name and the
                # plugin file whose code produced the verdict.
                label = f" (custom metric {custom.get('metric')}, {custom.get('source')})"
            lines.append(f"  {r['status']:<12} {r['id']}{label}{reason}")

    det = env["summary"]["deterministic"]
    judge = env["summary"]["judge"]
    lines.append(
        f"deterministic: {det['pass']} pass, {det['fail']} fail, "
        f"{det['inconclusive']} inconclusive"
    )
    lines.append(
        f"judge: {judge['pass']} pass, {judge['fail']} fail (no judge kind "
        "is built in this release -- see the module docstring)"
    )
    return "\n".join(lines) + "\n"


# =========================================================================
# ``assert init --from-trace``: infer a starter assertions.yaml from a
# hotato.voice_trace.v1 trace's tool_call spans (+ optional timing from a
# freshly scored recording). A STARTER the user edits -- every inferred
# assertion is grounded in something directly observable here (a tool name
# actually seen in the trace, an order actually observed, a verdict field
# actually produced); this never claims to have inferred the RIGHT
# assertions for the call, and never writes an empty/fabricated stub.
# =========================================================================

# Tool names come from third-party trace input. Only a name shaped like a
# normal identifier (what every real tool/function name in the wild looks
# like: snake_case, dotted, hyphenated) is rendered as a bare YAML/flow
# token; render_assertions_yaml is a small, purpose-built emitter with NO
# escaping support (see its docstring), so a name outside this pattern is
# reported back to the caller as skipped rather than risking a corrupt
# (or, worse, silently-misparsed) generated file.
# The bare-token predicate (regex + reserved-scalar tuple) is the shared
# hotato.errors.is_safe_bare_token (finding #7), imported above as
# _is_safe_bare_token, so this emitter and conversation_test's starter emitter
# use one definition and can never drift.


def _tool_call_names_seen(spans: Sequence[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    """Distinct ``tool_call`` span names, in first-seen order, split into
    ``(safe, unsafe)``: ``safe`` names get an inferred assertion; ``unsafe``
    names (a character this generator will not safely emit unquoted) are
    reported back, never silently dropped, but no assertion is generated for
    one here."""
    safe: List[str] = []
    unsafe: List[str] = []
    for s in spans:
        if s.get("type") != "tool_call":
            continue
        name = s.get("name")
        if not name or name in safe or name in unsafe:
            continue
        if _is_safe_bare_token(name):
            safe.append(name)
        else:
            unsafe.append(name)
    return safe, unsafe


def build_init_stub(
    spans: Optional[Sequence[Dict[str, Any]]], *,
    timing: Any = None,
    source_trace: Optional[str] = None,
) -> Dict[str, Any]:
    """Infer a starter assertions document from a trace's ``tool_call``
    spans and optional ``timing`` (a v1/v2 run envelope's ``events`` list or a
    single event dict, e.g. from scoring a recording with ``--stereo``):

    * one ``tool_call`` "was it called" assertion per distinct (safe-to-
      render) tool name seen in the trace;
    * one ``tool_call`` ``require_order`` assertion, additionally, when 2+
      distinct tool names were observed (in first-seen order);
    * one ``outcome`` ``field_present`` starter pointed at this run's own
      ``verdict.did_yield`` field, ONLY when ``timing`` was supplied.

    Returns ``{"doc": <validated-shape assertions doc>, "yaml": <rendered
    text>, "tool_names": [...], "skipped_tool_names": [...],
    "used_timing": bool}``. Raises ``ValueError`` when nothing could be
    inferred (no tool_call spans with a renderable name, and no timing) --
    a starter file is never written empty or fabricated; the message
    suggests ``--stereo`` or hand-authoring instead."""
    tool_names, skipped = _tool_call_names_seen(spans or [])

    assertions: List[Dict[str, Any]] = []
    for name in tool_names:
        assertions.append({"id": f"{name}-called", "kind": "tool_call", "name": name})
    if len(tool_names) >= 2:
        assertions.append({
            "id": "tool-call-order",
            "kind": "tool_call",
            "require_order": list(tool_names),
        })
    used_timing = timing is not None
    if used_timing:
        assertions.append({
            "id": "produced-a-verdict",
            "kind": "outcome",
            "all_of": [{"field_present": "verdict.did_yield"}],
        })

    if not assertions:
        raise ValueError(
            "nothing to infer a starter assertions file from: no tool_call "
            "spans with a renderable name were found in "
            f"{source_trace!r} and no timing was supplied. Pass --stereo "
            "to score the recording and seed a timing-based starter, or "
            "write assertions.yaml by hand (docs/SIMULATE.md has a worked "
            "example)."
        )

    doc = {"version": SUPPORTED_DOC_VERSION, "assertions": assertions}
    header = _init_stub_header(
        source_trace=source_trace, tool_names=tool_names, skipped=skipped,
        used_timing=used_timing,
    )
    return {
        "doc": doc,
        "yaml": header + render_assertions_yaml(doc),
        "tool_names": tool_names,
        "skipped_tool_names": skipped,
        "used_timing": used_timing,
    }


def _init_stub_header(
    *, source_trace: Optional[str], tool_names: List[str], skipped: List[str],
    used_timing: bool,
) -> str:
    lines = [
        "# assertions.yaml -- STARTER generated by `hotato assert init`",
        f"# from --from-trace {source_trace!r}." if source_trace else "#",
        "# Every check below is inferred from what was actually observed;",
        "# edit ids, add phrase/pii/policy checks, or remove what does not",
        "# apply. Run it, all on one line, e.g.:",
        "#   hotato assert run --assertions assertions.yaml --trace voice_trace.jsonl",
        "# (add --transcript FILE and/or --stereo WAV for phrase and timing checks)",
    ]
    if tool_names:
        lines.append(f"# tool_call spans seen (in order): {', '.join(tool_names)}")
    if skipped:
        lines.append(
            "# skipped (unsafe characters for this generator; add by hand "
            f"if needed): {', '.join(skipped)}"
        )
    if used_timing:
        lines.append(
            "# timing starter seeded from the --stereo recording's own "
            "scored verdict."
        )
    # Left commented (a starter, not an imposed policy): uncomment to make a
    # missing-input INCONCLUSIVE gate CI rather than silently stay green.
    lines.append(
        "# inconclusive_policy: fail  # CI/compliance suites should set fail "
        "or refuse"
    )
    lines.append("")
    return "\n".join(lines) + "\n"


# --- a small, purpose-built YAML emitter (the inverse of the subset above) --
#
# NOT a general-purpose YAML dumper: every scalar value it ever renders is
# generator-controlled (a tool name already filtered to a bare-safe token by
# _is_safe_bare_token, or one of this module's own fixed literal id/key
# strings), so no quoting/escaping corner case is reachable. This mirrors
# parse_assertions_yaml's block-sequence-of-mappings + flow-list/dict shape
# exactly (see PLAN_EXAMPLE in tests/test_assert.py), so round-tripping
# render_assertions_yaml -> parse_assertions_yaml -> validate_assertions_doc
# reproduces the exact input document.

def _yaml_flow_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    return str(value)


def _yaml_flow_value(value: Any) -> str:
    if isinstance(value, dict):
        inner = ", ".join(f"{k}: {_yaml_flow_value(v)}" for k, v in value.items())
        return "{" + inner + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_yaml_flow_value(v) for v in value) + "]"
    return _yaml_flow_scalar(value)


def render_assertions_yaml(doc: Dict[str, Any]) -> str:
    """Render an already-validated-shape assertions document (``{"version":
    int, "assertions": [{"id": ..., "kind": ..., ...}, ...]}``, e.g. from
    :func:`build_init_stub`) as YAML text in exactly the block-sequence-of-
    mappings-plus-flow-collections subset :func:`parse_assertions_yaml`
    reads back. See the module note above for why this is safe without a
    general escaping scheme."""
    lines = [f"version: {doc['version']}", "assertions:"]
    for item in doc["assertions"]:
        first = True
        for key, value in item.items():
            prefix = "  - " if first else "    "
            first = False
            lines.append(f"{prefix}{key}: {_yaml_flow_value(value)}")
    return "\n".join(lines) + "\n"
