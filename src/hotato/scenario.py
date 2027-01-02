"""``hotato.scenario.v1``: parse + validate a deterministic simulation scenario.

A scenario file (schema ``schema/scenario.v1.json``) declares the deterministic
INPUT side of a simulation (Phase-2 design 2.1): the ground-truth the caller
holds, the caller's scripted turn sequence + behaviour, the environment, and a
variation matrix. It is not a verdict and it never scores anything -- the
scripted-caller renderer (:mod:`hotato.simulate`) turns it into a labelled
``origin=simulated`` conversation, and only the SEPARATE Phase-1 assert layer
scores that. This module is the honesty wall made structural for the scenario
file:

* A scenario never carries an ``overall_score`` -- rejected structurally here
  and in the JSON Schema, matching ``conversation_test`` / ``assert.v1``.
* The caller declares ONLY its own turns. A script turn's ``say`` is the caller
  speaking; there is no field for the agent's words, so a scenario can never put
  words in the agent's mouth (the "did not solve the task for the agent"
  invariant, enforced at the schema level rather than hoped for at render time).
* Malformed input raises ``ValueError`` immediately -- validation runs before
  any use, so a bad file never drives a partial simulation -- exactly the
  contract :func:`hotato.conversation_test.validate_conversation_test_doc` sets
  (the caller's usage-error / exit-2 path, see :mod:`hotato.errors`).

Reproducibility here is scoped to "a seeded replay is byte-identical", never
"the model is deterministic": there is no model in this slice. The ``seed`` and
``variation_matrix`` feed :mod:`hotato.simulate`'s deterministic per-run seeding.
"""

from __future__ import annotations

import itertools
import json
import math
import re
from typing import Any, Dict, List, Tuple

from .assert_ import parse_assertions_yaml
from .errors import (
    check_kind_version as _check_kind_version,
)
from .errors import (
    open_regular as _open_regular,
)
from .errors import (
    reject_overall_score as _reject_overall_score_impl,
)

__all__ = [
    "KIND",
    "VERSION",
    "DEFAULT_SPEAKING_RATE",
    "PERSONA_FIELDS",
    "PERSONA_INTERRUPTION_STYLES",
    "PERSONA_NOISE_KINDS",
    "PERSONA_CODECS",
    "PERSONA_BANDS",
    "PERSONA_VOICE_ENGINES",
    "DTMF_DIGITS",
    "EXAMPLE_FILENAME",
    "validate_scenario_doc",
    "parse_scenario",
    "load_scenario_file",
    "build_starter",
    "example_scenario_path",
    "variable_references",
    "substitute_variables",
    "variable_combinations",
    "node_say_lines",
    "enumerate_branch_paths",
]

KIND = "hotato.scenario"
VERSION = 1

DEFAULT_SPEAKING_RATE = 1.0

#: The ``goal.type`` ``hotato import`` writes.
IMPORTED_GOAL_TYPE = "imported"


class NeedsCallerLine(ValueError):
    """A caller turn has an empty ``say``. ``hotato import`` writes it that way
    when the source describes the caller and gives no words; the person fills in
    ``field``."""

    def __init__(self, index: int) -> None:
        self.field = f"caller.script[{index}].say"
        what = ("this scenario needs the caller's opening line. Write there, in the caller's own "
                "words, the first thing the caller says (goal.target says what the caller wants)"
                if index == 0 else
                "write there, in the caller's own words, what the caller says at that turn")
        super().__init__(f"{self.field} is empty: {what}; it must be a non-empty string")

# The OPTIONAL ``persona`` block's members and the closed set of interruption
# styles it may declare (see :func:`_validate_persona`).
PERSONA_FIELDS = ("name", "version", "accent", "speaking_rate", "interruption",
                  "voice", "noise", "channel", "dtmf", "ivr", "barge_in")
PERSONA_INTERRUPTION_STYLES = ("none", "occasional", "frequent")

# Caller-realism members (rendered to audio by :mod:`hotato.simulate_audio`; the
# scripted transcript path only reads ``dtmf``/``ivr``/``barge_in``).
PERSONA_VOICE_ENGINES = ("tone", "piper", "kokoro")
PERSONA_NOISE_KINDS = ("white", "pink", "brown", "babble", "hum", "file")
PERSONA_CODECS = ("pcm16", "mulaw", "alaw")
PERSONA_BANDS = ("full", "wideband", "narrowband")
PERSONA_SAMPLE_RATES = (8000, 16000, 24000, 48000)
# The sixteen DTMF keys (ITU-T Q.23): 0-9, *, #, and the A-D column.
DTMF_DIGITS = "0123456789*#ABCD"
_MAX_BARGE_IN_JITTER_MS = 5000

# The minimal scenario shipped INSIDE the package (installed with the wheel under
# ``hotato/data/simulate/``) so ``hotato simulate --example`` runs from a bare
# ``pip install`` with no example file on disk. Its bytes are produced by
# :func:`build_starter` -- one source of truth, pinned by a test.
EXAMPLE_FILENAME = "quickstart.scenario.json"
EXAMPLE_SCENARIO_ID = "simulate-quickstart"

