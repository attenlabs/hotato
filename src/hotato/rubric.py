"""``hotato.rubric`` -- the REAL local-model rubric judge (schema ``rubric.v1``).

This is the model-judged lane, kept structurally SEPARATE from the deterministic
``assert.v1`` wall. Every result here carries ``deterministic: false`` with full
provenance and lives in its own schema and its own report shelf; it is never an
``assert.v1`` result, never merged into a deterministic count, and never part of
an ``overall_score``. ``assert.v1``'s five kinds keep ``deterministic:const:true``
byte-for-byte -- a rubric verdict physically cannot be one.

What is REAL here (no stub, no mock in the shipped path):

* :class:`OllamaJudge` -- the DEFAULT judge. A stdlib-only (``urllib``) HTTP
  client to a LOCAL Ollama daemon (``http://localhost:11434`` by default). It
  pins a model id, records that model's content DIGEST from ``/api/tags`` for
  provenance, calls ``/api/chat`` at ``temperature 0`` with a fixed seed and
  the strict :data:`VERDICT_JSON_SCHEMA` as ``format``, checks the reply
  against that schema, and retries ONCE with a repair prompt on a miss.
  Local => ZERO egress (invariant 4); needs no opt-in.
* :class:`OpenAICompatJudge` -- the same open judge on any OpenAI-compatible
  server (vLLM, llama.cpp server, LM Studio, Ollama's ``/v1``): temperature 0,
  seed, ``response_format`` json_schema. A loopback URL needs no opt-in.
  ``--judge`` / ``$HOTATO_JUDGE`` name either one in a single value
  (:func:`parse_judge_spec`).
* :class:`HostedJudge` -- an OPT-IN egress judge to an OpenAI/Anthropic-style
  ``/chat/completions`` endpoint, refused unless ``egress_opt_in=True`` (mirrors
  ``--diarizer pyannoteai --egress-opt-in``). Not the default; never called
  without the flag. See ``docs/EGRESS.md`` / ``docs/THREAT-MODEL.md``.

Reproducibility, stated precisely (never oversold): the model call is NOT
claimed deterministic. What IS deterministic is REPLAY. Every verdict is
content-addressed by ``sha256(provider:model + prompt_sha256 + input_sha256)``
and cached (reusing :class:`hotato.fleet.store.ArtifactStore`); a cache hit is
byte-identical forever (same ``verdict_sha256``). ``--no-cache`` re-queries and
DIFFS the fresh verdict against the cached one, SURFACING drift, never hiding
it. A cached verdict may optionally be signed with the ``sign.py`` /
``labelrecord.py`` Ed25519 (``human``) or HMAC (``human-shared``) tiers as a
"judge-record", so a stored verdict is provably unmutated.

Honesty invariants enforced here: ``deterministic:false`` + full provenance on
every result; missing/insufficient evidence -> INCONCLUSIVE (no model call);
a response that never parses into a categorical verdict (an empty or garbage
body, even after the repair retry) -> ERROR, a judge that could not run --
INCONCLUSIVE is reserved for a well-formed abstention the model returned;
a ``human_rubric`` item is NEVER scored by a model (stays
INCONCLUSIVE with ``human_required``); no ``overall_score`` anywhere; ADVISORY
by default (``exit_code`` stays 0 unless the caller opts into ``--gate``; a
gated FAIL exits 1, a gated could-not-run ERROR with no FAIL exits 2). Core
hotato stays zero-dependency: only ``urllib`` from the stdlib is touched,
lazily.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, List, Optional, Sequence

from . import errors as _errors
from .errors import (
    load_json_file as _load_json_file,
)
from .errors import (
    open_regular as _open_regular,
)
from .errors import (
    reject_overall_score as _reject_overall_score,
)

_HTTP_MODEL_RESPONSE_MAX_BYTES = 16 * 1024 * 1024
# Canonical-JSON + sha256-of-canonical are the established shared primitives in
# hotato.manifest (already reused by labelrecord/ledger/receipt); import them
# here instead of reimplementing (audit finding #2). ``_sha256_json`` stays a
# local one-line composition of the two.
from .manifest import _sha256_str as _sha256_text
from .manifest import canonical_json as _canonical

SCHEMA = "rubric.v1"
KIND = "rubric"

# The versioned judge prompt. prompt_sha256 is derived from the template TEXT
# below, so any change to the wording is a new content address (and a cache
# miss) -- provenance can never silently drift under a fixed prompt_id/version.
PROMPT_ID = "rubric/categorical-verdict"
PROMPT_VERSION = 1

CATEGORICAL_VALUES = ("pass", "fail", "inconclusive")
STATUSES = ("PASS", "FAIL", "INCONCLUSIVE", "ERROR")
EVIDENCE_KINDS = ("transcript", "tool_trace")
AGGREGATION = "unanimous_or_inconclusive"

# A rubric may also read a KNOWLEDGE SOURCE: reference text supplied with the
# run (``hotato rubric run --knowledge FILE``), for example the policy or
# product facts an agent's statements are checked against. ``knowledge:
# required`` makes a run without one INCONCLUSIVE (no model call), exactly like
# a missing transcript; ``optional`` renders it when supplied. A rubric with no
# ``knowledge`` key never sees it, so its prompt and cache key stay unchanged.
KNOWLEDGE_MODES = ("required", "optional")
KNOWLEDGE_MAX_BYTES = 1024 * 1024

# The bundled judge rubric packs: a manifest + one rubric.v1 pack file each,
# shipped in the wheel under ``hotato/data/rubrics/packs/`` (the same posture
# :mod:`hotato.assert_packs` uses for the assertion packs).
RUBRIC_PACK_SET = "hotato-rubric-packs"
RUBRIC_PACK_DIR = ("data", "rubrics", "packs")

# The recommended default open judge: Qwen3-4B-Instruct-2507 (Apache-2.0
# licence; non-thinking, so its reply is the JSON verdict and nothing else).
# About 2.5 GB at 4-bit, so it runs on one consumer GPU or a laptop. The Ollama
# tag pins the quantization; the Hugging Face id is the same weights for an
# OpenAI-compatible server (vLLM, llama.cpp server, LM Studio).
DEFAULT_JUDGE_MODEL = "qwen3:4b-instruct-2507-q4_K_M"
DEFAULT_JUDGE_HF_MODEL = "Qwen/Qwen3-4B-Instruct-2507"
DEFAULT_JUDGE_MODEL_LICENSE = "Apache-2.0"
DEFAULT_OLLAMA_ENDPOINT = "http://localhost:11434"
# The sampling seed every open judge sends (Ollama ``options.seed``, the
# OpenAI-compatible ``seed`` field). With temperature 0 a server that honours
# both returns the same text for the same request; it is recorded per verdict.
JUDGE_SEED = 42
DEFAULT_REPETITIONS = 1
DEFAULT_CONFIDENCE_REQUIRED = 0.85
DEFAULT_HUMAN_REQUIRED_ON = ("fail", "disagreement", "confidence_below_threshold")

# Env overrides so an operator (or a test) can point the default judge at a
# different endpoint/model without a code change. CLI flags win over these.
ENDPOINT_ENV = "HOTATO_JUDGE_ENDPOINT"
MODEL_ENV = "HOTATO_JUDGE_MODEL"
# The whole judge in one value (the env form of ``--judge``):
# ``ollama:<model>``, ``ollama:<base_url>#<model>`` or
# ``openai-compat:<base_url>#<model>``. See :func:`parse_judge_spec`.
JUDGE_ENV = "HOTATO_JUDGE"
JUDGE_EGRESS_ENV = "HOTATO_JUDGE_EGRESS_OPT_IN"
OPEN_JUDGE_PROVIDERS = ("ollama", "openai-compat")

# The strict output schema every open judge is asked for (Ollama ``format``,
# OpenAI-compatible ``response_format: json_schema``) and that its reply is
# checked against before it counts as a vote. A reply that does not match gets
# ONE repair retry; a second miss is a JudgeError (status ERROR).
VERDICT_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "fail", "inconclusive"]},
        "rationale": {"type": "string"},
        "citations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"turn": {"type": "integer"},
                               "quote": {"type": "string"}},
                "required": ["turn", "quote"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdict", "rationale", "citations"],
    "additionalProperties": False,
}

_SYSTEM_PROMPT = (
    "You are a strict conversation-QA rubric evaluator for a voice agent. "
    "You are given ONE rubric criterion and the EVIDENCE from a single call "
    "(a numbered transcript, and optionally tool-trace events). Decide whether "
    "the evidence shows the criterion is met.\n"
    "Rules:\n"
    "- Respond with ONLY a JSON object, no prose around it.\n"
    "- Shape: {\"verdict\": \"pass\"|\"fail\"|\"inconclusive\", "
    "\"rationale\": \"one or two sentences grounded in the evidence\", "
    "\"citations\": [{\"turn\": <int>, \"quote\": \"<short exact quote>\"}]}.\n"
    "- Use \"pass\" only if the evidence clearly satisfies the criterion, "
    "\"fail\" only if it clearly does not, and \"inconclusive\" when the "
    "evidence is insufficient to decide.\n"
    "- Never invent evidence. Cite the specific transcript turn numbers that "
    "justify your verdict.\n"
    "- Judge only the stated criterion, nothing else."
)


class JudgeError(RuntimeError):
    """A judge that could not judge: a backend transport failure (unreachable
    endpoint, timeout, HTTP error, unparseable envelope) or a response that
    never parsed into a categorical verdict even after the repair retry (an
    empty or garbage body -- a dying backend's 200). Distinct from a model
    that RESPONDED with a well-formed abstention (that is an honest
    INCONCLUSIVE, not an error): a :class:`JudgeError` becomes an ERROR
    status -- never a fake verdict, and under ``--gate`` it blocks."""


class EgressRefused(ValueError):
    """A hosted (off-box) judge was requested without ``--judge-egress-opt-in``.
    Mirrors the ``--diarizer pyannoteai`` egress refusal exactly: a usage error
    (exit 2), never a silent network call."""


# =========================================================================
# Prompt rendering + content addressing
# =========================================================================

def _sha256_json(obj: Any) -> str:
    return _sha256_text(_canonical(obj))


def prompt_sha256() -> str:
    """Content address of the versioned judge prompt template. Bound into
    every verdict's provenance so a reader can prove which prompt produced it."""
    return _sha256_text(_SYSTEM_PROMPT)


def response_schema_sha256() -> str:
    """Content address of :data:`VERDICT_JSON_SCHEMA`, recorded on every verdict
    an open judge returns so a schema change shows up on a re-score."""
    return _sha256_json(VERDICT_JSON_SCHEMA)


def _norm_turns(transcript: Optional[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for t in (transcript or []):
        if isinstance(t, dict):
            out.append({"role": t.get("role"), "text": t.get("text") or ""})
        else:  # tolerate assert_.Turn-like objects
            out.append({"role": getattr(t, "role", None),
                        "text": getattr(t, "text", "") or ""})
    return out


def _norm_spans(trace: Optional[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for i, s in enumerate(trace or []):
        if not isinstance(s, dict):
            continue
        out.append({
            "span_id": s.get("span_id") or s.get("id") or f"s_{i}",
            "type": s.get("type"),
            "name": s.get("name") or s.get("tool"),
            "text": None if s.get("text_redacted") else s.get("text"),
        })
    return out


def _render_user_prompt(rubric: Dict[str, Any], turns: List[Dict[str, Any]],
                        spans: List[Dict[str, Any]],
                        knowledge: Optional[str] = None) -> str:
    lines = [f"RUBRIC CRITERION: {rubric['criterion']}"]
    ex = rubric.get("examples") or {}
    if ex.get("pass"):
        lines.append(f"Example that should PASS: {ex['pass']}")
    if ex.get("fail"):
        lines.append(f"Example that should FAIL: {ex['fail']}")
    lines.append("")
    if rubric.get("knowledge"):
        lines.append("KNOWLEDGE SOURCE (reference text supplied with this run):")
        lines.append(knowledge if knowledge else "(no knowledge source supplied)")
        lines.append("")
    lines.append("TRANSCRIPT (numbered turns):")
    if turns:
        for i, t in enumerate(turns):
            role = t.get("role") or "?"
            lines.append(f"[{i}] {role}: {t.get('text', '')}")
    else:
        lines.append("(no transcript turns)")
    if "tool_trace" in (rubric.get("evidence") or []):
        lines.append("")
        lines.append("TOOL-TRACE EVENTS:")
        if spans:
            for s in spans:
                nm = s.get("name") or s.get("type") or "span"
                lines.append(f"({s['span_id']}) {nm}")
        else:
            lines.append("(no trace events)")
    lines.append("")
    lines.append("Return ONLY the JSON verdict object described in the system "
                 "instructions.")
    return "\n".join(lines)


# =========================================================================
# Rubric-object validation (the user-authored rubric)
# =========================================================================

def validate_rubric_object(obj: Any) -> Dict[str, Any]:
    """Validate ONE user-authored rubric object and return a NORMALIZED copy
    with defaults applied. Raises ``ValueError`` on anything malformed -- a
    verdict is invalid without a cited, well-formed rubric.

    Required: ``id`` (str), ``criterion`` (non-empty str). Optional with
    honest defaults: ``kind`` (judge_rubric), ``dimension``, ``evidence``
    (['transcript']), ``response`` ({categorical, [pass,fail,inconclusive]}),
    ``examples``, ``evaluation`` (model/repetitions/aggregation/
    confidence_required), ``review.human_required_on``. An ``overall_score``
    key is rejected structurally, matching every other schema."""
    if not isinstance(obj, dict):
        raise ValueError("a rubric must be a mapping")
    _reject_overall_score(obj, "rubric: 'overall_score' is forbidden (no blended score, ever)")
    rid = obj.get("id")
    if not rid or not isinstance(rid, str):
        raise ValueError("rubric is missing a string 'id'")
    if obj.get("kind") == CUSTOM_KIND:
        return _validate_custom_rubric(obj, rid)
    criterion = obj.get("criterion")
    if not criterion or not isinstance(criterion, str):
        raise ValueError(f"rubric {rid!r} is missing a non-empty string 'criterion'")

    kind = obj.get("kind", "judge_rubric")
    if kind not in ("judge_rubric", "human_rubric"):
        raise ValueError(
            f"rubric {rid!r}: 'kind' must be 'judge_rubric', 'human_rubric' or "
            "'custom', "
            f"got {kind!r}"
        )

    dim = obj.get("dimension")
    if dim is not None and dim not in _REPORT_DIMENSIONS:
        raise ValueError(
            f"rubric {rid!r}: 'dimension' must be one of {_REPORT_DIMENSIONS}, "
            f"got {dim!r}"
        )

    evidence = obj.get("evidence", ["transcript"])
    if not isinstance(evidence, list) or not evidence or any(
        e not in EVIDENCE_KINDS for e in evidence
    ):
        raise ValueError(
            f"rubric {rid!r}: 'evidence' must be a non-empty list drawn from "
            f"{EVIDENCE_KINDS}, got {evidence!r}"
        )

    response = obj.get("response", {"type": "categorical", "values": list(CATEGORICAL_VALUES)})
    if not isinstance(response, dict) or response.get("type") != "categorical":
        raise ValueError(f"rubric {rid!r}: 'response.type' must be 'categorical'")
    values = response.get("values") or list(CATEGORICAL_VALUES)
    if any(v not in CATEGORICAL_VALUES for v in values):
        raise ValueError(
            f"rubric {rid!r}: 'response.values' must be drawn from {CATEGORICAL_VALUES}"
        )

    evaluation = dict(obj.get("evaluation") or {})
    reps = evaluation.get("repetitions", DEFAULT_REPETITIONS)
    if isinstance(reps, bool) or not isinstance(reps, int) or reps < 1:
        raise ValueError(f"rubric {rid!r}: 'evaluation.repetitions' must be an integer >= 1")
    agg = evaluation.get("aggregation", AGGREGATION)
    if agg != AGGREGATION:
        raise ValueError(
            f"rubric {rid!r}: 'evaluation.aggregation' must be {AGGREGATION!r}"
        )
    conf_req = evaluation.get("confidence_required", DEFAULT_CONFIDENCE_REQUIRED)
    if not isinstance(conf_req, (int, float)) or isinstance(conf_req, bool) or not (0 <= conf_req <= 1):
        raise ValueError(
            f"rubric {rid!r}: 'evaluation.confidence_required' must be a number in [0, 1]"
        )

    review = dict(obj.get("review") or {})
    hro = review.get("human_required_on", list(DEFAULT_HUMAN_REQUIRED_ON))
    if not isinstance(hro, list) or any(
        h not in ("fail", "disagreement", "confidence_below_threshold") for h in hro
    ):
        raise ValueError(
            f"rubric {rid!r}: 'review.human_required_on' must be a list drawn from "
            "['fail', 'disagreement', 'confidence_below_threshold']"
        )

    norm = dict(obj)
    norm["id"] = rid
    norm["kind"] = kind
    norm["criterion"] = criterion
    norm["evidence"] = list(evidence)
    norm["response"] = {"type": "categorical", "values": list(values)}
    norm["evaluation"] = {
        "model": evaluation.get("model"),
        "repetitions": reps,
        "aggregation": AGGREGATION,
        "confidence_required": float(conf_req),
    }
    norm["review"] = {"human_required_on": list(hro)}
    if dim is not None:
        norm["dimension"] = dim
    knowledge = obj.get("knowledge")
    if knowledge is None:
        norm.pop("knowledge", None)
    elif knowledge not in KNOWLEDGE_MODES:
        raise ValueError(
            f"rubric {rid!r}: 'knowledge' (optional) must be one of "
            f"{KNOWLEDGE_MODES}, got {knowledge!r}"
        )
    return norm


# A judged custom metric (hotato.metrics plugin) in the rubric lane: the plugin
# function is the judge. ``kind: custom`` + ``metric: <name>`` (+ optional
# ``params``, ``criterion``, ``dimension``). Only metrics declared judged belong
# here; a deterministic one is refused so it is never relabelled
# deterministic:false.
CUSTOM_KIND = "custom"


def _validate_custom_rubric(obj: Dict[str, Any], rid: str) -> Dict[str, Any]:
    from . import metrics as _metrics

    name = obj.get("metric")
    if not isinstance(name, str) or not name:
        raise ValueError(
            f"rubric {rid!r} (custom): 'metric' is required and must name a "
            "registered judged custom metric"
        )
    params = obj.get("params")
    if params is not None and not isinstance(params, dict):
        raise ValueError(f"rubric {rid!r} (custom): 'params' (optional) must be a mapping")
    dim = obj.get("dimension")
    if dim is not None and dim not in _REPORT_DIMENSIONS:
        raise ValueError(
            f"rubric {rid!r}: 'dimension' must be one of {_REPORT_DIMENSIONS}, "
            f"got {dim!r}"
        )
    spec = _metrics.get_metric(name)
    if not spec.judged:
        raise ValueError(
            f"rubric {rid!r} (custom): metric {name!r} is deterministic; put it "
            "in the deterministic lane (assertions.deterministic / hotato judge "
            "assert) so it is counted with the deterministic checks"
        )
    criterion = obj.get("criterion")
    if criterion is not None and (not isinstance(criterion, str) or not criterion):
        raise ValueError(f"rubric {rid!r} (custom): 'criterion' must be a non-empty string")
    norm = dict(obj)
    norm["id"] = rid
    norm["kind"] = CUSTOM_KIND
    norm["metric"] = name
    norm["params"] = dict(params or {})
    norm["criterion"] = criterion or spec.description or f"custom metric {name}"
    review = dict(obj.get("review") or {})
    hro = review.get("human_required_on", ["fail"])
    if not isinstance(hro, list) or any(h not in ("fail",) for h in hro):
        raise ValueError(
            f"rubric {rid!r} (custom): 'review.human_required_on' may only list 'fail'"
        )
    norm["review"] = {"human_required_on": list(hro)}
    if dim is None and spec.dimension:
        norm["dimension"] = spec.dimension
    return norm


def _evaluate_custom_rubric(rubric: Dict[str, Any], *, transcript, trace,
                            timing) -> Dict[str, Any]:
    """One judged custom metric -> one ``rubric.v1`` result. The plugin is the
    judge: ``judge.provider`` is ``custom``, ``model`` and ``temperature`` are
    what the plugin declared (listed in ``judge.declared_by_plugin``; hotato
    cannot observe the plugin's own model call), ``prompt_sha256`` is the
    plugin file's sha256, and ``input_sha256`` binds the exact call data and
    params it judged. Its evidence is checked against the call like every
    custom metric's; a plugin that raises or returns something malformed is an
    ERROR (the judge could not run), never a verdict."""
    from . import metrics as _metrics

    spec = _metrics.get_metric(rubric["metric"])
    turns = _norm_turns(transcript)
    spans = _norm_spans(trace)
    transcript_sha = _sha256_json(turns) if transcript is not None else None
    trace_sha = _sha256_json(spans) if trace is not None else None
    result = _base_result(rubric)
    result["input_refs"] = {"transcript_sha256": transcript_sha, "trace_sha256": trace_sha}
    block: Dict[str, Any] = {
        "metric": spec.name, "lane": spec.lane, "version": spec.version,
        "source": spec.source, "source_sha256": spec.source_sha256,
    }
    result["custom"] = block
    input_sha = _sha256_json({
        "metric": spec.name, "params": rubric.get("params") or {},
        "transcript": transcript, "trace": trace, "timing": timing,
    })
    p_sha = spec.source_sha256 or _sha256_text(f"{spec.source}:{spec.name}")
    cache_key = _sha256_text(f"custom:{spec.model}\n{p_sha}\n{input_sha}")
    try:
        outcome = _metrics.run_metric(
            spec, transcript=transcript, spans=trace, timing=timing,
            params=rubric.get("params"),
        )
    except _metrics.MetricError as exc:
        outcome = {"status": "ERROR", "reason": f"custom metric could not run: {exc}",
                   "evidence": []}
    status = outcome["status"]
    result["status"] = status
    result["rationale"] = outcome.get("reason") or (
        f"custom metric {spec.name} returned {status.lower()}")
    block["evidence"] = outcome.get("evidence") or []
    for key in ("measured", "claimed_status", "missing"):
        if key in outcome:
            block[key] = outcome[key]
    citations = []
    for ev in block["evidence"]:
        if "turn" in ev:
            c = {"type": "transcript_span", "turn": ev["turn"]}
            if ev.get("quote") is not None:
                c["quote"] = ev["quote"]
            citations.append(c)
        elif "span_id" in ev:
            citations.append({"type": "trace_event", "span_id": ev["span_id"]})
    reasons = (["verdict is FAIL"]
               if status == "FAIL" and "fail" in rubric["review"]["human_required_on"]
               else [])
    result["review"] = {"human_required": bool(reasons), "reasons": reasons}
    result["judge"] = {
        "model": spec.model,
        "model_digest": None,
        "provider": "custom",
        "prompt_id": f"custom/{spec.name}",
        "prompt_version": spec.version,
        "prompt_sha256": p_sha,
        "temperature": 0,
        "input_sha256": input_sha,
        "cache_key": cache_key,
        "cached": False,
        "votes": [],
        "repetitions": 1,
        "aggregation": AGGREGATION,
        "disagreement": False,
        "confidence": 0.0,
        "confidence_required": 0.0,
        "citations": citations,
        "declared_by_plugin": ["model", "temperature"],
    }
    return result


# report dimensions -- a bare tuple (mirrors conversation_test.REPORT_DIMENSIONS;
# kept local so importing rubric.py never pulls the heavier modules).
_REPORT_DIMENSIONS = ("outcome", "policy", "conversation", "speech", "reliability")


def load_rubrics_file(path: str) -> List[Dict[str, Any]]:
    """Load + validate a rubrics file: a JSON/YAML-subset doc shaped as either
    ``{"version": 1, "rubrics": [ <rubric object> ]}`` or a bare list of rubric
    objects. Returns the normalized list. Raises ``ValueError`` on a malformed
    file or any malformed rubric (the caller's exit-2 path)."""
    from .assert_ import parse_assertions_yaml  # zero-dep YAML-subset/JSON parser
    with _open_regular(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    doc = parse_assertions_yaml(text)
    if isinstance(doc, dict):
        rubrics = doc.get("rubrics")
        if rubrics is None:
            raise ValueError(
                f"{path!r}: a rubrics file needs a 'rubrics' list (or be a bare "
                "list of rubric objects)"
            )
    elif isinstance(doc, list):
        rubrics = doc
    else:
        raise ValueError(f"{path!r}: a rubrics file must be a mapping or a list")
    if not isinstance(rubrics, list) or not rubrics:
        raise ValueError(f"{path!r}: 'rubrics' must be a non-empty list")
    out = [validate_rubric_object(r) for r in rubrics]
    ids = [r["id"] for r in out]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path!r}: duplicate rubric id(s) in {ids}")
    return out


def load_knowledge_file(path: str) -> str:
    """Read a knowledge source (UTF-8 text: a policy, an FAQ, product facts)
    for rubrics that declare ``knowledge``. FIFO-safe; an empty file or one
    over :data:`KNOWLEDGE_MAX_BYTES` is a ``ValueError`` (exit 2), never a
    silently truncated source."""
    with _open_regular(path, "rb") as fh:
        raw = fh.read(KNOWLEDGE_MAX_BYTES + 1)
    if len(raw) > KNOWLEDGE_MAX_BYTES:
        raise ValueError(
            f"--knowledge {path!r}: larger than {KNOWLEDGE_MAX_BYTES} bytes; pass "
            "the part of the source the call is about"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"--knowledge {path!r}: not UTF-8 text ({exc})") from exc
    if not text.strip():
        raise ValueError(f"--knowledge {path!r}: the file is empty")
    return text


# =========================================================================
# Bundled judge rubric packs
# =========================================================================

def _rubric_pack_resource(filename: str):
    from importlib import resources  # deferred: import cost at interpreter start

    return resources.files("hotato").joinpath(*RUBRIC_PACK_DIR, filename)


def load_rubric_pack_manifest() -> Dict[str, Any]:
    """The rubric packs manifest ``{pack_set, version, description, packs}``;
    each entry carries ``name``, ``file``, ``title``, ``description`` and
    ``family``. A malformed bundled index is a ``ValueError``."""
    # open-ok: bundled importlib resource (installed package data, not a user path)
    text = _rubric_pack_resource("manifest.json").read_text(encoding="utf-8")
    manifest = json.loads(text)
    entries = manifest.get("packs") if isinstance(manifest, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ValueError("rubric packs manifest must carry a non-empty 'packs' list")
    seen: set = set()
    for i, entry in enumerate(entries):
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name or name in seen:
            raise ValueError(f"rubric packs manifest packs[{i}]: missing or duplicate 'name'")
        seen.add(name)
        if not isinstance(entry.get("file"), str) or not entry["file"]:
            raise ValueError(f"rubric pack {name!r} is missing a string 'file'")
    return manifest


def rubric_pack_names() -> List[str]:
    """The bundled rubric pack names, sorted."""
    return sorted(e["name"] for e in load_rubric_pack_manifest()["packs"])


def load_rubric_pack(name: str) -> List[Dict[str, Any]]:
    """The NORMALIZED rubrics of one bundled pack (validated exactly like a
    hand-authored rubrics file). An unknown name is a ``ValueError`` naming
    the available packs."""
    entry = next((e for e in load_rubric_pack_manifest()["packs"]
                  if e["name"] == name), None)
    if entry is None:
        raise ValueError(
            f"unknown rubric pack {name!r}; available: "
            f"{', '.join(rubric_pack_names())}. List them with `hotato judge packs`."
        )
    # open-ok: bundled importlib resource (installed package data, not a user path)
    doc = json.loads(_rubric_pack_resource(entry["file"]).read_text(encoding="utf-8"))
    rubrics = doc.get("rubrics") if isinstance(doc, dict) else None
    if not isinstance(rubrics, list) or not rubrics:
        raise ValueError(f"rubric pack {name!r} must carry a non-empty 'rubrics' list")
    return [validate_rubric_object(r) for r in rubrics]


def rubric_pack_entries() -> List[Dict[str, Any]]:
    """Every bundled pack as ``{name, title, description, family, file,
    rubric_ids, dimensions, knowledge}``, sorted by name, read from the pack
    files so a listing shows what each pack judges."""
    out = []
    for entry in load_rubric_pack_manifest()["packs"]:
        rubrics = load_rubric_pack(entry["name"])
        out.append({
            "name": entry["name"],
            "title": entry.get("title"),
            "description": entry.get("description"),
            "family": entry.get("family"),
            "file": entry["file"],
            "rubric_ids": [r["id"] for r in rubrics],
            "dimensions": sorted({r["dimension"] for r in rubrics if r.get("dimension")}),
            "knowledge": sorted({r["knowledge"] for r in rubrics if r.get("knowledge")}),
        })
    return sorted(out, key=lambda e: e["name"])


def rubrics_for_run(rubrics_path: Optional[str],
                    pack_names: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """The rubrics one run scores: an optional rubrics file's rubrics, then
    each named pack's, in order. A duplicate rubric id (between packs, or a
    pack and the file) or a run with neither is a ``ValueError`` (exit 2),
    refused before any judge call."""
    if not rubrics_path and not pack_names:
        raise ValueError("give --rubrics FILE, --pack NAME, or both")
    out: List[Dict[str, Any]] = []
    source: Dict[str, str] = {}
    if rubrics_path:
        for r in load_rubrics_file(rubrics_path):
            source[r["id"]] = "the --rubrics file"
            out.append(r)
    for name in pack_names:
        for r in load_rubric_pack(name):
            if r["id"] in source:
                raise ValueError(
                    f"duplicate rubric id {r['id']!r}: pack {name!r} collides with "
                    f"{source[r['id']]}"
                )
            source[r["id"]] = f"pack {name!r}"
            out.append(r)
    return out


# =========================================================================
# Judge backends (REAL)
# =========================================================================

def _urllib_json_call(url: str, *, data: Optional[bytes], headers: Dict[str, str],
                      method: str, timeout: float,
                      unreachable_subject: str, failed_subject: str,
                      redirect_egress_opt_in: Optional[bool] = None) -> str:
    """Shared stdlib-urllib transport for the judge HTTP clients (audit finding
    #8): install the hardened process-wide opener FIRST, fire the request, and
    return the decoded body TEXT. Both :class:`OllamaJudge` and
    :class:`HostedJudge` route through here; each keeps its OWN vendor
    response-envelope parser (the JSON shapes differ), which is intentionally not
    merged.

    The ``_ensure_safe_opener`` install (finding #1, added in d054676) lives here
    so it can never be forgotten on a judge path: the opener strips
    ``Authorization``/``Cookie`` on cross-host redirects and re-runs the SSRF
    guard on every redirect target, so a redirecting judge endpoint can never
    exfiltrate the judge API key. A judge command may be the first
    network-touching command in a process, so this must run before ANY request."""
    _errors.check_key_request(url, headers)
    import urllib.error
    import urllib.request

    from . import capture as _capture
    _capture._ensure_safe_opener()
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    safe_url = _errors.sanitize_url(url)
    if redirect_egress_opt_in is not None:
        # A judge request may be redirected only on the configured host; any
        # other host needs the egress opt-in (the transcript would go there).
        req.hotato_redirect_guard = _judge_redirect_guard(  # type: ignore[attr-defined]
            url, allow_other_host=redirect_egress_opt_in)
    # A judge on this machine is reached directly. An ambient HTTP_PROXY that
    # does not exempt localhost would otherwise carry the transcript to the
    # proxy host, so a loopback judge skips the proxy whenever one would apply.
    opener_open = (_direct_opener().open if _proxy_would_carry(url)
                   else urllib.request.urlopen)
    try:
        with opener_open(req, timeout=timeout) as resp:  # nosec - opener hardened above
            return _errors.read_bounded_http_body(
                resp,
                max_bytes=_HTTP_MODEL_RESPONSE_MAX_BYTES,
                subject=f"judge response from {safe_url}",
            ).decode("utf-8")
    except _errors.HttpResponseTooLarge as exc:
        raise JudgeError(
            f"{failed_subject} response from {safe_url!r} refused: {exc}"
        ) from exc
    except urllib.error.HTTPError as exc:
        err = JudgeError(
            f"{failed_subject} at {safe_url!r} answered HTTP {exc.code}: "
            f"{_errors.sanitize_urls_in_text(exc.reason)}"
        )
        err.http_status = exc.code  # type: ignore[attr-defined]
        raise err from exc
    except urllib.error.URLError as exc:
        raise JudgeError(
            f"{unreachable_subject} {safe_url!r} unreachable: "
            f"{_errors.sanitize_urls_in_text(exc)}"
        ) from exc
    except (TimeoutError, OSError) as exc:
        raise JudgeError(
            f"{failed_subject} request to {safe_url!r} failed: "
            f"{_errors.sanitize_urls_in_text(exc)}"
        ) from exc


def _judge_redirect_guard(url: str, *, allow_other_host: bool):
    """A redirect check for one judge request: a redirect to the configured
    host is followed; one to any other host raises :class:`JudgeError` naming
    it, unless ``allow_other_host`` (the egress opt-in)."""
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").lower()

    def guard(newurl: str) -> None:
        target = (urlparse(newurl).hostname or "").lower()
        if target == host or allow_other_host:
            return
        raise JudgeError(
            f"the judge server at {_errors.sanitize_url(url)!r} redirected to "
            f"{_errors.sanitize_url(newurl)!r}, a different host; refused so the "
            "transcript stays on the configured judge host. Pass "
            "--judge-egress-opt-in to follow it."
        )
    return guard


def _proxy_would_carry(url: str) -> bool:
    """True when ``url`` is a loopback judge endpoint AND the environment names a
    proxy for its scheme that does not exempt the host (``NO_PROXY``)."""
    import urllib.request
    from urllib.parse import urlparse

    parsed = urlparse(url)
    host = parsed.hostname or ""
    if not _is_local_endpoint(url):
        return False
    proxies = urllib.request.getproxies()
    if not proxies.get(parsed.scheme):
        return False
    return not urllib.request.proxy_bypass(host)


def _direct_opener():
    """An opener with no proxy for loopback judge requests. It keeps the
    credential-safe redirect handler of the process-wide opener."""
    import urllib.request

    from . import capture as _capture
    return urllib.request.build_opener(
        _capture._CredentialSafeRedirectHandler(), urllib.request.ProxyHandler({}))


class Judge:
    """Judge interface. ``complete(system, user)`` returns the model's RAW text
    for one call (temperature 0). ``model_digest()`` returns the backend's
    content digest for the pinned model (provenance), or None if the backend
    cannot report one. Subclasses implement a real backend; tests inject a
    deterministic double."""

    provider = "base"
    model = ""
    # True for a judge that asks the server for VERDICT_JSON_SCHEMA: its reply
    # must match that schema exactly (one repair retry, then ERROR).
    strict_schema = False

    def complete(self, system: str, user: str) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def model_digest(self) -> Optional[str]:  # pragma: no cover - interface
        return None

    def provenance(self) -> Dict[str, Any]:
        """Extra judge-identity fields recorded on each fresh verdict (seed,
        response schema hash, server fingerprint). Empty for a judge that adds
        none, so its records keep their existing shape."""
        return {}


class OllamaJudge(Judge):
    """The DEFAULT judge: a real, stdlib-only client to a local Ollama daemon.

    Zero egress -- talks only to ``endpoint`` (``localhost`` by default). Pins
    ``model`` and records its digest from ``/api/tags``. Calls ``/api/chat`` at
    temperature 0 with a fixed seed and ``format`` set to the strict
    :data:`VERDICT_JSON_SCHEMA` (Ollama structured outputs)."""

    provider = "ollama"
    strict_schema = True

    def __init__(self, model: Optional[str] = None, endpoint: Optional[str] = None,
                 *, timeout: float = 120.0, egress_opt_in: bool = False,
                 seed: int = JUDGE_SEED):
        self.model = model or os.environ.get(MODEL_ENV) or DEFAULT_JUDGE_MODEL
        self.endpoint = (endpoint or os.environ.get(ENDPOINT_ENV)
                         or DEFAULT_OLLAMA_ENDPOINT).rstrip("/")
        self.timeout = timeout
        self.seed = seed
        self.egress_opt_in = egress_opt_in
        self._digest: Optional[str] = None
        self._digest_fetched = False
        # A non-local endpoint is off-box egress and must be opted into,
        # exactly like a hosted judge. localhost/127.0.0.1/[::1] stay ungated.
        if not egress_opt_in and not _is_local_endpoint(self.endpoint):
            raise EgressRefused(
                f"the Ollama endpoint {self.endpoint!r} is not local; reaching a "
                "remote model host is off-box egress. Pass --judge-egress-opt-in "
                "(or use a localhost endpoint) -- the default judge never leaves "
                "the box."
            )

    def _http_json(self, path: str, payload: Optional[dict], method: str = "POST") -> dict:
        url = f"{self.endpoint}{path}"
        data = _canonical(payload).encode("utf-8") if payload is not None else None
        # Shared transport installs the hardened opener before the request
        # (finding #1) and normalizes transport errors to JudgeError (finding #8).
        body = _urllib_json_call(
            url, data=data, headers={"Content-Type": "application/json"},
            method=method, timeout=self.timeout,
            unreachable_subject="ollama endpoint", failed_subject="ollama",
            redirect_egress_opt_in=self.egress_opt_in,
        )
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise JudgeError(f"ollama returned non-JSON from {url!r}: {exc}") from exc

    def model_digest(self) -> Optional[str]:
        if self._digest_fetched:
            return self._digest
        self._digest_fetched = True
        try:
            tags = self._http_json("/api/tags", None, method="GET")
        except JudgeError:
            self._digest = None
            return None
        for m in tags.get("models") or []:
            if m.get("name") == self.model or m.get("model") == self.model:
                self._digest = m.get("digest")
                return self._digest
        self._digest = None
        return None

    def complete(self, system: str, user: str) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "format": VERDICT_JSON_SCHEMA,
            "options": {"temperature": 0, "seed": self.seed},
        }
        try:
            resp = self._http_json("/api/chat", payload)
        except JudgeError as exc:
            if getattr(exc, "http_status", None) == 404:
                raise JudgeError(self._missing_model_message()) from exc
            raise
        content = (resp.get("message") or {}).get("content")
        if not isinstance(content, str):
            raise JudgeError("ollama /api/chat response missing message.content")
        return content

    def provenance(self) -> Dict[str, Any]:
        return {"seed": self.seed, "response_schema_sha256": response_schema_sha256()}

    def _missing_model_message(self) -> str:
        msg = (f"the judge model {self.model!r} is not in Ollama at "
               f"{_errors.sanitize_url(self.endpoint)!r}; pull it once: "
               f"ollama pull {self.model}")
        if self.model == DEFAULT_JUDGE_MODEL:
            msg += (f" (the default judge model is {DEFAULT_JUDGE_MODEL}, "
                    f"{DEFAULT_JUDGE_MODEL_LICENSE}; it replaced qwen2.5vl:3b, "
                    "whose Qwen Research License does not allow commercial use)")
        return msg


def _is_local_endpoint(endpoint: str) -> bool:
    from urllib.parse import urlparse
    host = (urlparse(endpoint).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0")


class OpenAICompatJudge(Judge):
    """An open judge on any OpenAI-compatible ``/chat/completions`` server: vLLM,
    llama.cpp server, LM Studio, Ollama's ``/v1``. Stdlib HTTP only.

    A loopback ``base_url`` needs no opt-in and never leaves the machine; any
    other host is egress and is refused without ``egress_opt_in``. Each call
    sends temperature 0, a fixed ``seed`` and ``response_format`` set to the
    strict :data:`VERDICT_JSON_SCHEMA`; the reply must match it. The server's
    ``system_fingerprint`` and the model id it reports serving are recorded
    when it sends them. An API key, if the server wants one, is read from
    ``$HOTATO_JUDGE_API_KEY``."""

    provider = "openai-compat"
    strict_schema = True

    def __init__(self, model: str, base_url: str, *, timeout: float = 120.0,
                 egress_opt_in: bool = False,
                 api_key_env: str = "HOTATO_JUDGE_API_KEY",
                 seed: int = JUDGE_SEED):
        if not model:
            raise ValueError("an openai-compat judge needs a model id "
                             "(openai-compat:<base_url>#<model>)")
        if not base_url or not base_url.startswith(("http://", "https://")):
            raise ValueError(f"an openai-compat judge needs an http(s) base URL, "
                             f"got {base_url!r}")
        self.model = model
        self.endpoint = base_url.rstrip("/")
        self.timeout = timeout
        self.api_key_env = api_key_env
        self.seed = seed
        self.egress_opt_in = egress_opt_in
        self._fingerprint: Optional[str] = None
        self._served_model: Optional[str] = None
        if not egress_opt_in and not _is_local_endpoint(self.endpoint):
            raise EgressRefused(
                f"the judge endpoint {_errors.sanitize_url(self.endpoint)!r} is "
                "not on this machine; the transcript would leave it. Pass "
                "--judge-egress-opt-in, or run the judge on localhost."
            )

    def model_digest(self) -> Optional[str]:
        # The OpenAI-compatible API has no weights digest; the model id, the
        # server fingerprint and the served model id are recorded instead.
        return None

    def complete(self, system: str, user: str) -> str:
        headers = {"Content-Type": "application/json"}
        key = os.environ.get(self.api_key_env)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "seed": self.seed,
            "stream": False,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "hotato_verdict", "strict": True,
                                "schema": VERDICT_JSON_SCHEMA},
            },
        }
        body = _urllib_json_call(
            f"{self.endpoint}/chat/completions",
            data=_canonical(payload).encode("utf-8"), headers=headers,
            method="POST", timeout=self.timeout,
            unreachable_subject="openai-compat judge endpoint",
            failed_subject="openai-compat judge",
            redirect_egress_opt_in=self.egress_opt_in,
        )
        try:
            data = json.loads(body)
            content = data["choices"][0]["message"]["content"]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise JudgeError(
                f"openai-compat judge returned an unexpected envelope: {exc}") from exc
        if not isinstance(content, str):
            raise JudgeError("openai-compat judge response has no message content")
        if self._fingerprint is None and isinstance(data.get("system_fingerprint"), str):
            self._fingerprint = data["system_fingerprint"]
        if self._served_model is None and isinstance(data.get("model"), str):
            self._served_model = data["model"]
        return content

    def provenance(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"seed": self.seed,
                               "response_schema_sha256": response_schema_sha256()}
        if self._fingerprint:
            out["system_fingerprint"] = self._fingerprint
        if self._served_model:
            out["served_model"] = self._served_model
        return out


def parse_judge_spec(spec: str) -> Dict[str, Optional[str]]:
    """Parse the one-value judge form used by ``--judge`` and ``$HOTATO_JUDGE``.

    * ``ollama`` or ``ollama:<model>`` -- native Ollama at the default (or
      ``--judge-endpoint`` / ``$HOTATO_JUDGE_ENDPOINT``) endpoint;
    * ``ollama:<base_url>#<model>`` -- native Ollama at ``base_url``;
    * ``openai-compat:<base_url>#<model>`` -- any OpenAI-compatible server,
      ``base_url`` up to and including ``/v1``.

    Returns ``{"provider", "model", "endpoint"}`` (model/endpoint may be None for
    ``ollama``). Raises ``ValueError`` on anything else (a usage error, exit 2).
    """
    text = (spec or "").strip()
    kind, _, rest = text.partition(":")
    kind = kind.strip().lower()
    rest = rest.strip()
    usage = ("expected ollama:<model>, ollama:<base_url>#<model> or "
             "openai-compat:<base_url>#<model> (for example "
             f"openai-compat:http://localhost:8000/v1#{DEFAULT_JUDGE_HF_MODEL})")
    if kind == "ollama":
        if rest.startswith(("http://", "https://")):
            url, _, model = rest.partition("#")
            if not model.strip():
                raise ValueError(f"--judge {spec!r}: no model after '#'; {usage}")
            return {"provider": "ollama", "model": model.strip(),
                    "endpoint": url.strip()}
        return {"provider": "ollama", "model": rest or None, "endpoint": None}
    if kind == "openai-compat":
        url, _, model = rest.partition("#")
        if not url.strip().startswith(("http://", "https://")):
            raise ValueError(f"--judge {spec!r}: no http(s) base URL; {usage}")
        if not model.strip():
            raise ValueError(f"--judge {spec!r}: no model after '#'; {usage}")
        return {"provider": "openai-compat", "model": model.strip(),
                "endpoint": url.strip()}
    raise ValueError(f"--judge {spec!r}: unknown judge; {usage}")


def make_judge(spec: str, *, egress_opt_in: bool = False,
               timeout: float = 120.0) -> Judge:
    """Build an open judge from a :func:`parse_judge_spec` value."""
    parts = parse_judge_spec(spec)
    if parts["provider"] == "openai-compat":
        return OpenAICompatJudge(parts["model"] or "", parts["endpoint"] or "",
                                 timeout=timeout, egress_opt_in=egress_opt_in)
    return OllamaJudge(model=parts["model"], endpoint=parts["endpoint"],
                       timeout=timeout, egress_opt_in=egress_opt_in)


def judge_from_env(env: Optional[Dict[str, str]] = None) -> Optional[Judge]:
    """The judge ``$HOTATO_JUDGE`` names, or None when it is unset. Off-machine
    endpoints need ``$HOTATO_JUDGE_EGRESS_OPT_IN=1``."""
    env = os.environ if env is None else env
    spec = (env.get(JUDGE_ENV) or "").strip()
    if not spec:
        return None
    judge = make_judge(spec, egress_opt_in=env.get(JUDGE_EGRESS_ENV) == "1")
    judge.source = JUDGE_ENV  # type: ignore[attr-defined]
    return judge


class HostedJudge(Judge):
    """An OPT-IN egress judge to an OpenAI/Anthropic-compatible
    ``/chat/completions`` endpoint. REFUSED unless ``egress_opt_in=True`` -- it
    sends the transcript off-box, so it is gated exactly like
    ``--diarizer pyannoteai --egress-opt-in`` and documented in
    ``docs/EGRESS.md`` / ``docs/THREAT-MODEL.md``. Never the default; never
    called without the flag."""

    provider = "hosted"

    def __init__(self, model: str, endpoint: str, *, egress_opt_in: bool = False,
                 api_key_env: str = "HOTATO_JUDGE_API_KEY", timeout: float = 120.0):
        if not egress_opt_in:
            raise EgressRefused(
                "a hosted judge sends the transcript off-box (egress). Refused "
                "unless you pass --judge-egress-opt-in. The default judge is a "
                "LOCAL Ollama model and never leaves the box."
            )
        self.model = model
        self.endpoint = endpoint.rstrip("/")
        self.api_key_env = api_key_env
        self.timeout = timeout

    def model_digest(self) -> Optional[str]:
        # A hosted endpoint rarely exposes a weights digest; provenance still
        # pins the model id + provider + endpoint. None is honest here.
        return None

    def complete(self, system: str, user: str) -> str:
        # This request carries the judge API key. The shared transport installs
        # the hardened opener before the request (finding #1) so a redirecting
        # hosted endpoint can never exfiltrate the key to another host, and
        # normalizes transport errors to JudgeError (finding #8).
        key = os.environ.get(self.api_key_env)
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
        }
        url = f"{self.endpoint}/chat/completions"
        body = _urllib_json_call(
            url, data=_canonical(payload).encode("utf-8"), headers=headers,
            method="POST", timeout=self.timeout,
            unreachable_subject="hosted judge", failed_subject="hosted judge",
            redirect_egress_opt_in=True,
        )
        try:
            data = json.loads(body)
            return data["choices"][0]["message"]["content"]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise JudgeError(f"hosted judge returned an unexpected envelope: {exc}") from exc


# =========================================================================
# Verdict parsing (+ one repair retry)
# =========================================================================

class ParseMiss(Exception):
    """The model output was not a usable categorical verdict object."""


def schema_violation(obj: Any) -> Optional[str]:
    """Why ``obj`` does not match :data:`VERDICT_JSON_SCHEMA`, or None when it
    does. A small exact check of that one schema (stdlib only)."""
    if not isinstance(obj, dict):
        return "the reply is not a JSON object"
    extra = sorted(set(obj) - {"verdict", "rationale", "citations"})
    if extra:
        return f"unexpected key(s) {extra}"
    for key in ("verdict", "rationale", "citations"):
        if key not in obj:
            return f"missing key {key!r}"
    if obj["verdict"] not in CATEGORICAL_VALUES:
        return f"verdict {obj['verdict']!r} is not one of {list(CATEGORICAL_VALUES)}"
    if not isinstance(obj["rationale"], str):
        return "rationale is not a string"
    if not isinstance(obj["citations"], list):
        return "citations is not a list"
    for i, c in enumerate(obj["citations"]):
        if not isinstance(c, dict) or set(c) != {"turn", "quote"}:
            return f"citation {i} is not exactly {{turn, quote}}"
        if not isinstance(c["turn"], int) or isinstance(c["turn"], bool):
            return f"citation {i} turn is not an integer"
        if not isinstance(c["quote"], str):
            return f"citation {i} quote is not a string"
    return None


def parse_verdict(text: str, *, strict: bool = False) -> Dict[str, Any]:
    """Parse one model response into ``{"verdict", "rationale", "citations"}``.
    Raises :class:`ParseMiss` if it is not JSON with a recognizable categorical
    verdict -- the caller retries once with a repair prompt, then treats a
    second miss as a :class:`JudgeError` (a judge that could not judge; never
    a coin-flip and never a quiet abstention).

    ``strict`` (the open judges, which ask the server for the schema): the
    whole reply must be one JSON object matching :data:`VERDICT_JSON_SCHEMA`;
    no prose around it, no synonyms, no extra keys."""
    if not isinstance(text, str):
        raise ParseMiss("response is not text")
    if strict:
        try:
            obj = json.loads(text.strip())
        except json.JSONDecodeError as exc:
            raise ParseMiss(f"the reply is not valid JSON ({exc.msg})") from exc
        reason = schema_violation(obj)
        if reason is not None:
            raise ParseMiss(f"the reply does not match the verdict schema: {reason}")
    else:
        obj = _extract_json(text)
    if not isinstance(obj, dict):
        raise ParseMiss("response is not a JSON object")
    raw = obj.get("verdict")
    if raw is None:
        for alt in ("result", "label", "decision", "answer"):
            if obj.get(alt) is not None:
                raw = obj[alt]
                break
    verdict = _normalize_verdict(raw)
    if verdict is None:
        raise ParseMiss(f"no recognizable categorical verdict in {obj!r}")
    citations = obj.get("citations")
    norm_cites: List[Dict[str, Any]] = []
    if isinstance(citations, list):
        for c in citations:
            if not isinstance(c, dict):
                continue
            cite: Dict[str, Any] = {"type": "transcript_span"}
            if isinstance(c.get("turn"), int):
                cite["turn"] = c["turn"]
            if isinstance(c.get("quote"), str) and c["quote"]:
                cite["quote"] = c["quote"][:280]
            if "turn" in cite or "quote" in cite:
                norm_cites.append(cite)
    rationale = obj.get("rationale")
    if not isinstance(rationale, str):
        rationale = ""
    return {"verdict": verdict, "rationale": rationale[:1000], "citations": norm_cites}


def _extract_json(text: str) -> Any:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # tolerate a JSON object embedded in surrounding prose / code fences
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return None


def _normalize_verdict(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        if isinstance(raw, bool):
            return "pass" if raw else "fail"
        return None
    v = raw.strip().lower()
    if v in CATEGORICAL_VALUES:
        return v
    mapping = {
        "true": "pass", "yes": "pass", "passed": "pass", "met": "pass",
        "false": "fail", "no": "fail", "failed": "fail", "not met": "fail",
        "unknown": "inconclusive", "unsure": "inconclusive", "n/a": "inconclusive",
        "insufficient": "inconclusive",
    }
    return mapping.get(v)


_REPAIR_SUFFIX = (
    "\n\nYour previous response was NOT a valid JSON verdict object. Respond "
    "again with ONLY this JSON, nothing else: {\"verdict\": "
    "\"pass\"|\"fail\"|\"inconclusive\", \"rationale\": \"...\", "
    "\"citations\": [{\"turn\": <int>, \"quote\": \"...\"}]}."
)


def _one_vote(judge: Judge, system: str, user: str) -> Dict[str, Any]:
    """One repetition: call the model, parse; on a parse miss retry ONCE with a
    repair prompt; a second miss is a :class:`JudgeError` (-> status ERROR).

    An empty or garbage body twice in a row -- one of the classic dying-backend
    shapes, a 200 with nothing in it -- is a judge that could not judge, not a
    model that abstained. Routing it to ERROR keeps the abstention channel
    honest (INCONCLUSIVE is reserved for a well-formed ``inconclusive``
    verdict) and lets ``--gate`` block on it like every other could-not-run."""
    strict = bool(getattr(judge, "strict_schema", False))
    raw = judge.complete(system, user)
    try:
        return parse_verdict(raw, strict=strict)
    except ParseMiss:
        repaired = judge.complete(system, user + _REPAIR_SUFFIX)
        try:
            return parse_verdict(repaired, strict=strict)
        except ParseMiss as exc:
            raise JudgeError(
                "the model did not return a parseable categorical verdict "
                f"after a repair retry ({exc})"
            ) from exc


# =========================================================================
# Aggregation
# =========================================================================

def _aggregate(votes: List[str]) -> Dict[str, Any]:
    """Aggregate categorical votes under ``unanimous_or_inconclusive``: a
    decisive PASS/FAIL only if every vote agrees on it; any disagreement or any
    inconclusive vote -> INCONCLUSIVE. ``confidence`` is the majority fraction,
    ``disagreement`` true when the votes are not unanimous."""
    n = len(votes) or 1
    counts = {v: votes.count(v) for v in set(votes)}
    top = max(counts.values()) if counts else 0
    confidence = top / n
    disagreement = len(set(votes)) > 1
    unanimous = not disagreement and votes and votes[0] in ("pass", "fail")
    if unanimous:
        status = "PASS" if votes[0] == "pass" else "FAIL"
    else:
        status = "INCONCLUSIVE"
    return {"status": status, "confidence": confidence, "disagreement": disagreement}


# =========================================================================
# Core evaluation
# =========================================================================

def _evidence_present(rubric: Dict[str, Any], turns: List[Dict[str, Any]],
                      spans: List[Dict[str, Any]],
                      knowledge: Optional[str] = None) -> Optional[str]:
    """Return a reason string if required evidence is absent, else None. This is
    the missing-evidence -> INCONCLUSIVE invariant, checked BEFORE any model
    call (a rubric that needs a transcript but has none is never guessed)."""
    ev = rubric.get("evidence") or ["transcript"]
    if "transcript" in ev and not turns:
        return "required evidence absent: transcript (no turns supplied)"
    if "tool_trace" in ev and not spans:
        return "required evidence absent: tool_trace (no trace events supplied)"
    if rubric.get("knowledge") == "required" and not (knowledge or "").strip():
        return ("required evidence absent: knowledge source (none supplied; "
                "pass --knowledge FILE)")
    return None


def _base_result(rubric: Dict[str, Any]) -> Dict[str, Any]:
    r: Dict[str, Any] = {"id": rubric["id"], "kind": KIND, "deterministic": False}
    if rubric.get("dimension"):
        r["dimension"] = rubric["dimension"]
    return r


def _review_block(rubric: Dict[str, Any], status: str, disagreement: bool,
                  confidence: float, conf_required: float) -> Dict[str, Any]:
    triggers = rubric.get("review", {}).get("human_required_on", list(DEFAULT_HUMAN_REQUIRED_ON))
    reasons: List[str] = []
    if "fail" in triggers and status == "FAIL":
        reasons.append("verdict is FAIL")
    if "disagreement" in triggers and disagreement:
        reasons.append("the votes disagreed")
    if "confidence_below_threshold" in triggers and confidence < conf_required:
        reasons.append(f"confidence {confidence:.2f} < required {conf_required:.2f}")
    return {"human_required": bool(reasons), "reasons": reasons}


def evaluate_rubric(
    rubric: Dict[str, Any],
    *,
    transcript: Optional[Sequence[Dict[str, Any]]] = None,
    trace: Optional[Sequence[Dict[str, Any]]] = None,
    judge: Optional[Judge] = None,
    cache: Optional["VerdictCache"] = None,
    no_cache: bool = False,
    sign: bool = False,
    timing: Any = None,
    knowledge: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate ONE (already-normalized) rubric against the supplied evidence and
    return a ``rubric.v1`` result dict (``deterministic: false`` + full
    provenance). REAL model call via ``judge`` (default caller supplies an
    :class:`OllamaJudge`).

    Honest branches, none of them a stub:
    * ``human_rubric`` -> INCONCLUSIVE, ``human_required`` (a model never scores
      a human_rubric item).
    * required evidence absent -> INCONCLUSIVE (no model call).
    * judge backend failure -> ERROR (honest, advisory) -- never a fake verdict.
    * a cache hit -> the byte-identical stored verdict, ``cached: true``.
    * ``no_cache`` -> a fresh query that DIFFS against any cached verdict
      (``judge.drift``), surfacing drift.

    ``knowledge`` is the knowledge-source text, read only by a rubric that
    declares ``knowledge`` (rendered into its prompt, bound into its cache key
    and recorded as ``input_refs.knowledge_sha256``).
    """
    rubric = validate_rubric_object(rubric)
    if rubric["kind"] == CUSTOM_KIND:
        return _evaluate_custom_rubric(rubric, transcript=transcript, trace=trace,
                                       timing=timing)
    turns = _norm_turns(transcript)
    spans = _norm_spans(trace)
    transcript_sha = _sha256_json(turns) if transcript is not None else None
    trace_sha = _sha256_json(spans) if trace is not None else None
    result = _base_result(rubric)
    input_refs: Dict[str, Any] = {"transcript_sha256": transcript_sha,
                                  "trace_sha256": trace_sha}
    if rubric.get("knowledge"):
        input_refs["knowledge_sha256"] = (_sha256_text(knowledge)
                                          if knowledge else None)
    result["input_refs"] = dict(input_refs)

    # 1. A human_rubric is never scored by a model.
    if rubric["kind"] == "human_rubric":
        result["status"] = "INCONCLUSIVE"
        result["rationale"] = ("human_rubric: a person must decide this; a model "
                               "never scores a human_rubric item.")
        result["review"] = {"human_required": True,
                            "reasons": ["human_rubric requires a human reviewer"]}
        result["judge"] = _no_model_judge(rubric, transcript_sha, trace_sha,
                                          reason="human_rubric (no model call)")
        return result

    # 2. Missing required evidence -> INCONCLUSIVE (no model call).
    missing = _evidence_present(rubric, turns, spans, knowledge)
    if missing is not None:
        result["status"] = "INCONCLUSIVE"
        result["rationale"] = missing
        result["review"] = {"human_required": False, "reasons": []}
        result["judge"] = _no_model_judge(rubric, transcript_sha, trace_sha, reason=missing)
        return result

    if judge is None:
        judge = judge_from_env() or OllamaJudge(model=rubric["evaluation"].get("model"))
    pinned = rubric["evaluation"].get("model")
    if (pinned and getattr(judge, "source", None) == JUDGE_ENV
            and judge.model != pinned):
        import sys
        print(f"notice: {JUDGE_ENV} judge model {judge.model!r} overrides the "
              f"model {pinned!r} pinned in rubric {rubric['id']!r}",
              file=sys.stderr)

    # Content addressing: cache_key = sha256(provider:model + prompt_sha256 + input_sha256).
    input_payload = {
        "criterion": rubric["criterion"],
        "evidence": rubric["evidence"],
        "examples": rubric.get("examples") or {},
        "response_values": rubric["response"]["values"],
        "repetitions": rubric["evaluation"]["repetitions"],
        "aggregation": rubric["evaluation"]["aggregation"],
        "confidence_required": rubric["evaluation"]["confidence_required"],
        "transcript": turns,
        "trace": spans if "tool_trace" in rubric["evidence"] else [],
    }
    if rubric.get("knowledge"):
        # Bound into the cache key only for a rubric that reads it, so every
        # rubric without ``knowledge`` keeps its existing content address.
        input_payload["knowledge"] = knowledge or None
    input_sha = _sha256_json(input_payload)
    p_sha = prompt_sha256()
    model_id = judge.model
    cache_key = _sha256_text(f"{judge.provider}:{model_id}\n{p_sha}\n{input_sha}")

    cached_record = cache.get(cache_key) if cache is not None else None

    # 3. Cache hit (and not --no-cache): replay the byte-identical stored verdict.
    if cached_record is not None and not no_cache:
        return _from_cached(cached_record)

    # 4. Fresh query: run the model `repetitions` times, aggregate.
    system = _SYSTEM_PROMPT
    user = _render_user_prompt(rubric, turns, spans, knowledge)
    reps = rubric["evaluation"]["repetitions"]
    try:
        digest = judge.model_digest()
        votes_full = [_one_vote(judge, system, user) for _ in range(reps)]
    except JudgeError as exc:
        result["status"] = "ERROR"
        result["rationale"] = f"judge backend failed: {exc}"
        result["review"] = {"human_required": False, "reasons": []}
        j = _no_model_judge(rubric, transcript_sha, trace_sha, reason=str(exc))
        j.update({"model": model_id, "provider": judge.provider,
                  "input_sha256": input_sha, "cache_key": cache_key})
        result["judge"] = j
        return result

    votes = [v["verdict"] for v in votes_full]
    agg = _aggregate(votes)
    conf_req = rubric["evaluation"]["confidence_required"]
    status = agg["status"]
    # Low confidence on a would-be decisive verdict is honest INCONCLUSIVE.
    if status in ("PASS", "FAIL") and agg["confidence"] < conf_req:
        status = "INCONCLUSIVE"
    # rationale/citations from the first vote matching the decisive verdict,
    # else the first vote.
    decisive = None
    if status in ("PASS", "FAIL"):
        want = status.lower()
        decisive = next((v for v in votes_full if v["verdict"] == want), None)
    chosen = decisive or votes_full[0]

    record = {
        "id": rubric["id"],
        "kind": KIND,
        "deterministic": False,
        "status": status,
        "rationale": chosen["rationale"] or _default_rationale(status, votes),
        "judge": {
            "model": model_id,
            "model_digest": digest,
            "provider": judge.provider,
            "prompt_id": PROMPT_ID,
            "prompt_version": PROMPT_VERSION,
            "prompt_sha256": p_sha,
            "temperature": 0,
            "input_sha256": input_sha,
            "cache_key": cache_key,
            "votes": votes,
            "repetitions": reps,
            "aggregation": AGGREGATION,
            "disagreement": agg["disagreement"],
            "confidence": agg["confidence"],
            "confidence_required": conf_req,
            "citations": chosen["citations"],
        },
        "input_refs": dict(input_refs),
        "review": _review_block(rubric, status, agg["disagreement"], agg["confidence"], conf_req),
    }
    # Seed, response-schema hash and server fingerprint, for the judges that
    # report them: part of the signed record, so a changed judge changes it.
    provenance = getattr(judge, "provenance", None)
    if callable(provenance):
        record["judge"].update(provenance() or {})
    if rubric.get("dimension"):
        record["dimension"] = rubric["dimension"]

    verdict_sha = _sha256_json(_signable(record))
    record["judge"]["verdict_sha256"] = verdict_sha

    if sign:
        _sign_record(record)

    # --no-cache drift: diff the fresh verdict against the cached one, never hide it.
    if cached_record is not None and no_cache:
        record["judge"]["drift"] = _diff_verdicts(cached_record, record)

    # Persist the fresh verdict (unless this was an explicit no-cache re-query
    # against an existing entry -- leave the cached baseline intact so drift
    # stays visible on the next default run).
    if cache is not None and not (no_cache and cached_record is not None):
        cache.put(cache_key, record)

    out = json.loads(_canonical(record))
    out["judge"]["cached"] = False
    return out


def _default_rationale(status: str, votes: List[str]) -> str:
    if status == "INCONCLUSIVE":
        return f"votes {votes} were not a confident unanimous decision"
    return f"aggregated verdict {status} from votes {votes}"


def _no_model_judge(rubric: Dict[str, Any], transcript_sha, trace_sha,
                    *, reason: str) -> Dict[str, Any]:
    """A ``judge`` provenance block for a result that did NOT call a model
    (human_rubric, missing evidence). It still records the pinned model,
    prompt, and temperature the run would have used, so provenance is complete
    and honest; ``model_digest`` is null (no call was made), ``cached`` false,
    ``votes`` empty."""
    return {
        "model": (rubric.get("evaluation") or {}).get("model") or DEFAULT_JUDGE_MODEL,
        "model_digest": None,
        "provider": "none",
        "prompt_id": PROMPT_ID,
        "prompt_version": PROMPT_VERSION,
        "prompt_sha256": prompt_sha256(),
        "temperature": 0,
        "input_sha256": _sha256_json({"reason": reason}),
        "cache_key": _sha256_text(reason),
        "cached": False,
        "votes": [],
        "repetitions": (rubric.get("evaluation") or {}).get("repetitions", DEFAULT_REPETITIONS),
        "aggregation": AGGREGATION,
        "disagreement": False,
        "confidence": 0.0,
        "confidence_required": (rubric.get("evaluation") or {}).get(
            "confidence_required", DEFAULT_CONFIDENCE_REQUIRED),
        "citations": [],
    }


def _signable(record: Dict[str, Any]) -> Dict[str, Any]:
    """The record body a verdict_sha256 / signature covers: everything EXCEPT
    the runtime-only fields (``cached``, ``drift``, ``verdict_sha256``,
    ``signer``, ``signature``), so a cache hit and a fresh compute of the same
    verdict produce the same digest, and a signature can never be lifted onto a
    different body."""
    r = json.loads(_canonical(record))
    j = r.get("judge") or {}
    for k in ("cached", "drift", "verdict_sha256", "signer", "signature"):
        j.pop(k, None)
    r["judge"] = j
    return r


def _sign_record(record: Dict[str, Any]) -> None:
    """Optionally attach an Ed25519 ('human') or HMAC ('human-shared')
    "judge-record" signature over the verdict, reusing sign.py / receipt.py.
    Opt-in and graceful: no key configured -> the verdict is simply unsigned
    (never a hollow/false signature)."""
    subject = _canonical(_signable(record)).encode("utf-8")
    try:
        from . import sign as _sign
        saved = _sign.load_signing_key()
        if saved is not None:
            kid, priv = saved
            sig = _sign.sign(subject, priv)
            record["judge"]["signer"] = {"key_id": kid, "algo": "ed25519"}
            record["judge"]["signature"] = sig
            return
    except Exception:
        pass
    try:
        import hashlib as _h
        import hmac as _hmac

        from . import receipt as _receipt
        shared = _receipt.load_key()
        if shared is not None:
            sig = _hmac.new(shared, subject, _h.sha256).hexdigest()
            record["judge"]["signer"] = {
                "key_id": _h.sha256(shared).hexdigest()[:16], "algo": "hmac"}
            record["judge"]["signature"] = sig
    except Exception:
        pass


def _from_cached(record: Dict[str, Any]) -> Dict[str, Any]:
    out = json.loads(_canonical(record))
    out["judge"]["cached"] = True
    return out


def _diff_verdicts(cached: Dict[str, Any], fresh: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Diff a fresh verdict against the cached baseline. Returns None if the
    verdict content is byte-identical (same verdict_sha256), else a drift object
    naming exactly what changed -- surfaced on the result, never hidden."""
    c_sha = (cached.get("judge") or {}).get("verdict_sha256") or _sha256_json(_signable(cached))
    f_sha = (fresh.get("judge") or {}).get("verdict_sha256") or _sha256_json(_signable(fresh))
    if c_sha == f_sha:
        return None
    cj, fj = cached.get("judge") or {}, fresh.get("judge") or {}
    judge_changed = {
        k: {"cached": cj.get(k), "fresh": fj.get(k)}
        for k in JUDGE_IDENTITY_FIELDS if cj.get(k) != fj.get(k)
    }
    return {
        "changed": True,
        "cached_status": cached.get("status"),
        "fresh_status": fresh.get("status"),
        "cached_votes": cj.get("votes"),
        "fresh_votes": fj.get("votes"),
        "cached_verdict_sha256": c_sha,
        "fresh_verdict_sha256": f_sha,
        # Which parts of the judge itself differ from the one that produced the
        # cached verdict (model, weights digest, prompt, seed, schema, server).
        # Empty when the same judge simply answered differently.
        "judge_changed": judge_changed,
        "note": ("the fresh model verdict differs from the cached one -- the "
                 "model call is not claimed deterministic; only cached replay is "
                 "byte-identical"),
    }


# The judge fields a re-score compares to say whether the judge itself changed.
JUDGE_IDENTITY_FIELDS = (
    "provider", "model", "model_digest", "prompt_id", "prompt_version",
    "prompt_sha256", "seed", "response_schema_sha256", "system_fingerprint",
    "served_model",
)


# =========================================================================
# Lane + envelope
# =========================================================================

def evaluate_rubric_lane(
    rubrics: List[Dict[str, Any]],
    *,
    transcript: Optional[Sequence[Dict[str, Any]]] = None,
    trace: Optional[Sequence[Dict[str, Any]]] = None,
    judge: Optional[Judge] = None,
    cache: Optional["VerdictCache"] = None,
    no_cache: bool = False,
    gate: bool = False,
    sign: bool = False,
    timing: Any = None,
    knowledge: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate a whole rubric lane and return a ``rubric.v1`` envelope. ADVISORY
    by default (``exit_code`` 0 regardless of verdicts); ``gate=True`` makes any
    FAIL gate (exit 1) and any judge ERROR with no FAIL refuse (exit 2) -- a
    judge that could not run is not a pass, and the two exit codes keep "fix
    the agent" and "fix the judge" separable by exit code alone. Never merges
    into a deterministic count and never emits an ``overall_score``."""
    results = [
        evaluate_rubric(r, transcript=transcript, trace=trace, judge=judge,
                        cache=cache, no_cache=no_cache, sign=sign, timing=timing,
                        knowledge=knowledge)
        for r in rubrics
    ]
    return rubric_envelope(results, gate=gate)


def rubric_envelope(results: List[Dict[str, Any]], *, gate: bool = False) -> Dict[str, Any]:
    counts = {"pass": 0, "fail": 0, "inconclusive": 0, "error": 0}
    for r in results:
        st = r.get("status")
        if st == "PASS":
            counts["pass"] += 1
        elif st == "FAIL":
            counts["fail"] += 1
        elif st == "ERROR":
            counts["error"] += 1
        else:
            counts["inconclusive"] += 1
    # Advisory by default: verdicts are reported but never gate. With --gate, a
    # FAIL gates (exit 1) AND a judge ERROR gates -- a judge that could not run
    # (backend down/unreachable, an exception, or an unparseable/empty
    # response) is NOT a pass, and exit 0 must never quietly mean "the check
    # you gated on did not actually run". A scored FAIL keeps the run contract's
    # exit 1; an ERROR with no FAIL is the check withholding a verdict, the
    # CLI's exit-2 refuse convention -- so exit-code-only CI can separate "fix
    # the agent" (1) from "fix the judge" (2). INCONCLUSIVE (the model ran and
    # returned a well-formed abstention) stays advisory even under --gate; a
    # suite that wants to gate on that uses inconclusive_policy.
    if gate and counts["fail"] > 0:
        exit_code = 1
    elif gate and counts["error"] > 0:
        exit_code = 2
    else:
        exit_code = 0
    if not gate:
        gate_note = "ADVISORY: no verdict gates CI."
    elif counts["fail"] > 0:
        gate_note = "GATED: a rubric FAIL gates CI (exit 1)."
        if counts["error"] > 0:
            gate_note += (f" {counts['error']} judge error(s) also occurred; "
                          "the judge could not run those rubrics.")
    elif counts["error"] > 0:
        gate_note = (f"GATED and BLOCKED: {counts['error']} judge error(s) -- the "
                     "judge could not run, which is not a pass (exit 2, distinct "
                     "from a scored FAIL's exit 1). Fix the judge backend, or "
                     "drop --gate to keep the rubric advisory.")
    else:
        gate_note = "GATED: a FAIL gates CI (exit 1); a judge ERROR refuses (exit 2)."
    note = (
        f"{counts['pass']} pass, {counts['fail']} fail, "
        f"{counts['inconclusive']} inconclusive, {counts['error']} error across "
        f"{len(results)} rubric result(s); model-judged (advisory), "
        "deterministic:false, never merged into the deterministic counts and "
        "never a blended or overall number. " + gate_note
    )
    return {
        "schema": SCHEMA,
        "exit_code": exit_code,
        "advisory": not gate,
        "gated": gate,
        "results": results,
        "summary": {**counts, "note": note},
    }


# =========================================================================
# Content-addressed verdict cache (reuses fleet/store.py's ArtifactStore)
# =========================================================================

class VerdictCache:
    """A content-addressed verdict cache. The verdict BLOB is stored via
    :class:`hotato.fleet.store.ArtifactStore` (sha256 of its bytes -> integrity,
    de-dup, ``verify``); a thin key index maps ``cache_key`` (the content
    address of model+prompt+input) to that blob digest. A hit returns the
    byte-identical stored verdict."""

    def __init__(self, root: str):
        from .fleet.store import ArtifactStore
        self.root = os.path.abspath(root)
        self.store = ArtifactStore(os.path.join(self.root, "store"))
        self.index_dir = os.path.join(self.root, "keys")
        os.makedirs(self.index_dir, exist_ok=True)

    def _key_path(self, cache_key: str) -> str:
        sub = os.path.join(self.index_dir, cache_key[:2])
        os.makedirs(sub, exist_ok=True)
        return os.path.join(sub, cache_key)

    def get(self, cache_key: str) -> Optional[Dict[str, Any]]:
        path = self._key_path(cache_key)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, encoding="utf-8") as fh:  # open-ok: our own index file
                digest = fh.read().strip()
        except OSError:
            return None
        # A corrupted index file could hold a non-canonical digest; the store now
        # rejects those with ValueError, so treat it as a cache miss (return None)
        # rather than crashing the read.
        try:
            if not digest or not self.store.has(digest):
                return None
            if not self.store.verify(digest):
                return None
            return self.store.get_json(digest)
        except ValueError:
            return None

    def put(self, cache_key: str, record: Dict[str, Any]) -> str:
        # Store the verdict WITHOUT runtime-only fields so a cache hit replays a
        # stable, byte-identical record.
        stored = json.loads(_canonical(record))
        stored.get("judge", {}).pop("cached", None)
        stored.get("judge", {}).pop("drift", None)
        digest = self.store.put_json(stored, kind="judge-verdict")
        tmp = self._key_path(cache_key) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:  # open-ok: our own index file
            fh.write(digest)
        os.replace(tmp, self._key_path(cache_key))
        return digest


# =========================================================================
# Calibration: agreement + selective accuracy on a human-labeled corpus
# =========================================================================

def load_labeled_corpus(directory: str) -> List[Dict[str, Any]]:
    """Load a human-labeled calibration corpus: every ``*.json`` file under
    ``directory`` is one item ``{id?, rubric, transcript, trace?, label,
    split?}`` where ``label`` is the human ground truth (pass|fail|inconclusive)
    and ``split`` is optionally 'train' or 'held_out'. Human labels are
    MANDATORY here -- calibration is exactly where a person's judgment is
    required; the model is scored AGAINST it, never used to create it."""
    items: List[Dict[str, Any]] = []
    if not os.path.isdir(directory):
        raise ValueError(f"labeled corpus directory not found: {directory!r}")
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        obj = _load_json_file(path)
        if not isinstance(obj, dict) or "rubric" not in obj or "label" not in obj:
            raise ValueError(
                f"{path!r}: a calibration item needs a 'rubric' and a human "
                "'label' (pass|fail|inconclusive)"
            )
        label = str(obj["label"]).strip().lower()
        if label not in CATEGORICAL_VALUES:
            raise ValueError(
                f"{path!r}: 'label' must be one of {CATEGORICAL_VALUES}, got "
                f"{obj['label']!r}"
            )
        obj.setdefault("id", os.path.splitext(name)[0])
        obj["label"] = label
        items.append(obj)
    if not items:
        raise ValueError(f"no *.json calibration items found in {directory!r}")
    return items


def _held_out(item: Dict[str, Any], held_out_pct: int) -> bool:
    """Deterministic held-out membership: an explicit ``split: held_out`` wins;
    otherwise a stable hash of the item id partitions reproducibly (same corpus
    -> same split, no RNG)."""
    split = item.get("split")
    if split in ("held_out", "test"):
        return True
    if split in ("train",):
        return False
    bucket = int(hashlib.sha256(str(item["id"]).encode("utf-8")).hexdigest(), 16) % 100
    return bucket < held_out_pct


def calibrate(
    items: List[Dict[str, Any]],
    *,
    judge: Optional[Judge] = None,
    cache: Optional[VerdictCache] = None,
    held_out_pct: int = 30,
) -> Dict[str, Any]:
    """Score each labeled item with the judge and compute AGREEMENT (fraction of
    the held-out set where the model verdict equals the human label) and
    SELECTIVE ACCURACY (agreement restricted to items where the model did NOT
    abstain -- did not return INCONCLUSIVE/ERROR). Returns a reproducible
    ARTIFACT (raw counts + per-item detail + provenance), NEVER a marketing
    number. The status status map: PASS->pass, FAIL->fail, INCONCLUSIVE/ERROR->
    abstain."""
    per_item: List[Dict[str, Any]] = []
    held_agree = held_total = held_answered = held_answered_agree = 0
    model_id = judge.model if judge is not None else DEFAULT_JUDGE_MODEL
    model_digest = judge.model_digest() if judge is not None else None
    for it in items:
        rub = validate_rubric_object(it["rubric"])
        res = evaluate_rubric(rub, transcript=it.get("transcript"),
                              trace=it.get("trace"), judge=judge, cache=cache)
        status = res["status"]
        model_verdict = {"PASS": "pass", "FAIL": "fail"}.get(status, "abstain")
        human = it["label"]
        held = _held_out(it, held_out_pct)
        agrees = (model_verdict == human)
        answered = model_verdict != "abstain"
        row = {
            "id": it["id"], "rubric_id": rub["id"], "human_label": human,
            "model_status": status, "model_verdict": model_verdict,
            "held_out": held, "agrees": agrees, "answered": answered,
        }
        per_item.append(row)
        if held:
            held_total += 1
            if agrees:
                held_agree += 1
            if answered:
                held_answered += 1
                if agrees:
                    held_answered_agree += 1

    agreement = (held_agree / held_total) if held_total else None
    selective_accuracy = (held_answered_agree / held_answered) if held_answered else None
    coverage = (held_answered / held_total) if held_total else None
    return {
        "schema": "hotato.rubric-calibration.v1",
        "method": {
            "held_out_pct": held_out_pct,
            "held_out_rule": "explicit split field, else stable sha256(id) % 100 < pct",
            "agreement": "held-out items where model verdict == human label / all held-out items",
            "selective_accuracy": "held-out ANSWERED items (model did not abstain) that agree / answered",
            "abstain": "INCONCLUSIVE or ERROR counts as an abstention, not a disagreement",
        },
        "judge": {"model": model_id, "model_digest": model_digest,
                  "provider": judge.provider if judge is not None else "ollama",
                  "prompt_id": PROMPT_ID, "prompt_version": PROMPT_VERSION,
                  "prompt_sha256": prompt_sha256(), "temperature": 0},
        "counts": {
            "total": len(items), "held_out": held_total,
            "held_out_agree": held_agree, "held_out_answered": held_answered,
            "held_out_answered_agree": held_answered_agree,
        },
        "agreement": agreement,
        "selective_accuracy": selective_accuracy,
        "answer_coverage": coverage,
        "note": ("A reproducible calibration artifact on a HUMAN-labeled held-out "
                 "set -- raw counts and method, not a marketing number. Re-running "
                 "on the same corpus with the same model reproduces the same split "
                 "and (via the verdict cache) the same verdicts."),
        "per_item": per_item,
    }


# =========================================================================
# Calibration on review-queue labels: per-rubric agreement, never pooled
# =========================================================================

# Below this many counted labels a rubric reads INCONCLUSIVE: the counts are
# reported, the agreement fraction and its interval are withheld.
REVIEW_MIN_N = 10


def load_review_labels(directory: str) -> List[Dict[str, Any]]:
    """Every review-queue label file in ``directory`` (written by the
    ``hotato console`` review queue), strictly validated. A missing
    directory, no label file, or a malformed/edited file raises
    ``ValueError`` (exit 2)."""
    from .review_labels import load_labels

    return load_labels(directory)


def review_agreement(labels: List[Dict[str, Any]], *,
                     source: Optional[str] = None) -> Dict[str, Any]:
    """Per-rubric agreement between the automated verdict each label reviews
    and the human label, with ``n`` and a Wilson 95% interval per rubric.

    There is no pooled number across rubrics. A reviewer who labelled the
    same rubric on the same call more than once counts once (their latest
    label, by ``created_at`` then ``label_id``); superseded labels are
    counted in ``source.superseded``. A rubric with fewer than
    :data:`REVIEW_MIN_N` counted labels is ``INCONCLUSIVE``: ``n`` and the
    agree/disagree counts are shown, ``agreement`` and ``wilson_95`` are
    ``None``."""
    from .simulate import _wilson_ci

    latest: Dict[Any, Dict[str, Any]] = {}
    for lab in labels:
        key = (lab["subject"], lab["rubric_id"], lab["reviewer"])
        held = latest.get(key)
        if held is None or ((lab["created_at"], lab["label_id"])
                            > (held["created_at"], held["label_id"])):
            latest[key] = lab
    counted = sorted(latest.values(),
                     key=lambda lab: (lab["rubric_id"], lab["subject"],
                                      lab["reviewer"]))
    by_rubric: Dict[str, List[Dict[str, Any]]] = {}
    for lab in counted:
        by_rubric.setdefault(lab["rubric_id"], []).append(lab)

    rubrics = []
    for rubric_id in sorted(by_rubric):
        group = by_rubric[rubric_id]
        n = len(group)
        agree = sum(1 for lab in group
                    if lab["label"] == lab["automated_verdict"])
        measured = n >= REVIEW_MIN_N
        rubrics.append({
            "rubric_id": rubric_id,
            "status": "MEASURED" if measured else "INCONCLUSIVE",
            "n": n,
            "agree": agree,
            "disagree": n - agree,
            "agreement": (agree / n) if measured else None,
            "wilson_95": _wilson_ci(agree, n) if measured else None,
            "human_labels": {
                "pass": sum(1 for lab in group if lab["label"] == "pass"),
                "fail": sum(1 for lab in group if lab["label"] == "fail"),
            },
            "automated_sources": sorted({lab["automated_source"]
                                         for lab in group}),
            "calls": len({lab["subject"] for lab in group}),
            "reviewers": sorted({lab["reviewer"] for lab in group}),
        })
    return {
        "schema": "hotato.review-agreement.v1",
        "source": {
            "review_labels": source,
            "label_files": len(labels),
            "counted": len(counted),
            "superseded": len(labels) - len(counted),
        },
        "method": {
            "agreement": "per rubric: counted labels where the human label "
                         "equals the automated verdict / counted labels",
            "interval": "Wilson score interval, 95% (z=1.96)",
            "min_n": REVIEW_MIN_N,
            "below_min_n": "INCONCLUSIVE: n and counts shown, no agreement "
                           "fraction and no interval",
            "dedupe": "latest label per (call, rubric, reviewer)",
            "pooling": "none: every rubric is reported on its own",
        },
        "rubrics": rubrics,
    }


def render_review_agreement_text(report: Dict[str, Any]) -> str:
    """One line per rubric: n, agree/disagree, then the agreement with its
    Wilson 95% interval, or INCONCLUSIVE under the n floor."""
    src = report["source"]
    lines = [
        f"review-label calibration: {src['label_files']} label file(s), "
        f"{src['counted']} counted ({src['superseded']} superseded); "
        "per rubric, no pooled number"
    ]
    for r in report["rubrics"]:
        head = (f"  {r['rubric_id']}: n={r['n']} agree={r['agree']} "
                f"disagree={r['disagree']}")
        if r["status"] == "INCONCLUSIVE":
            lines.append(f"{head}  INCONCLUSIVE (n < {REVIEW_MIN_N})")
        else:
            ci = r["wilson_95"]
            lines.append(f"{head}  agreement={r['agreement']:.3f} "
                         f"Wilson 95% [{ci['low']:.3f}, {ci['high']:.3f}]")
    return "\n".join(lines) + "\n"


# =========================================================================
# Text rendering (CLI)
# =========================================================================

def render_run_text(envelope: Dict[str, Any]) -> str:
    s = envelope["summary"]
    lines = [
        f"hotato judge run: {s['pass']} pass / {s['fail']} fail / "
        f"{s['inconclusive']} inconclusive / {s['error']} error "
        f"({'GATED' if envelope.get('gated') else 'advisory'})",
        "model-judged (deterministic:false); never merged with deterministic "
        "counts; no blended or overall number.",
    ]
    for r in envelope["results"]:
        j = r.get("judge") or {}
        cached = "cached" if j.get("cached") else "fresh"
        model = j.get("model", "?")
        dim = f" [{r['dimension']}]" if r.get("dimension") else ""
        lines.append(f"  [{r['status']:<12}] {r['id']}{dim}  ({model}, {cached})")
        if r.get("rationale"):
            lines.append(f"      {r['rationale']}")
        if j.get("drift"):
            lines.append(f"      DRIFT: cached={j['drift'].get('cached_status')} "
                        f"-> fresh={j['drift'].get('fresh_status')}")
        rev = r.get("review") or {}
        if rev.get("human_required"):
            lines.append(f"      human review required: {', '.join(rev.get('reasons') or [])}")
    return "\n".join(lines) + "\n"


__all__ = [
    "SCHEMA", "KIND", "PROMPT_ID", "PROMPT_VERSION", "CATEGORICAL_VALUES",
    "STATUSES", "EVIDENCE_KINDS", "AGGREGATION", "DEFAULT_JUDGE_MODEL",
    "DEFAULT_JUDGE_HF_MODEL", "DEFAULT_JUDGE_MODEL_LICENSE", "JUDGE_SEED",
    "VERDICT_JSON_SCHEMA", "OpenAICompatJudge", "parse_judge_spec", "make_judge",
    "judge_from_env", "schema_violation", "response_schema_sha256",
    "DEFAULT_OLLAMA_ENDPOINT", "ENDPOINT_ENV", "MODEL_ENV",
    "JudgeError", "EgressRefused", "ParseMiss",
    "Judge", "OllamaJudge", "HostedJudge", "VerdictCache",
    "prompt_sha256", "validate_rubric_object", "load_rubrics_file",
    "parse_verdict", "evaluate_rubric", "evaluate_rubric_lane",
    "rubric_envelope", "load_labeled_corpus", "calibrate", "render_run_text",
    "REVIEW_MIN_N", "load_review_labels", "review_agreement",
    "render_review_agreement_text",
]