# A ``{name}`` template reference inside a caller ``say`` line: an identifier in
# braces. Only a valid identifier matches, so literal braces around anything else
# (e.g. code in a transcript) are left untouched -- a scenario with no template
# refs and no ``variables`` block is byte-identical to before this feature.
_VARIABLE_REF_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_VARIABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def variable_references(text: str) -> "set[str]":
    """The set of ``{name}`` template variable names referenced in ``text``. A
    plain string with no ``{identifier}`` yields the empty set."""
    if not isinstance(text, str):
        return set()
    return set(_VARIABLE_REF_RE.findall(text))


def substitute_variables(text: str, bindings: Dict[str, Any]) -> str:
    """Substitute every ``{name}`` reference in ``text`` with ``bindings[name]``
    (stringified). A reference with no binding is left VERBATIM (validation has
    already refused an unbound reference before any expansion runs). Uses a regex
    replace, never ``str.format``, so stray braces elsewhere never raise or get
    mangled -- the substitution is scoped to declared identifiers only."""
    def _repl(m: "re.Match") -> str:
        name = m.group(1)
        return str(bindings[name]) if name in bindings else m.group(0)

    return _VARIABLE_REF_RE.sub(_repl, text)


def variable_combinations(variables: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The deterministic cross product of a ``variables`` block: one binding dict
    per combination of values, iterating variable names in SORTED order and each
    name's values in declared order. An empty/absent block yields a single empty
    binding ``[{}]`` -- so a scenario without variables expands to exactly one
    (unchanged) cell along this axis."""
    if not variables:
        return [{}]
    names = sorted(variables)
    value_lists = [list(variables[n]) for n in names]
    return [
        {n: combo[i] for i, n in enumerate(names)}
        for combo in itertools.product(*value_lists)
    ]


def node_say_lines(node: Dict[str, Any]) -> List[str]:
    """The ordered caller lines a branch node speaks. A node's ``say`` is either
    a single string (one line) or a list of strings (several)."""
    say = node.get("say")
    if isinstance(say, str):
        return [say]
    return list(say or [])


def enumerate_branch_paths(branches: Dict[str, Any]) -> List[List[str]]:
    """Enumerate EVERY root-to-leaf path through a ``branches`` graph, as a list
    of node-name lists in deterministic depth-first, declared-``next`` order. A
    leaf is a node with no ``next``.

    REFUSES (``ValueError``, the caller's exit-2 path) an edge to an UNKNOWN node
    (a ``next`` naming a node not defined under ``branches.nodes``) and any CYCLE
    (a ``next`` pointing back to an ancestor on the current path) -- root-to-leaf
    paths must be finite. A shared child reached by two distinct parents (a
    diamond) is NOT a cycle: it yields one path per route, which is the point."""
    root = branches["root"]
    nodes = branches["nodes"]
    paths: List[List[str]] = []

    def _walk(name: str, trail: List[str], ancestors: "frozenset[str]") -> None:
        if name not in nodes:
            raise ValueError(
                f"branches references unknown node {name!r}; define it under "
                "branches.nodes or fix the 'next'/'root' that names it"
            )
        if name in ancestors:
            loop = " -> ".join(trail + [name])
            raise ValueError(
                f"branches contains a cycle ({loop}); every root-to-leaf path "
                "must be finite, so a node may not appear twice on one path"
            )
        trail = trail + [name]
        nxt = nodes[name].get("next") or []
        if not nxt:
            paths.append(trail)
            return
        for child in nxt:
            _walk(child, trail, ancestors | {name})

    _walk(root, [], frozenset())
    return paths


def _reject_overall_score(obj: Any, where: str) -> None:
    """Reject an ``overall_score`` key wherever the honesty invariant forbids
    one. The schema forbids it structurally too; this is the same guard on the
    code path, so a hand-built dict can never slip a score past
    :func:`validate_scenario_doc`. A scenario scores NOTHING -- it is an input.
    The reject MECHANISM is shared (:func:`hotato.errors.reject_overall_score`);
    this scenario-specific wording stays local (load-bearing per the invariant)."""
    _reject_overall_score_impl(
        obj,
        f"{where}: 'overall_score' is forbidden -- a scenario is a "
        "deterministic input, it never scores anything",
    )


def _validate_goal(goal: Any) -> None:
    if not isinstance(goal, dict):
        raise ValueError("'goal' is required and must be a mapping {type, target}")
    for field in ("type", "target"):
        val = goal.get(field)
        if not val or not isinstance(val, str):
            raise ValueError(f"goal.{field} is required and must be a non-empty string")


def _validate_turn(idx: int, turn: Any) -> None:
    """One scripted caller turn: a mapping with a non-empty ``say`` string and,
    at most, one label trigger (``when_agent_asks`` or ``after``). The absence of
    any agent-side field is the structural guarantee that a scenario can only
    ever declare the CALLER's words."""
    if not isinstance(turn, dict):
        raise ValueError(f"caller.script[{idx}] must be a mapping")
    say = turn.get("say")
    if not say or not isinstance(say, str):
        raise ValueError(
            f"caller.script[{idx}] is missing a non-empty string 'say' (the "
            "caller's spoken turn)"
        )
    triggers = [k for k in ("when_agent_asks", "after") if k in turn]
    if len(triggers) > 1:
        raise ValueError(
            f"caller.script[{idx}] has both {triggers[0]!r} and {triggers[1]!r}; "
            "a turn may carry at most one label trigger"
        )
    for k in triggers:
        if not turn[k] or not isinstance(turn[k], str):
            raise ValueError(
                f"caller.script[{idx}].{k} must be a non-empty label string"
            )


def _validate_behavior(behavior: Any) -> None:
    if behavior is None:
        return
    if not isinstance(behavior, dict):
        raise ValueError("caller.behavior must be a mapping")
    rate = behavior.get("speaking_rate", DEFAULT_SPEAKING_RATE)
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or rate <= 0:
        raise ValueError(
            f"caller.behavior.speaking_rate must be a positive number, got {rate!r}"
        )
    interruptions = behavior.get("interruptions")
    if interruptions is not None:
        if not isinstance(interruptions, list):
            raise ValueError("caller.behavior.interruptions must be a list")
        for j, itr in enumerate(interruptions):
            if not isinstance(itr, dict):
                raise ValueError(f"caller.behavior.interruptions[{j}] must be a mapping")
            trig = itr.get("trigger")
            if not trig or not isinstance(trig, str):
                raise ValueError(
                    f"caller.behavior.interruptions[{j}] is missing a string 'trigger'"
                )
            off = itr.get("offset_ms")
            if isinstance(off, bool) or not isinstance(off, int) or off < 0:
                raise ValueError(
                    f"caller.behavior.interruptions[{j}].offset_ms must be an "
                    f"integer >= 0, got {off!r}"
                )
    bc = behavior.get("backchannels")
    if bc is not None:
        if not isinstance(bc, dict):
            raise ValueError("caller.behavior.backchannels must be a mapping")
        prob = bc.get("probability", 0.0)
        if isinstance(prob, bool) or not isinstance(prob, (int, float)) or not (
            0.0 <= prob <= 1.0
        ):
            raise ValueError(
                f"caller.behavior.backchannels.probability must be a number in "
                f"[0, 1], got {prob!r}"
            )


def _validate_caller(caller: Any) -> None:
    if not isinstance(caller, dict):
        raise ValueError("'caller' is required and must be a mapping")
    script = caller.get("script")
    if not isinstance(script, list) or not script:
        raise ValueError("caller.script is required and must be a non-empty list of turns")
    for idx, turn in enumerate(script):
        if isinstance(turn, dict) and turn.get("say") == "":
            raise NeedsCallerLine(idx)
        _validate_turn(idx, turn)
    _validate_behavior(caller.get("behavior"))


def _validate_agent_mock(am: Any) -> None:
    """Validate the OPTIONAL ``agent_mock`` block: the deterministic MOCK agent
    a scenario may declare so an OFFLINE simulation can exercise the outcome/
    policy authorities end-to-end (Phase-2 "tool mocks + deterministic state
    sandbox", 1.3 item 9). It is ADDITIVE and gated -- a scenario without it
    renders byte-identically. A mock is never a real agent: the produced
    conversation stays ``origin=simulated`` and the mock tool/state evidence is
    labelled as the simulator's, never a live agent's.

    * ``tools`` -- an ordered list of ``{name, arguments?, result?|error?,
      latency_ms?}`` the mock agent "invokes"; :mod:`hotato.simulate` renders
      each as a ``tool_call`` span (Authority 1) the ``tool_result``/
      ``tool_error`` assertions read.
    * ``handoff`` -- ``{to}``; rendered as a ``handoff`` span.
    * ``termination`` -- ``{reason?, by?}``; rendered as a ``termination`` span.
    * ``state`` -- a ``{resource: rows}`` post-call sandbox (Authority 2) a
      :class:`hotato.state_adapter.MockStateAdapter` serves to ``state`` /
      ``state_change`` assertions.

    This block declares AGENT-side evidence, never caller turns -- the caller
    script stays the only place caller words live (the "did not solve the task
    for the agent" invariant is unaffected: there is no real agent here)."""
    if am is None:
        return
    if not isinstance(am, dict):
        raise ValueError("'agent_mock' must be a mapping")
    _reject_overall_score(am, "agent_mock")
    tools = am.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            raise ValueError("agent_mock.tools must be a list")
        for j, t in enumerate(tools):
            if not isinstance(t, dict):
                raise ValueError(f"agent_mock.tools[{j}] must be a mapping")
            name = t.get("name")
            if not name or not isinstance(name, str):
                raise ValueError(f"agent_mock.tools[{j}] is missing a string 'name'")
            if "arguments" in t and not isinstance(t["arguments"], dict):
                raise ValueError(f"agent_mock.tools[{j}].arguments must be a mapping")
            if "result" in t and not isinstance(t["result"], dict):
                raise ValueError(f"agent_mock.tools[{j}].result must be a mapping")
            lat = t.get("latency_ms")
            if lat is not None and (isinstance(lat, bool)
                                    or not isinstance(lat, (int, float))
                                    or not math.isfinite(lat) or lat < 0):
                raise ValueError(
                    f"agent_mock.tools[{j}].latency_ms must be a number >= 0")
            at = t.get("at_ms")
            if at is not None and (
                isinstance(at, bool)
                or not isinstance(at, (int, float))
                or not math.isfinite(at)
                or at < 0
            ):
                raise ValueError(
                    f"agent_mock.tools[{j}].at_ms must be a finite number >= 0"
                )
    handoff = am.get("handoff")
    if handoff is not None:
        if not isinstance(handoff, dict) or not handoff.get("to"):
            raise ValueError("agent_mock.handoff must be a mapping with a 'to'")
    term = am.get("termination")
    if term is not None and not isinstance(term, dict):
        raise ValueError("agent_mock.termination must be a mapping")
    state = am.get("state")
    if state is not None and not isinstance(state, dict):
        raise ValueError(
            "agent_mock.state must be a {resource: rows} post-call sandbox")


def _validate_persona(persona: Any, caller: Dict[str, Any]) -> None:
    """Validate the OPTIONAL ``persona`` block: a named, versioned description of
    WHO the scripted caller is. ``name`` (non-empty string) and ``version``
    (integer >= 1) identify it; ``accent`` (non-empty string label),
    ``speaking_rate`` (positive finite number) and ``interruption`` (one of
    :data:`PERSONA_INTERRUPTION_STYLES`) are optional.

    ``speaking_rate`` is the caller's default pace: it applies when
    ``caller.behavior.speaking_rate`` is absent, and an explicit behavior rate
    (or a ``variation_matrix`` rate) wins. ``interruption: "none"`` alongside
    declared ``caller.behavior.interruptions`` is a contradiction and refused.
    The caller-realism members (``voice``, ``noise``, ``channel``, ``dtmf``,
    ``ivr``, ``barge_in``) are validated by :func:`_validate_persona_realism`;
    ``noise`` and ``channel`` act only when the caller is rendered to audio
    (:mod:`hotato.simulate_audio`), so the scripted transcript path keeps
    ``environment.noise`` as the declared label. Additive and gated -- a
    scenario without a persona validates and renders byte-identically."""
    if persona is None:
        return
    if not isinstance(persona, dict):
        raise ValueError(
            "'persona' must be a mapping {name, version, accent?, "
            "speaking_rate?, interruption?, voice?, noise?, channel?, dtmf?, "
            "ivr?, barge_in?}"
        )
    _reject_overall_score(persona, "persona")
    unknown = sorted(set(persona) - set(PERSONA_FIELDS))
    if unknown:
        raise ValueError(
            f"persona has unknown field(s) {unknown}; allowed: "
            f"{list(PERSONA_FIELDS)}"
        )
    name = persona.get("name")
    if not name or not isinstance(name, str):
        raise ValueError("persona.name is required and must be a non-empty string")
    ver = persona.get("version")
    if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
        raise ValueError(
            f"persona.version is required and must be an integer >= 1, got {ver!r}"
        )
    if "accent" in persona:
        accent = persona["accent"]
        if not accent or not isinstance(accent, str):
            raise ValueError(
                f"persona.accent must be a non-empty string label, got {accent!r}"
            )
    if "speaking_rate" in persona:
        rate = persona["speaking_rate"]
        ok = not isinstance(rate, bool) and isinstance(rate, (int, float))
        if ok:
            try:  # a JSON integer too large for a float overflows here
                ok = math.isfinite(float(rate)) and rate > 0
            except OverflowError:
                ok = False
        if not ok:
            raise ValueError(
                f"persona.speaking_rate must be a positive number, got {rate!r}"
            )
    if "interruption" in persona:
        style = persona["interruption"]
        if style not in PERSONA_INTERRUPTION_STYLES:
            raise ValueError(
                f"persona.interruption must be one of "
                f"{list(PERSONA_INTERRUPTION_STYLES)}, got {style!r}"
            )
        declared = (caller.get("behavior") or {}).get("interruptions") or []
        if style == "none" and declared:
            raise ValueError(
                "persona.interruption is 'none' but caller.behavior declares "
                f"{len(declared)} interruption(s); make them agree"
            )
    _validate_persona_realism(persona, caller)


def _num(value: Any, where: str, low: float, high: float,
         *, integer: bool = False) -> float:
    """A finite number in ``[low, high]`` (an integer when ``integer``)."""
    ok = not isinstance(value, bool) and isinstance(value, (int, float))
    if integer:
        ok = ok and isinstance(value, int)
    if ok:
        try:
            ok = math.isfinite(float(value)) and low <= value <= high
        except OverflowError:
            ok = False
    if not ok:
        kind = "an integer" if integer else "a number"
        raise ValueError(f"{where} must be {kind} in [{low:g}, {high:g}], got {value!r}")
    return float(value)


def _mapping(value: Any, where: str, allowed: Tuple[str, ...]) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be a mapping with fields {list(allowed)}")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise ValueError(f"{where} has unknown field(s) {unknown}; allowed: {list(allowed)}")
    return value


def _dtmf_digits(value: Any, where: str) -> str:
    if (not isinstance(value, str) or not value or len(value) > 64
            or any(ch not in DTMF_DIGITS for ch in value)):
        raise ValueError(
            f"{where} must be 1-64 DTMF keys from {DTMF_DIGITS!r}, got {value!r}")
    return value


def _validate_persona_realism(persona: Dict[str, Any], caller: Dict[str, Any]) -> None:
    """The caller-realism members of ``persona``: ``voice`` (which TTS engine and
    voice speak the caller), ``noise`` (a background-noise bed at an SNR),
    ``channel`` (codec, sample rate, band limit, packet loss, clipping, gain),
    ``dtmf`` (keypad presses at fixed times), ``ivr`` (a menu path pressed as
    DTMF) and ``barge_in`` (seeded jitter on the declared interruption
    offsets). Each is optional and gated: absent, nothing renders differently."""
    if "voice" in persona:
        voice = _mapping(persona["voice"], "persona.voice", ("engine", "id"))
        if not voice:
            raise ValueError("persona.voice must declare 'engine' and/or 'id'")
        if "engine" in voice and voice["engine"] not in PERSONA_VOICE_ENGINES:
            raise ValueError(
                f"persona.voice.engine must be one of {list(PERSONA_VOICE_ENGINES)}, "
                f"got {voice['engine']!r}")
        if "id" in voice and (not isinstance(voice["id"], str) or not voice["id"]
                              or len(voice["id"]) > 128):
            raise ValueError("persona.voice.id must be a non-empty string label")
    if "noise" in persona:
        noise = _mapping(persona["noise"], "persona.noise",
                         ("kind", "snr_db", "category"))
        if noise.get("kind") not in PERSONA_NOISE_KINDS:
            raise ValueError(
                f"persona.noise.kind is required, one of {list(PERSONA_NOISE_KINDS)}, "
                f"got {noise.get('kind')!r}")
        if "snr_db" in noise:
            _num(noise["snr_db"], "persona.noise.snr_db", -10, 60)
        if "category" in noise:
            cat = noise["category"]
            if (not isinstance(cat, str) or not re.fullmatch(r"[A-Za-z0-9_\-/]{1,64}", cat)
                    or ".." in cat or cat.startswith("/")):
                raise ValueError(
                    "persona.noise.category must be a relative folder label such "
                    f"as 'musan/noise', got {cat!r}")
        elif noise["kind"] == "file":
            raise ValueError(
                "persona.noise.kind 'file' needs a 'category' (the folder under "
                "the noise directory, e.g. 'musan/noise')")
    if "channel" in persona:
        ch = _mapping(persona["channel"], "persona.channel",
                      ("codec", "sample_rate", "band", "packet_loss",
                       "clip_dbfs", "gain_db"))
        if "codec" in ch and ch["codec"] not in PERSONA_CODECS:
            raise ValueError(
                f"persona.channel.codec must be one of {list(PERSONA_CODECS)}, "
                f"got {ch['codec']!r}")
        if "sample_rate" in ch and (isinstance(ch["sample_rate"], bool)
                                    or ch["sample_rate"] not in PERSONA_SAMPLE_RATES):
            raise ValueError(
                f"persona.channel.sample_rate must be one of "
                f"{list(PERSONA_SAMPLE_RATES)}, got {ch['sample_rate']!r}")
        if "band" in ch and ch["band"] not in PERSONA_BANDS:
            raise ValueError(
                f"persona.channel.band must be one of {list(PERSONA_BANDS)}, "
                f"got {ch['band']!r}")
        if "packet_loss" in ch:
            _num(ch["packet_loss"], "persona.channel.packet_loss", 0, 0.5)
        if "clip_dbfs" in ch:
            _num(ch["clip_dbfs"], "persona.channel.clip_dbfs", -40, 0)
        if "gain_db" in ch:
            _num(ch["gain_db"], "persona.channel.gain_db", -40, 20)
        if ch.get("codec") in ("mulaw", "alaw") and ch.get("sample_rate", 8000) != 8000:
            raise ValueError(
                "persona.channel: a G.711 codec (mulaw/alaw) runs at 8000 Hz; "
                "drop sample_rate or set it to 8000")
    if "dtmf" in persona:
        presses = persona["dtmf"]
        if not isinstance(presses, list) or not presses or len(presses) > 64:
            raise ValueError("persona.dtmf must be a non-empty list of {digits, at_s}")
        for j, press in enumerate(presses):
            where = f"persona.dtmf[{j}]"
            press = _mapping(press, where, ("digits", "at_s", "tone_ms", "gap_ms"))
            _dtmf_digits(press.get("digits"), f"{where}.digits")
            _num(press.get("at_s"), f"{where}.at_s", 0, 3600)
            if "tone_ms" in press:
                _num(press["tone_ms"], f"{where}.tone_ms", 40, 1000, integer=True)
            if "gap_ms" in press:
                _num(press["gap_ms"], f"{where}.gap_ms", 40, 1000, integer=True)
    if "ivr" in persona:
        ivr = _mapping(persona["ivr"], "persona.ivr",
                       ("menu_path", "at_s", "interval_s"))
        path = ivr.get("menu_path")
        if not isinstance(path, list) or not path or len(path) > 32:
            raise ValueError(
                "persona.ivr.menu_path must be a non-empty list of key presses "
                "(a string such as '2', or {press, for})")
        for j, step in enumerate(path):
            where = f"persona.ivr.menu_path[{j}]"
            if isinstance(step, str):
                _dtmf_digits(step, where)
                continue
            step = _mapping(step, where, ("press", "for"))
            _dtmf_digits(step.get("press"), f"{where}.press")
            if "for" in step and (not isinstance(step["for"], str) or not step["for"]):
                raise ValueError(f"{where}.for must be a non-empty string label")
        if "at_s" in ivr:
            _num(ivr["at_s"], "persona.ivr.at_s", 0, 3600)
        if "interval_s" in ivr:
            _num(ivr["interval_s"], "persona.ivr.interval_s", 0.2, 120)
    if "barge_in" in persona:
        bi = _mapping(persona["barge_in"], "persona.barge_in", ("jitter_ms",))
        _num(bi.get("jitter_ms"), "persona.barge_in.jitter_ms", 0,
             _MAX_BARGE_IN_JITTER_MS, integer=True)
        declared = (caller.get("behavior") or {}).get("interruptions") or []
        if not declared:
            raise ValueError(
                "persona.barge_in jitters the declared interruption offsets, but "
                "caller.behavior declares no interruptions")


def _validate_variables(variables: Any) -> None:
    """Validate the OPTIONAL ``variables`` block: a mapping of name -> a non-empty
    list of scalar values (strings or numbers). Each declared variable is a matrix
    axis (:func:`variable_combinations`); its values are substituted into ``{name}``
    template references in the caller's ``say`` lines. It is ADDITIVE and gated --
    a scenario without it expands byte-identically. The unbound-reference check
    (a ``{name}`` with no declared variable) lives in :func:`validate_scenario_doc`
    where both the caller script and any branch nodes are in view."""
    if variables is None:
        return
    if not isinstance(variables, dict) or not variables:
        raise ValueError(
            "'variables' must be a non-empty mapping of name -> list of values"
        )
    for name, values in variables.items():
        if not isinstance(name, str) or not _VARIABLE_NAME_RE.match(name):
            raise ValueError(
                f"variables key {name!r} must be an identifier "
                "([A-Za-z_][A-Za-z0-9_]*) so it can be a '{name}' template"
            )
        if not isinstance(values, list) or not values:
            raise ValueError(
                f"variables[{name!r}] must be a non-empty list of values"
            )
        for v in values:
            if isinstance(v, bool) or not isinstance(v, (str, int, float)):
                raise ValueError(
                    f"variables[{name!r}] values must be strings or numbers, "
                    f"got {v!r}"
                )


def _validate_node_say(name: str, say: Any) -> None:
    if isinstance(say, str):
        if not say:
            raise ValueError(
                f"branches.nodes[{name!r}].say must be a non-empty caller line"
            )
        return
    if isinstance(say, list) and say and all(
        isinstance(x, str) and x for x in say
    ):
        return
    raise ValueError(
        f"branches.nodes[{name!r}].say must be a non-empty caller line string "
        "or a non-empty list of such strings"
    )


def _validate_branches(branches: Any) -> None:
    """Validate the OPTIONAL ``branches`` block: a decision tree/DAG of named
    nodes the caller walks. ``root`` names the entry node; ``nodes`` maps a name
    to ``{say, next?}`` where ``say`` is the node's caller line(s) and ``next`` is
    the list of successor node names (a leaf has none). Every root-to-leaf path
    is a deterministic expansion cell (:func:`enumerate_branch_paths`); its lines
    are appended to the base caller script for that run. It is ADDITIVE and gated
    -- a scenario without it expands byte-identically.

    REFUSES (``ValueError``, exit 2): a missing/blank ``root``; an empty/malformed
    ``nodes`` map; a bad node ``say``/``next``; a ``root`` that is not a defined
    node; an edge to an UNKNOWN node; and any CYCLE (all three graph faults are
    surfaced by walking the graph here, up front, before any expansion)."""
    if branches is None:
        return
    if not isinstance(branches, dict):
        raise ValueError(
            "'branches' must be a mapping with a 'root' node name and a 'nodes' map"
        )
    _reject_overall_score(branches, "branches")
    root = branches.get("root")
    if not root or not isinstance(root, str):
        raise ValueError(
            "branches.root is required and must name the entry node (a string)"
        )
    nodes = branches.get("nodes")
    if not isinstance(nodes, dict) or not nodes:
        raise ValueError(
            "branches.nodes is required and must be a non-empty mapping of node "
            "name -> {say, next?}"
        )
    for nname, node in nodes.items():
        if not isinstance(node, dict):
            raise ValueError(f"branches.nodes[{nname!r}] must be a mapping")
        _reject_overall_score(node, f"branches.nodes[{nname!r}]")
        _validate_node_say(nname, node.get("say"))
        nxt = node.get("next")
        if nxt is not None and (
            not isinstance(nxt, list)
            or not all(isinstance(x, str) and x for x in nxt)
        ):
            raise ValueError(
                f"branches.nodes[{nname!r}].next must be a list of successor "
                "node-name strings"
            )
    if root not in nodes:
        raise ValueError(
            f"branches.root {root!r} is not a defined node; add it under "
            "branches.nodes"
        )
    # Walk the whole graph now so an unknown-node edge or a cycle is refused up
    # front (exit 2), never at render time.
    enumerate_branch_paths(branches)


def _collect_variable_refs(doc: Dict[str, Any]) -> "set[str]":
    """Every ``{name}`` template reference across the base caller script AND any
    branch-node lines -- the full set a scenario must declare in ``variables``."""
    refs: "set[str]" = set()
    for turn in (doc.get("caller") or {}).get("script") or []:
        if isinstance(turn, dict):
            refs |= variable_references(turn.get("say", ""))
    branches = doc.get("branches")
    if isinstance(branches, dict):
        for node in (branches.get("nodes") or {}).values():
            if isinstance(node, dict):
                for line in node_say_lines(node):
                    refs |= variable_references(line)
    return refs


def _validate_variation_matrix(vm: Any) -> None:
    if vm is None:
        return
    if not isinstance(vm, dict):
        raise ValueError("'variation_matrix' must be a mapping")
    _reject_overall_score(vm, "variation_matrix")
    for name, itemtype in (
        ("locale", str), ("noise", str), ("behavior", str),
    ):
        vals = vm.get(name)
        if vals is not None:
            if not isinstance(vals, list) or not all(
                isinstance(v, str) for v in vals
            ):
                raise ValueError(
                    f"variation_matrix.{name} must be a list of strings"
                )
    rates = vm.get("speaking_rate")
    if rates is not None:
        if not isinstance(rates, list) or not all(
            (not isinstance(v, bool)) and isinstance(v, (int, float)) and v > 0
            for v in rates
        ):
            raise ValueError(
                "variation_matrix.speaking_rate must be a list of positive numbers"
            )
    shifts = vm.get("barge_in_shift_ms")
    if shifts is not None:
        if not isinstance(shifts, list) or not shifts or not all(
            (not isinstance(v, bool)) and isinstance(v, int) and -5000 <= v <= 5000
            for v in shifts
        ):
            raise ValueError(
                "variation_matrix.barge_in_shift_ms must be a non-empty list of "
                "integers in [-5000, 5000] (ms added to every declared "
                "interruption offset, clamped at 0)"
            )
    reps = vm.get("repetitions", 1)
    if isinstance(reps, bool) or not isinstance(reps, int) or reps < 1:
        raise ValueError(
            f"variation_matrix.repetitions must be an integer >= 1, got {reps!r}"
        )


def validate_scenario_doc(doc: Any) -> Dict[str, Any]:
    """Validate a parsed scenario document and return a NORMALIZED copy with
    defaults applied (``facts`` -> ``{}``, ``caller.behavior.speaking_rate`` ->
    ``1.0`` when absent, ``seed`` -> ``0``). Raises ``ValueError`` on anything
    malformed: not a mapping; a wrong ``kind``/``version`` const; a missing
    ``id``/``goal``/``caller``; a bad goal/turn/behavior; a malformed
    ``variation_matrix``; a non-integer ``seed``; or a forbidden
    ``overall_score``.

    Nothing here renders or scores -- this is pure structural validation of the
    scenario file, run before any use, mirroring
    :func:`hotato.conversation_test.validate_conversation_test_doc`."""
    if not isinstance(doc, dict):
        raise ValueError(
            "scenario document must be a mapping with 'kind', 'version', 'id', "
            "'goal', and 'caller'"
        )
    _reject_overall_score(doc, "scenario document")

    # An actionable kind mismatch BEFORE the shared const check: the two "scenario"
    # concepts collide by name, and the bare ``'kind' must be 'hotato.scenario'``
    # leaves a new user stranded. Name what they DO have and the exact command
    # that produces a scenario ``simulate`` accepts.
    kind = doc.get("kind")
    if kind != KIND:
        if kind == "hotato.conversation-test":
            what = (
                " -- that is a conversation-test file (what `hotato scenario "
                "init` writes; `hotato scenario validate` checks it), NOT a simulate "
                "scenario"
            )
        elif kind == "hotato.test-case":
            what = (
                " -- that is a test case from `hotato generate`, NOT a "
                "simulate scenario. To turn an agent's "
                "prompt into simulate scenarios, use `hotato scenario generate`"
            )
        else:
            what = ""
        raise ValueError(
            f"'kind' must be {KIND!r} (a hotato.scenario.v1 doc), got "
            f"{kind!r}{what}. Get a valid scenario with `hotato simulate --init "
            "demo.scenario.json` (then `hotato simulate demo.scenario.json`), "
            "or run the bundled one with `hotato simulate --example`. See "
            "docs/SIMULATE.md."
        )

    _check_kind_version(doc, kind=KIND, version=VERSION, subject="scenario")

    sid = doc.get("id")
    if not sid or not isinstance(sid, str):
        raise ValueError("scenario is missing a string 'id'")

    _validate_goal(doc.get("goal"))

    facts = doc.get("facts", {})
    if not isinstance(facts, dict):
        raise ValueError("'facts' must be a mapping of the caller's ground-truth")

    _validate_caller(doc.get("caller"))

    env = doc.get("environment")
    if env is not None and not isinstance(env, dict):
        raise ValueError("'environment' must be a mapping")

    _validate_persona(doc.get("persona"), doc["caller"])
    _validate_variation_matrix(doc.get("variation_matrix"))
    if (doc.get("variation_matrix") or {}).get("barge_in_shift_ms") and not (
        (doc["caller"].get("behavior") or {}).get("interruptions")
    ):
        raise ValueError(
            "variation_matrix.barge_in_shift_ms shifts the declared interruption "
            "offsets, but caller.behavior declares no interruptions")
    _validate_agent_mock(doc.get("agent_mock"))
    if "mock_backend" in doc:
        from .sim.toolmock import validate_backend
        validate_backend(doc["mock_backend"])
        if "state" in (doc.get("agent_mock") or {}):
            raise ValueError("use mock_backend.state instead of also setting agent_mock.state")
    if "assertions" in doc:
        from .assert_ import validate_assertions_doc
        block = doc["assertions"]
        _, rules = validate_assertions_doc(block)
        if set(block) - {"version", "assertions", "inconclusive_policy"}:
            raise ValueError("unknown scenario assertions field; use version, assertions, inconclusive_policy")
        for rule in rules:
            if rule["kind"] not in ("tool_call", "state"):
                raise ValueError(f"scenario assertion {rule['id']!r}: use tool_call or state; "
                                 "use --matrix --conversation-test for other kinds")
    _validate_variables(doc.get("variables"))
    _validate_branches(doc.get("branches"))

    # Every ``{name}`` template referenced by a caller line (script or branch
    # node) must be declared in ``variables``; an unbound reference is refused up
    # front (exit 2), never left to substitute to a literal at render time.
    declared_vars = set(doc.get("variables") or {})
    unbound = _collect_variable_refs(doc) - declared_vars
    if unbound:
        raise ValueError(
            "caller script references undeclared variable(s) "
            f"{sorted(unbound)}; declare each under 'variables' as name -> list "
            "of values (an unbound '{name}' template)"
        )

    seed = doc.get("seed", 0)
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError(f"'seed' must be an integer >= 0, got {seed!r}")

    # Normalized copy with defaults applied (the raw doc is never mutated).
    norm = dict(doc)
    norm["facts"] = dict(facts)
    norm["seed"] = seed
    caller = dict(norm["caller"])
    behavior = dict(caller.get("behavior") or {})
    # The persona's pace is the default; an explicit behavior rate wins.
    persona = doc.get("persona") or {}
    behavior.setdefault(
        "speaking_rate", persona.get("speaking_rate", DEFAULT_SPEAKING_RATE))
    caller["behavior"] = behavior
    norm["caller"] = caller
    return norm


def parse_scenario(text: str) -> Any:
    """Parse a scenario document from text. Reuses the dependency-free
    YAML-subset / JSON parser :func:`hotato.assert_.parse_assertions_yaml`, so
    scenario files stay zero-install (JSON, or the same small YAML subset the
    assertion / conversation-test files use). Raises ``ValueError`` on a
    malformed document. This only parses; call :func:`validate_scenario_doc` to
    validate."""
    return parse_assertions_yaml(text)


def load_scenario_file(path: str) -> Dict[str, Any]:
    """Load, parse, and validate a scenario file, returning the normalized doc.
    A FIFO/named-pipe path raises immediately (via
    :func:`hotato.errors.open_regular`) instead of blocking forever; a malformed
    document raises ``ValueError`` (the caller's exit-2 path)."""
    with _open_regular(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    return validate_scenario_doc(parse_scenario(text))


def build_starter(scenario_id: str = "demo") -> str:
    """Return a MINIMAL valid ``hotato.scenario.v1`` document as JSON text that
    ``hotato simulate`` accepts as-is -- the onboarding scenario ``hotato
    simulate --init`` writes and the bundled ``--example`` ships.

    It round-trips through :func:`parse_scenario` + :func:`validate_scenario_doc`
    and renders to a faithful (non ``SIMULATOR_INVALID``) ``origin=simulated``
    conversation. Deliberately tiny: a two-turn scripted caller, backchannels
    off (so it is byte-identical at every seed), no variation matrix, no
    ``agent_mock``. It is a starter you EDIT for your own agent, never a claim
    these are the right caller turns for your call."""
    doc = {
        "kind": KIND,
        "version": VERSION,
        "id": scenario_id or "demo",
        "goal": {"type": "get_refund", "target": "order A-1001"},
        "facts": {"order_id": "A-1001"},
        "caller": {
            "script": [
                {"say": "Hi, my order A-1001 arrived damaged and I would like "
                        "a refund."},
                {"say": "Yes, please refund it to my card."},
            ],
            "behavior": {"backchannels": {"probability": 0.0}},
        },
        "environment": {"locale": "en-US", "route": "phone"},
        "seed": 0,
    }
    # sort_keys keeps the bytes stable so the packaged --example file and this
    # builder can be pinned equal by a test.
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def example_scenario_path() -> str:
    """Absolute path to the minimal scenario bundled INSIDE the package (shipped
    in the wheel under ``hotato/data/simulate/``), so ``hotato simulate
    --example`` runs from a bare ``pip install`` with no example file on disk."""
    from importlib import resources  # deferred: import cost at interpreter start

    return str(
        resources.files("hotato").joinpath("data", "simulate", EXAMPLE_FILENAME)
    )
