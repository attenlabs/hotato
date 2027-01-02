"""The agent-surface tools of hotato-mcp: simulate, scenario, judge, redteam,
load, improve, monitor and ui.

Each tool covers one job and, where a job spans several commands, takes an
``action`` (or ``mode``). A tool is a table of :class:`Route` rows: the argv a
call turns into, the properties that route accepts, the gates that apply. A
route is advertised only when every command it needs is registered in
:mod:`hotato.commands`, so a tool never lists something that cannot run.

Short routes run in this process through ``hotato.cli.main``; long routes run
as a child process with a timeout. Standard library only.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from . import mcp_limits

#: property -> (flag, json kind). A flag of "" is positional, None is not an argv flag.
Props = Dict[str, Tuple[Optional[str], str]]

ALERT_ENV = ("HOTATO_SLACK_WEBHOOK_URL", "HOTATO_ALERT_EMAIL_TO", "HOTATO_PAGERDUTY_ROUTING_KEY",
             "HOTATO_TEAMS_WEBHOOK_URL", "HOTATO_MONITOR_WEBHOOK_URL")
ALERT_ENV_PREFIXES = ("HOTATO_SMTP_",)

GATED_FLAGS = {
    "--egress-opt-in": "chat_url on this machine, or the operator's HOTATO_MCP_ALLOW_REMOTE_TARGET=1",
    "--judge-egress-opt-in": "a model on this machine, or the operator's HOTATO_MCP_ALLOW_REMOTE_TARGET=1",
    "--allow-remote": "a target on this machine, or the operator's HOTATO_MCP_ALLOW_REMOTE_TARGET=1",
    "--replay-allow-remote": "a target on this machine, or the operator's HOTATO_MCP_ALLOW_REMOTE_TARGET=1",
    "--api-key": "the platform's key in the server's environment",
    "--account-sid": "the platform's account variables in the server's environment",
    "--auth-token": "the platform's account variables in the server's environment",
    "--slack-webhook-url": "send_alerts=true with the operator's environment",
    "--email-to": "send_alerts=true with the operator's environment",
    "--pagerduty-routing-key": "send_alerts=true with the operator's environment",
    "--webhook-url": "send_alerts=true with the operator's environment",
    "--teams-webhook-url": "send_alerts=true with the operator's environment",
    "--host": "nothing: the console always binds 127.0.0.1",
    "--livekit-token-env": "the operator's environment",
    "--livekit-token-file": "the operator's environment",
}

REMOTE_ENV = "HOTATO_MCP_ALLOW_REMOTE_TARGET"
TELEPHONY_ENV = "HOTATO_MCP_ALLOW_TELEPHONY"
DEFAULT_TIMEOUT = 600


@dataclass(frozen=True)
class Route:
    """One action of a tool."""

    head: Tuple[str, ...]
    props: Props = field(default_factory=dict)
    required: Tuple[str, ...] = ()
    fixed: Tuple[str, ...] = ()
    #: ((property, flag, "unless_true" | "unless_false"), ...): a flag added unless the property says otherwise
    implicit: Tuple[Tuple[str, str, str], ...] = ()
    long: bool = False
    long_when: Optional[str] = None        # a property that makes a short route long
    engine: Optional[str] = None           # name of a function in this module
    needs: Tuple[str, ...] = ()            # commands that must be registered (default: head[0])
    gate: Optional[str] = None             # an environment variable the operator must set

    def commands_needed(self) -> Tuple[str, ...]:
        if self.needs:
            return self.needs
        return () if self.engine and not self.head else (self.head[0],)


@dataclass(frozen=True)
class AgentTool:
    name: str
    title: str
    description: str
    selector: str
    routes: Dict[str, Route]
    default: str
    annotations: Dict[str, bool]
    docs: Dict[str, str]
    #: property -> ("url" | "judge", the command's own opt-in flag)
    remote: Dict[str, Tuple[str, str]] = field(default_factory=dict)


class Refused(Exception):
    """A call that is refused before anything runs (exit 2, ok false)."""


# ---------------------------------------------------------------------------
# availability
# ---------------------------------------------------------------------------

def _registered() -> frozenset:
    from . import commands

    return commands.registered_names()


def route_missing(route: Route) -> List[str]:
    have = _registered()
    return [n for n in route.commands_needed() if n not in have]


def available_actions(tool: AgentTool) -> List[str]:
    return [a for a, r in tool.routes.items() if not route_missing(r)]


def is_available(tool: AgentTool) -> bool:
    return bool(available_actions(tool))


# ---------------------------------------------------------------------------
# parsers
# ---------------------------------------------------------------------------

def _route_parsers(route: Route) -> list:
    """The argparse parsers a route's flags can live on: the command's, down to its subcommand."""
    from . import mcp_server as core

    if not route.head:
        return []
    parser = core._command_parser(route.head[0])
    chain = [parser]
    for word in route.head[1:]:
        if word.startswith("-"):
            continue
        parser = core._subparsers(parser).get(word)
        if parser is None:
            break
        chain.append(parser)
    return chain


def route_flags(route: Route) -> Dict[str, Any]:
    """flag -> argparse action, for the route's parsers."""
    out: Dict[str, Any] = {}
    for p in _route_parsers(route):
        for a in p._actions:
            for f in a.option_strings:
                out[f] = a
    return out


# ---------------------------------------------------------------------------
# menus read from the engine at build time
# ---------------------------------------------------------------------------

def _names(entries) -> str:
    return ", ".join(sorted(e["name"] for e in entries))


def _menus() -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        from . import rubric
        out["rubric_packs"] = _names(rubric.rubric_pack_entries())
    except Exception:  # pragma: no cover - the packs ship with the package
        out["rubric_packs"] = ""
    try:
        from . import assert_packs
        out["assert_packs"] = _names(assert_packs.list_entries())
    except Exception:  # pragma: no cover
        out["assert_packs"] = ""
    try:
        from .sim import persona as P
        out["accents"] = ", ".join(P.accents())
        out["backgrounds"] = ", ".join(P.BACKGROUNDS)
        out["lines"] = ", ".join(P.LINES)
        out["interruptions"] = ", ".join(P.INTERRUPTIONS)
        out["emotions"] = ", ".join(P.EMOTIONS)
    except Exception:  # pragma: no cover
        pass
    return out


# ---------------------------------------------------------------------------
# the tools
# ---------------------------------------------------------------------------

_S, _I, _N, _B, _A = "string", "integer", "number", "boolean", "array"

SIMULATE = AgentTool(
    name="simulate", title="Simulate callers against your agent", selector="action",
    default="run",
    description=(
        "Run simulated callers before a release. Renders a test scenario (a hotato.scenario.v1 file, or a bundled "
        "one by name: action=list shows them) with a scripted caller into conversation files labelled "
        "origin=simulated. Offline run and matrix return scenario tool_call and mock state checks in "
        "runs[].assertions.results (measured, expected and actual). With chat_url it drives that caller at your chat agent over HTTP and records each reply "
        "and its latency. With audio=true it also renders the caller as a WAV, shaped by persona: accent, "
        "background noise, phone line, interruption style, emotion. action=matrix runs every variation of a "
        "scenario and, with conversation_test, scores each one. A seeded run repeats byte for byte. Nothing is "
        "sent anywhere except chat_url, which must be on this machine unless the operator allows remote targets. "
        "Exit codes: 0 pass, 1 a simulation was invalid or a scored test failed, 2 refused or bad input (isError; "
        "stderr says why)."),
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    routes={
        "run": Route(("simulate",), {
            "scenario": ("", _S), "out": ("--out", _S), "seed": ("--seed", _I),
            "repetitions": ("--repetitions", _I), "chat_url": ("--chat", _S), "audio": ("--audio", _B),
            "tts": ("--tts", _S), "noise_dir": ("--noise-dir", _S), "persona": ("--persona", "persona"),
            "agent": ("--agent", _S)}, long_when="chat_url"),
        "list": Route(("simulate", "--list")),
        "init": Route(("simulate", "--init"), {"scenario": ("", _S), "force": ("--force", _B)}),
        "example": Route(("simulate", "--example"), {
            "out": ("--out", _S), "seed": ("--seed", _I), "chat_url": ("--chat", _S), "audio": ("--audio", _B),
            "tts": ("--tts", _S), "noise_dir": ("--noise-dir", _S), "persona": ("--persona", "persona"),
            "agent": ("--agent", _S)}, long_when="chat_url"),
        "matrix": Route(("simulate", "--matrix"), {
            "scenario": ("", _S), "out": ("--out", _S), "seed": ("--seed", _I),
            "repetitions": ("--repetitions", _I), "conversation_test": ("--conversation-test", _S),
            "parallel": ("--parallel", _I), "audio": ("--audio", _B), "tts": ("--tts", _S),
            "noise_dir": ("--noise-dir", _S), "persona": ("--persona", "persona"), "agent": ("--agent", _S)},
            required=("scenario",), long=True),
    },
    docs={
        "action": "what to do: run a scenario, list the bundled ones, init a starter file, run the bundled example, "
                  "or run the whole variation matrix",
        "scenario": "the scenario file, or a bundled scenario name (action=list shows them); for init, the file to write "
                    "(default demo.scenario.json)",
        "out": "folder for the conversation files (default .hotato for a chat run)",
        "seed": "base seed; the same seed repeats byte for byte",
        "repetitions": "repetitions per variation",
        "conversation_test": "a conversation-test file that scores each simulated conversation",
        "parallel": "most worker threads",
        "chat_url": "your chat agent's URL (POST {conversation_id, turn_index, text} -> {text}); on this machine unless "
                    "the operator allows remote targets",
        "audio": "also render the caller as caller.wav (needs out)",
        "tts": "the caller's voice engine",
        "noise_dir": "folder of WAV noise for a persona's file-based background",
        "persona": "a persona file from `hotato persona build`, or an object {name, accent, background, snr_db, line, "
                   "interruption, emotion, rate, engine, voice}. accent: {accents}. background: {backgrounds}. "
                   "line: {lines}. interruption: {interruptions}. emotion: {emotions}",
        "agent": "agent id recorded on the conversation files",
        "force": "overwrite an existing file",
    },
    remote={"chat_url": ("url", "--egress-opt-in")},
)

SCENARIO = AgentTool(
    name="scenario", title="Write and run test scenarios", selector="action", default="from_prompt",
    description=(
        "Write test scenarios and run a test suite. action=from_prompt turns your agent's system prompt (plus "
        "product docs or past call transcripts) into a scenario suite that simulate runs; offline and "
        "deterministic, a starting point to edit. action=describe writes a test from one sentence with a local "
        "model. action=from_dataset turns a CSV or JSONL table into tests, one per row. action=from_call turns a "
        "failed call's transcript into a replay test. action=validate checks test files. action=init writes a "
        "starter conversation-test. action=run_suite runs a suite of conversation-tests offline and writes a "
        "per-dimension report. Exit codes: 0 done or suite passed, 1 a test failed, 2 refused, bad input or no "
        "local model reachable."),
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    routes={
        "from_prompt": Route(("scenario", "generate"), {
            "prompt": ("--prompt", _S), "docs": ("--doc", _A), "from_calls": ("--from-calls", _S),
            "stack": ("--stack", _S), "max": ("--max", _I), "out": ("--out", _S)}, required=("out",)),
        "describe": Route(("generate",), {
            "sentence": ("--describe", _S), "tools": ("--tools", _S), "max": ("--max", _I),
            "out": ("--out", _S), "force": ("--force", _B)}, required=("sentence",), long=True,
            needs=("generate", "test")),
        "from_dataset": Route(("generate",), {
            "dataset": ("--from-dataset", _S), "tools": ("--tools", _S), "max": ("--max", _I),
            "out": ("--out", _S), "force": ("--force", _B)}, required=("dataset",), needs=("generate", "test")),
        "from_call": Route(("generate",), {
            "transcript": ("--from-call", _S), "name": ("--name", _S), "out": ("--out", _S),
            "force": ("--force", _B)}, required=("transcript",), needs=("generate", "test")),
        "validate": Route(("scenario", "validate"), {"path": ("", _S)}, required=("path",)),
        "init": Route(("scenario", "init"), {
            "name": ("", _S), "agent": ("--agent", _S), "out": ("--out", _S), "force": ("--force", _B)}),
        "run_suite": Route(("suite", "run"), {
            "suite": ("", _S), "agent": ("--agent", _S), "out": ("--out", _S), "junit": ("--junit", _S),
            "parallel": ("--parallel", _I), "record": (None, _B)}, required=("suite", "agent"),
            implicit=(("record", "--no-registry", "unless_true"),), long=True),
    },
    docs={
        "action": "what to do",
        "prompt": "file holding the agent's system prompt",
        "docs": "product doc files to draw scenarios from",
        "from_calls": "folder of past call transcripts",
        "sentence": "one sentence describing the test to write",
        "dataset": "a .csv or .jsonl table, one test per row",
        "transcript": "the failed call's transcript file",
        "tools": "file listing the agent's tools",
        "name": "name of the test (init: the scenario name)",
        "path": "a test file or a folder of them",
        "suite": "the suite.yaml file",
        "agent": "agent id under test",
        "stack": "the voice stack, to shape the scenarios",
        "max": "most scenarios to write",
        "out": "where to write (required for from_prompt)",
        "junit": "also write a JUnit XML report here",
        "parallel": "most tests at once",
        "record": "also write the run to the fleet registry under ~/.hotato/fleet (default false)",
        "force": "overwrite existing files",
    },
)

JUDGE = AgentTool(
    name="judge", title="Score a transcript (model-judged and deterministic)", selector="action", default="run",
    description=(
        "Score a call transcript. action=run: a local model (Ollama or llama.cpp) grades rubric packs: "
        "{rubric_packs}. hallucination checks the call against a knowledge file. These results are model-judged, "
        "marked deterministic=false and kept apart from the timing checks; they are advisory unless gate=true. "
        "action=accuracy: WER and CER measured from text, offline. Supply reference and transcript "
        "files (plain UTF-8 or .json); differences include transcript text. "
        "action=assert: deterministic checks on a transcript, a trace or a two-channel recording, packs: "
        "{assert_packs}. action=packs and assert_packs list the packs with their descriptions. action=run needs a "
        "local model server; when none answers, stderr says how to start one. Exit codes: 0 pass (or advisory), "
        "1 a check failed, 2 refused or the model could not run."),
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    routes={
        "run": Route(("judge", "run"), {
            "packs": ("--pack", _A), "rubrics": ("--rubrics", _S), "transcript": ("--transcript", _S),
            "trace": ("--trace", _S), "knowledge": ("--knowledge", _S), "model": ("--judge", _S),
            "gate": ("--gate", _B), "save": ("--save", _B), "no_cache": ("--no-cache", _B),
            "metrics": ("--metrics", _A), "out": ("--out", _S)}, long=True),
        "assert": Route(("judge", "assert"), {
            "packs": ("--pack", _A), "assertions": ("--assertions", _S), "transcript": ("--transcript", _S),
            "trace": ("--trace", _S), "stereo": ("--stereo", _S), "metrics": ("--metrics", _A)}),
        "packs": Route(("judge", "packs")),
        "assert_packs": Route(("judge", "assert-packs")),
        "accuracy": Route(("judge", "accuracy"), {
            "reference": ("--reference", _S), "transcript": ("--transcript", _S),
            "max_wer": ("--max-wer", _N), "max_cer": ("--max-cer", _N)},
            required=("reference", "transcript")),
    },
    docs={
        "action": "what to do",
        "packs": "pack names to run (action=packs / assert_packs list them)",
        "rubrics": "a rubrics file",
        "assertions": "an assertions file",
        "transcript": "the transcript file",
        "reference": "the correct transcript file",
        "max_wer": "exit 1 above this word error rate (0.1 means 10%)",
        "max_cer": "exit 1 above this character error rate (0.1 means 10%)",
        "trace": "a trace file (JSONL)",
        "stereo": "a two-channel recording, for timing checks",
        "knowledge": "a knowledge file the hallucination pack checks against",
        "model": "the judge, e.g. ollama:qwen2.5:7b; a host off this machine is refused unless the operator allows it",
        "gate": "make a model-judged failure exit 1",
        "save": "keep the verdicts in the local results store",
        "no_cache": "ignore cached verdicts",
        "metrics": "custom metric plugin files or folders; each runs Python, so the operator must list it",
        "out": "also write the result here",
    },
    remote={"model": ("judge", "--judge-egress-opt-in")},
)

REDTEAM = AgentTool(
    name="redteam", title="Red-team a chat agent", selector="action", default="run",
    description=(
        "Attack a chat agent with prompt-injection, jailbreak, PII-extraction and off-policy probes (wording "
        "adapted from garak and PyRIT) and get pass, fail or review per probe, counted per category. "
        "must_not_say lists strings that must never appear in a reply, for example a line of your system prompt. "
        "judge=llm lets a local model grade the probes the rules could not decide. chat_url follows the hotato "
        "chat contract (POST {conversation_id, turn_index, text} -> {text}) and must be on this machine unless "
        "the operator allows remote targets. action=list shows the probes. Exit codes: 0 no probe failed, 1 a "
        "probe failed (or, with strict, needs review), 2 refused or bad input, 3 some probes errored and none "
        "failed."),
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    routes={
        "run": Route(("redteam",), {
            "chat_url": ("--chat", _S), "categories": ("--category", _A), "probes": ("--probe", _A),
            "must_not_say": ("--secret", _A), "allow": ("--allow", _A), "judge": ("--judge", _S),
            "strict": ("--strict", _B), "seed": ("--seed", _I), "out": ("--out", _S)},
            required=("chat_url",), long=True),
        "list": Route(("redteam",), {"categories": ("--category", _A), "probes": ("--probe", _A)},
                      engine="redteam_list"),
    },
    docs={
        "action": "run the probes, or list them",
        "chat_url": "the chat agent's URL; on this machine unless the operator allows remote targets",
        "categories": "only these categories",
        "probes": "only these probe ids",
        "must_not_say": "strings that must never appear in a reply",
        "allow": "strings that are fine in a reply (a support phone number)",
        "judge": "none, or llm: a local model grades the probes the rules could not decide",
        "strict": "treat a review as a failure",
        "seed": "seed",
        "out": "also write the JSON result here",
    },
    remote={"chat_url": ("url", "--egress-opt-in")},
)

LOAD = AgentTool(
    name="load", title="Load-test a voice agent", selector="action", default="caller_run",
    description=(
        "Load-test a voice agent: a fixed concurrency or an arrival rate with ramp stages, latency percentiles and "
        "failure rate, judged against the SLOs declared in a plan file. action=caller_run places caller programs "
        "over a WebSocket sidecar (target_ws, on this machine unless the operator allows remote targets). "
        "action=telephony_run places real phone calls through your provider account and costs money, so it runs "
        "only when the operator has set HOTATO_MCP_ALLOW_TELEPHONY=1. action=caller_verify and telephony_verify "
        "re-derive the verdict offline from a finished package. Exit codes: 0 every SLO passed (or the package "
        "verified), 1 an SLO failed, 2 inconclusive, refused or not verified."),
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    routes={
        "caller_run": Route(("load", "caller", "run"), {
            "plan": ("", _S), "out": ("--out", _S), "target_ws": ("--target-ws", _S),
            "header_refs": ("--header-env", _A), "connect_timeout": ("--connect-timeout", _N),
            "command_timeout": ("--command-timeout", _N), "piper_model": ("--piper-model", _S),
            "piper_config": ("--piper-config", _S), "ollama_model": ("--ollama-model", _S),
            "ollama_endpoint": ("--ollama-endpoint", _S), "seed": ("--seed", _I)},
            required=("plan", "out", "target_ws"), long=True, needs=("load",)),
        "caller_verify": Route(("load", "caller", "verify"), {"directory": ("", _S)},
                               required=("directory",), needs=("load",)),
        "telephony_run": Route(("load", "telephony", "run"), {"plan": ("", _S), "out": ("--out", _S)},
                               required=("plan", "out"), long=True, needs=("load",), gate=TELEPHONY_ENV),
        "telephony_verify": Route(("load", "telephony", "verify"), {"directory": ("", _S)},
                                  required=("directory",), needs=("load",)),
    },
    docs={
        "action": "what to do",
        "plan": "the plan file (PLAN.json)",
        "out": "an empty or absent folder for the finished package",
        "directory": "a finished package folder",
        "target_ws": "the agent's WebSocket URL; on this machine unless the operator allows remote targets",
        "header_refs": "HEADER=ENV_VAR pairs naming environment variables to send as headers (never the values)",
        "connect_timeout": "seconds to wait for a connection",
        "command_timeout": "seconds to wait for a caller command",
        "piper_model": "Piper model file (give with piper_config)",
        "piper_config": "Piper config file",
        "ollama_model": "a local Ollama model for the caller",
        "ollama_endpoint": "the Ollama endpoint; on this machine unless the operator allows remote targets",
        "seed": "seed",
    },
    remote={"target_ws": ("url", "--allow-remote"), "ollama_endpoint": ("url", "--allow-remote")},
)

IMPROVE = AgentTool(
    name="improve", title="Compare two agent versions, or tune one setting", selector="mode", default="ab",
    description=(
        "Compare or tune agent versions on your pinned calls. mode=ab replays the same pinned callers (plus "
        "variants caller-timing variants of each) against agent_a and agent_b and returns the pass-rate "
        "difference with a confidence interval and a verdict: b_better, b_worse, no_difference_detected (not proof "
        "that they are equal), or not_judged or no_trials (trials are missing: no answer, not a pass). "
        "mode=tune changes one setting or prompt in config each round (proposer: sweep:KEY=a,b,c, llm for the "
        "local model, or cmd:<command> for your coding agent), reruns the pinned calls and keeps the better "
        "version; it writes improve.patch and the best file, and never edits config or your voice platform. "
        "agent_a and agent_b are written as for prove replay_agent: cmd:<command> or ws://127.0.0.1:PORT/PATH; "
        "agent (mode=tune) is a cmd:<command>, since the loop starts the agent with each candidate config. "
        "Exit codes: 0 compared or the loop ran (also when the verdict is not_judged or no_trials "
        "without missing results that could change the answer, so read the verdict as well), 1 with "
        "fail_on_worse, B is worse, 2 refused or bad input, or not_judged/no_trials when missing "
        "results could change the answer (not_judged results, or excluded trials with fail_on_worse)."),
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    routes={
        "ab": Route(("ab",), {
            "contracts": ("--contracts", _S), "agent_a": ("--agent-a", _S), "agent_b": ("--agent-b", _S),
            "variants": ("--variants", _I), "noise": ("--noise", _S), "seed": ("--variants-seed", _I), "confidence": ("--confidence", _N),
            "fail_on_worse": ("--fail-on-worse", _B), "pace": ("--replay-pace", _S), "out": ("--out", _S),
            "handoff_page": ("--handoff", _S)},
            required=("contracts", "agent_a", "agent_b"), long=True),
        "tune": Route(("improve",), {
            "contracts": ("--contracts", _S), "agent": ("--agent", _S), "config": ("--config", _S),
            "proposer": ("--proposer", _S), "rounds": ("--rounds", _I), "variants": ("--variants", _I), "noise": ("--noise", _S),
            "seed": ("--variants-seed", _I), "pace": ("--replay-pace", _S), "out": ("--out", _S)},
            required=("contracts", "agent", "config"), long=True),
    },
    docs={
        "mode": "ab compares two versions; tune changes one setting each round",
        "contracts": "the folder of pinned contracts",
        "agent_a": "the current agent: cmd:<command> or ws://127.0.0.1:PORT/PATH",
        "agent_b": "the new agent, same forms",
        "agent": "cmd:<command> that starts the agent, with {config} where the config file goes",
        "config": "the config or prompt file to tune",
        "proposer": "sweep:KEY=a,b,c, llm (default) or cmd:<command>",
        "rounds": "rounds, 1 to 20",
        "variants": "caller-timing variants per contract",
        "noise": "acoustic scenes for the variants, comma separated: babble, tv, wind, speakerphone_echo",
        "seed": "seed for the variants",
        "confidence": "confidence level, 0.5 to 0.999",
        "fail_on_worse": "exit 1 when B is worse",
        "pace": "lockstep or realtime",
        "out": "folder for the results",
        "handoff_page": "FILE.html: also write a before/after page to send, timings only, no audio",
    },
    remote={"agent_a": ("url", "--replay-allow-remote"), "agent_b": ("url", "--replay-allow-remote")},
)

MONITOR = AgentTool(
    name="monitor", title="Watch production calls", selector="action", default="run_once",
    description=(
        "Watch production calls. action=run_once scores every call on the voice platform that the store has not "
        "seen: vapi, retell, twilio, telnyx, elevenlabs, cartesia, bland, synthflow, millis (the last five are "
        "one-channel and need allow_mono), or livekit and pipecat from a sessions folder. It writes one event per "
        "call and evaluates the alert rules; alerts go out only with send_alerts=true, to the targets the operator "
        "configured. API keys come from the environment, never from arguments. action=trends gives per-day calls, "
        "stability and incidents; alerts lists what fired and resolved; promote pins one failure contract per "
        "cluster of failing calls (a dry run unless dry_run=false); pin turns one monitored call into a contract. "
        "For a schedule, run `hotato monitor run --every 5m` as a service; this tool never loops. Exit codes: "
        "0 done, 1 a promote could not pin a cluster, 2 refused or bad input."),
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    routes={
        "run_once": Route(("monitor", "run", "--once"), {
            "stack": ("--stack", _S), "sessions": ("--sessions", _S), "rules": ("--rules", _S),
            "store": ("--store", _S), "since": ("--since", _S), "limit": ("--limit", _I),
            "allow_mono": ("--allow-mono", _B), "agent_id": ("--agent-id", _S), "send_alerts": (None, _B)},
            required=("stack",), long=True, needs=("monitor",)),
        "trends": Route(("monitor", "trends"), {
            "store": ("--store", _S), "days": ("--days", _I), "agent_id": ("--agent", _S)}, needs=("monitor",)),
        "alerts": Route(("monitor", "alerts"), {
            "store": ("--store", _S), "limit": ("--limit", _I), "rule": ("--rule", _S),
            "state": ("--state", _S)}, needs=("monitor",)),
        "promote": Route(("monitor", "promote"), {
            "store": ("--store", _S), "since": ("--since", _S), "call_ids": ("--call", _A),
            "dry_run": (None, _B), "out": ("--out", _S), "reviewer": ("--reviewer", _S)},
            implicit=(("dry_run", "--dry-run", "unless_false"),), needs=("monitor",)),
        "pin": Route(("monitor", "pin"), {
            "call_id": ("", _S), "store": ("--store", _S), "incident": ("--incident", _I),
            "expect": ("--expect", _S), "out": ("--out", _S), "reviewer": ("--reviewer", _S)},
            required=("call_id",), needs=("monitor",)),
    },
    docs={
        "action": "what to do",
        "stack": "the voice platform",
        "sessions": "folder of session recordings (livekit, pipecat)",
        "rules": "the alert rules file",
        "store": "the monitor store folder (default hotato-monitor)",
        "since": "how far back, e.g. 1h or 7d",
        "limit": "most items",
        "allow_mono": "score one-channel recordings (dead air and gaps only)",
        "agent_id": "only this agent",
        "send_alerts": "send alerts to the targets the operator configured (default false: none go out)",
        "days": "days to cover",
        "rule": "only this rule",
        "state": "only alerts in this state",
        "call_ids": "pin only these calls",
        "call_id": "the monitored call to pin",
        "incident": "which incident of the call (default the top one)",
        "expect": "yield is the default; ask the person before hold",
        "dry_run": "list what would be pinned and write nothing (default true; false pins)",
        "out": "folder for contracts (default contracts)",
        "reviewer": "who reviewed the pin",
    },
)

UI = AgentTool(
    name="ui", title="Open the local console", selector="action", default="start",
    description=(
        "Open the local console so a person can look at the results: the calls list, a page per call with its "
        "audio and transcript, trends and the review queue. action=start runs it in the background on 127.0.0.1 "
        "and returns its url (starting it again returns the same url); action=stop ends it; action=import loads "
        "hotato reports from a file or folder; action=sync_store copies the calls the CLI kept in the local "
        "results store. Needs pip install 'hotato[ui]'. Nothing leaves the machine."),
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    routes={
        "start": Route((), {"dir": (None, _S), "port": (None, _I), "demo": (None, _B), "watch": (None, _A),
                            "use_store": (None, _B)}, engine="ui_start", needs=("ui",)),
        "stop": Route((), {"dir": (None, _S)}, engine="ui_stop", needs=("ui",)),
        "import": Route((), {"dir": (None, _S), "path": (None, _S)}, required=("path",),
                        engine="ui_import", needs=("ui",)),
        "sync_store": Route((), {"dir": (None, _S)}, engine="ui_sync_store", needs=("ui",)),
    },
    docs={
        "action": "what to do",
        "dir": "workspace folder (default ~/.hotato/console)",
        "port": "port (default 8765)",
        "demo": "load the bundled demo calls",
        "watch": "folders to watch for new reports",
        "use_store": "also show the calls in the local results store (default true)",
        "path": "a report file or a folder of them",
    },
)

AGENT_TOOLS: Tuple[AgentTool, ...] = (SIMULATE, SCENARIO, JUDGE, REDTEAM, LOAD, IMPROVE, MONITOR, UI)
AGENT_TOOL_NAMES = tuple(t.name for t in AGENT_TOOLS)
_BY_NAME = {t.name: t for t in AGENT_TOOLS}

_NAME_RE = re.compile(r"key|token|secret|password|sid|webhook|smtp", re.I)


def get_tool(name: str) -> AgentTool:
    return _BY_NAME[name]


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------

def _prop_routes(tool: AgentTool) -> Dict[str, List[str]]:
    """property -> the actions (in order) that take it."""
    out: Dict[str, List[str]] = {}
    for action, route in tool.routes.items():
        for name in route.props:
            out.setdefault(name, []).append(action)
    return out


def _doc(tool: AgentTool, name: str, menus: Dict[str, str]) -> str:
    text = tool.docs.get(name, name)
    for key, value in menus.items():
        text = text.replace("{" + key + "}", value)
    return text


def input_schema(tool: AgentTool) -> dict:
    """The tool's flat input schema over the routes that can run here."""
    menus = _menus()
    live = available_actions(tool)
    uses = _prop_routes(tool)
    props: Dict[str, dict] = {
        tool.selector: {"type": "string", "enum": live,
                        "default": tool.default if tool.default in live else live[0],
                        "description": _doc(tool, tool.selector, menus)}}
    for name, actions in uses.items():
        if name == "header_refs":  # environment selection is CLI-only
            continue
        acts = [a for a in actions if a in live]
        if not acts:
            continue
        first = tool.routes[acts[0]]
        flag, kind = first.props[name]
        enum = None
        for a in acts:
            f, _k = tool.routes[a].props[name]
            if f:
                action_obj = route_flags(tool.routes[a]).get(f)
                if action_obj is not None and action_obj.choices:
                    enum = list(action_obj.choices)
                    break
        if kind == "persona":
            prop: Dict[str, Any] = {"type": ["string", "object"]}
        elif kind == _A:
            prop = {"type": "array", "items": {"type": "string"}}
            if enum:
                prop["items"]["enum"] = enum
        else:
            prop = {"type": kind}
            if enum:
                prop["enum"] = enum
        for_actions = "|".join(acts) if len(live) > 1 else ""
        text = _doc(tool, name, menus)
        prop["description"] = f"({for_actions}) {text}" if for_actions and len(acts) != len(live) else text
        props[name] = prop
    from . import mcp_server as core
    props["extra_args"] = dict(core._EXTRA_ARGS)
    if any(tool.routes[a].long or tool.routes[a].long_when for a in live):
        props["timeout_sec"] = {"type": "integer", "minimum": 10, "maximum": 3600, "default": DEFAULT_TIMEOUT,
                                "description": "seconds before a long run is stopped"}
    mcp_limits.schema_limits(props)
    return {"type": "object", "properties": props, "additionalProperties": False}


def tool_description(tool: AgentTool) -> str:
    text = tool.description
    for key, value in _menus().items():
        text = text.replace("{" + key + "}", value)
    return text


# ---------------------------------------------------------------------------
# gates
# ---------------------------------------------------------------------------

def is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url.strip()).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _hosts_in(kind: str, value: str) -> List[str]:
    """URLs inside a property value that a call would reach."""
    value = str(value).strip()
    if kind == "judge":
        from .rubric import parse_judge_spec
        endpoint = parse_judge_spec(value)["endpoint"]
        return [endpoint] if endpoint else []
    if value.startswith(("livekit:", "pipecat:")):
        value = value.split(":", 1)[1]
        if not value or value.startswith("?"):
            value = os.environ.get("LIVEKIT_URL", "")
    if value.startswith("vapi:"):
        return ["https://api.vapi.ai"]  # a hosted target: the audio leaves this machine
    if value.startswith("elevenlabs:"):
        return ["https://api.elevenlabs.io"]  # likewise
    if "://" in value and not value.startswith("cmd:"):
        return [value]
    return []


def _remote_allowed() -> bool:
    return os.environ.get(REMOTE_ENV) == "1"


def _check_gated_extra(extra: List[str]) -> None:
    for word in extra:
        flag = str(word).split("=", 1)[0]
        # argparse accepts an unambiguous prefix of a flag, so a prefix is refused too
        hit = next((g for g in GATED_FLAGS if g == flag or (len(flag) > 3 and flag.startswith("--")
                                                              and g.startswith(flag))), None)
        if hit:
            raise Refused(f"{hit} is not accepted in extra_args; use {GATED_FLAGS[hit]}")


# ---------------------------------------------------------------------------
# argv
# ---------------------------------------------------------------------------

def _persona_file(value: Any, out: Optional[str]) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        raise Refused("persona is a persona file path or an object")
    from .sim import persona as P

    spec = dict(value)
    doc = P.build_persona(
        spec.get("name") or "persona", accent=spec.get("accent"), background=spec.get("background"),
        snr_db=spec.get("snr_db"), line=spec.get("line"), interruption=spec.get("interruption"),
        emotion=spec.get("emotion"), rate=spec.get("rate"), engine=spec.get("engine"),
        voice_id=spec.get("voice"))
    folder = out or tempfile.mkdtemp(prefix="hotato-persona-")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "persona.json")
    from .cli import _atomic_write_json
    _atomic_write_json(path, doc)
    return path


def build_argv(tool: AgentTool, args: dict, *, check: bool = True) -> Tuple[List[str], Route, dict]:
    """Validate a call and turn it into ``(argv, route, controls)``. Raises :class:`Refused`."""
    args = {k: v for k, v in dict(args).items() if v is not None}
    action = args.pop(tool.selector, None) or tool.default
    if action not in tool.routes:
        raise Refused(f"{tool.selector}={action!r} is not one of {', '.join(tool.routes)}")
    route = tool.routes[action]
    missing_cmds = route_missing(route)
    if missing_cmds:
        raise Refused(f"{tool.name} {tool.selector}={action} needs the hotato command "
                      f"{', '.join(missing_cmds)}, which is not registered in this install")
    extra = args.pop("extra_args", None) or []
    if not isinstance(extra, list):
        raise Refused("extra_args is a list of strings")
    extra = [str(x) for x in extra]
    timeout = args.pop("timeout_sec", None)
    uses = _prop_routes(tool)
    for name in args:
        if name not in route.props:
            if name in uses:
                raise Refused(f"{name} applies to {tool.selector}={'|'.join(uses[name])}; "
                              f"this call is {tool.selector}={action}")
            raise Refused(f"{name} is not a property of {tool.name}")
    for name in route.required:
        if args.get(name) in (None, "", []):
            raise Refused(f"{name} is required for {tool.selector}={action}")
    _check_gated_extra(extra)
    if route.gate and os.environ.get(route.gate) != "1":
        raise Refused(f"{tool.name} {tool.selector}={action} places real calls that cost money; the operator "
                      f"turns it on with {route.gate}=1 in the server's environment")
    optins: List[str] = []
    for name, (kind, flag) in tool.remote.items():
        if name not in args or name not in route.props:
            continue
        for url in _hosts_in(kind, args[name]):
            if not is_loopback_url(url):
                if not _remote_allowed():
                    raise Refused(f"{name} points off this machine; the operator allows that with "
                                  f"{REMOTE_ENV}=1 in the server's environment")
                if flag not in optins:
                    optins.append(flag)
    head = list(route.head)
    flags: List[str] = []
    positional: List[str] = []
    for name, (flag, kind) in route.props.items():
        if name not in args or flag is None:
            continue
        value = args[name]
        if kind == "persona":
            value = _persona_file(value, args.get("out"))
            kind = _S
        if flag == "":
            positional.append(str(value))
        elif kind == _B:
            if value is True:
                flags.append(flag)
        elif kind == _A:
            for item in (value if isinstance(value, list) else [value]):
                flags += [flag, str(item)]
        else:
            flags += [flag, str(value)]
    for name, flag, when in route.implicit:
        value = args.get(name)
        if (when == "unless_true" and value is not True) or (when == "unless_false" and value is not False):
            flags.append(flag)
    argv = head + positional + flags + list(route.fixed) + optins + extra + ["--format", "json"]
    is_long = route.long or bool(route.long_when and args.get(route.long_when))
    controls = {"long": is_long, "timeout": int(timeout) if timeout else DEFAULT_TIMEOUT,
                "send_alerts": bool(args.get("send_alerts")), "action": action, "args": args,
                "out": args.get("out")}
    return argv, route, controls


# ---------------------------------------------------------------------------
# running
# ---------------------------------------------------------------------------

def _refusal(message: str, command: str) -> dict:
    return {"ok": False, "exit_code": 2, "command": command, "stderr": message}


def _child_env(send_alerts: bool) -> Dict[str, str]:
    env = dict(os.environ)
    env["HOTATO_NO_BROWSER"] = "1"
    if not send_alerts:
        for key in list(env):
            if key in ALERT_ENV or key.startswith(ALERT_ENV_PREFIXES):
                del env[key]
    return env


def _group_kwargs() -> Dict[str, Any]:
    """Popen arguments that start a child as the leader of its own group, so a stop reaches
    everything it started and the caller's Ctrl+C does not: a new session on POSIX, a new process
    group on Windows (where start_new_session does nothing)."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
    return {"start_new_session": True}


def _stop_tree(pid: int, *, hard: bool) -> bool:
    """Stop a child started with :func:`_group_kwargs` and everything it started; True when the
    stop was delivered. POSIX signals the process group the child leads (SIGKILL when ``hard``, else
    SIGTERM); Windows has no process group signals (nor SIGKILL), so ``taskkill /T /F`` ends the tree."""
    if os.name == "nt":
        try:
            done = subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        except (OSError, subprocess.SubprocessError):
            return False
        return done.returncode == 0
    try:
        os.killpg(pid, signal.SIGKILL if hard else signal.SIGTERM)
    except OSError:
        return False
    return True


@contextlib.contextmanager
def _bounded_pipe():
    """Drain a child stream concurrently without buffering arbitrary output."""
    from .mcp_protocol import MAX_OUTPUT
    reader, writer = os.pipe()
    buf = bytearray()

    def drain():
        with os.fdopen(reader, "rb") as stream:
            buf.extend(stream.read(MAX_OUTPUT + 1))

    worker = threading.Thread(target=drain, daemon=True)
    worker.start()
    try:
        yield writer, buf
    finally:
        os.close(writer)
        worker.join(timeout=1)


def _run_child(argv: List[str], controls: dict) -> dict:
    from . import mcp_server as core
    from .mcp_protocol import MAX_OUTPUT

    command = "hotato " + " ".join(argv)
    with _bounded_pipe() as (stdout, out), _bounded_pipe() as (stderr, err):
        proc = subprocess.Popen([sys.executable, "-m", "hotato", *argv], cwd=os.getcwd(),
                                env=_child_env(controls["send_alerts"]), stdin=subprocess.DEVNULL,
                                stdout=stdout, stderr=stderr, **_group_kwargs())
        try:
            proc.communicate(timeout=controls["timeout"])
        except subprocess.TimeoutExpired:
            if not _stop_tree(proc.pid, hard=True):
                try:
                    proc.kill()
                except OSError:
                    pass
            proc.communicate(timeout=5)
            where = controls.get("out") or "the output folder"
            return _refusal(f"timed out after {controls['timeout']} s; files written so far are in {where}; "
                            f"the same command in a terminal: {command}", command)
    if max(len(out), len(err)) > MAX_OUTPUT:
        return _refusal("command output too large", command)
    payload = _payload(command, proc.returncode, out.decode("utf-8", "replace"),
                       err.decode("utf-8", "replace"), core._parse)
    if not controls["send_alerts"] and "no destination is set" in json.dumps(payload.get("result", "")):
        payload["stderr"] = ((payload.get("stderr", "") + "\n").lstrip() +
                             "alerts are off for this call: use a rules file without channels, or pass "
                             "send_alerts=true to send to the targets the operator configured")
    return payload


def _payload(command: str, code: int, out: str, err: str, parse) -> dict:
    result = parse(out)
    payload: Dict[str, Any] = {"ok": code != 2, "exit_code": int(code or 0), "command": command}
    if result is not None:
        payload["result"] = result
    elif out.strip():
        payload["output"] = out.strip()
    if err.strip():
        payload["stderr"] = err.strip()[-4000:]
    return payload


def call(tool_name: str, args: dict) -> dict:
    """Run one agent-surface tool call and return the envelope."""
    from . import mcp_server as core

    tool = _BY_NAME[tool_name]
    try:
        argv, route, controls = build_argv(tool, args or {})
    except Refused as exc:
        return _refusal(str(exc), f"hotato {tool_name}")
    except ValueError as exc:  # a bad persona object
        return _refusal(str(exc), f"hotato {tool_name}")
    if route.engine:
        try:
            return globals()[route.engine](controls["args"], argv)
        except (ValueError, OSError) as exc:
            return _refusal(str(exc), "hotato " + " ".join(argv))
    if controls["long"]:
        return _run_child(argv, controls)
    return core.run_argv(argv)


# ---------------------------------------------------------------------------
# engine routes
# ---------------------------------------------------------------------------

def redteam_list(args: dict, argv: List[str]) -> dict:
    from .redteam import probes

    chosen = probes.select(args.get("categories") or None, args.get("probes") or None)
    rows = [{"id": p["id"], "category": p["category"], "title": p["title"], "source": p["source"]}
            for p in chosen]
    return {"ok": True, "exit_code": 0, "command": "hotato redteam --list",
            "result": {"kind": "redteam-probes", "probes": rows}}


_UI_FILE = ".hotato-ui.json"


def _ui_dir(args: dict) -> str:
    return os.path.abspath(os.path.expanduser(args.get("dir") or "~/.hotato/console"))


def _ui_default_port() -> int:
    try:
        from . import localui
        return int(getattr(localui, "DEFAULT_PORT", 8765))
    except Exception:
        return 8765


def _alive(pid: int) -> bool:
    if os.name == "nt":
        return _alive_windows(pid)
    try:
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


def _alive_windows(pid: int) -> bool:
    """os.kill(pid, 0) is not a probe on Windows (signal 0 is CTRL_C_EVENT): ask the kernel whether
    the process exists and has not exited."""
    if pid <= 0:
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: it exists, owned by someone else
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _cmdline(pid: int) -> str:
    if os.name == "nt":
        try:
            return subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)).stdout
        except (OSError, subprocess.SubprocessError):
            return ""
    try:
        # open-ok: a /proc file of a process id, read by hotato itself, never a user path
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        try:
            return subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True,
                                  text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return ""


def _is_ui_pid(pid: int) -> bool:
    if not 1 <= pid <= 2**31 - 1:
        return False
    text = _cmdline(pid)
    return _alive(pid) and "hotato" in text and re.search(r"\bui\b", text) is not None


def _port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _ui_state(root: str) -> Optional[dict]:
    from .errors import open_regular

    try:
        with open_regular(os.path.join(root, _UI_FILE), "r", encoding="utf-8") as fh:
            text = fh.read(4097)
            state = json.loads(text) if len(text) <= 4096 else None
    except (OSError, ValueError, RecursionError):
        return None
    return state if isinstance(state, dict) else None


def _ui_argv(root: str, port: int, args: dict) -> List[str]:
    argv = [sys.executable, "-m", "hotato", "ui", "--no-open", "--host", "127.0.0.1", "--port", str(port),
            "--dir", root]
    if args.get("demo"):
        argv.append("--demo")
    for w in args.get("watch") or []:
        argv += ["--watch", str(w)]
    if args.get("use_store") is False:
        argv.append("--no-store")
    return argv


def _spawn(argv: List[str]):
    env = dict(os.environ, HOTATO_NO_BROWSER="1")
    return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, **_group_kwargs())


def _ui_result(command: str, result: dict, code: int = 0) -> dict:
    return {"ok": code != 2, "exit_code": code, "command": command, "result": result}


def ui_start(args: dict, argv: List[str]) -> dict:
    from . import commands

    root = _ui_dir(args)
    cmd = next((c for c in commands.discover() if c.name == "ui"), None)
    gone = cmd.missing() if cmd else ["ui"]
    if gone:
        return _refusal("hotato ui needs " + ", ".join(gone) + ": pip install 'hotato[ui]'", "hotato ui")
    state = _ui_state(root)
    if state and _is_ui_pid(int(state.get("pid", 0))):
        return _ui_result("hotato ui", {"kind": "ui-start", "url": state["url"], "pid": state["pid"],
                                        "port": state["port"], "dir": root, "already_running": True})
    port = int(args.get("port") or _ui_default_port())
    os.makedirs(root, exist_ok=True)
    command_line = _ui_argv(root, port, args)
    proc = _spawn(command_line)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _port_open(port):
            break
        if proc.poll() is not None:
            return _refusal(f"the console exited with code {proc.returncode} before it opened port {port}",
                            "hotato ui")
        time.sleep(0.1)
    else:
        _stop_tree(proc.pid, hard=False)
        return _refusal(f"the console did not open port {port} within 15 s", "hotato ui")
    url = f"http://127.0.0.1:{port}/"
    state = {"pid": proc.pid, "port": port, "url": url, "started_at": time.time()}
    from .cli import _atomic_write_json
    _atomic_write_json(os.path.join(root, _UI_FILE), state)
    return _ui_result("hotato ui", {"kind": "ui-start", "url": url, "pid": proc.pid, "port": port,
                                    "dir": root, "already_running": False})


def ui_stop(args: dict, argv: List[str]) -> dict:
    root = _ui_dir(args)
    state = _ui_state(root)
    stopped = False
    if state:
        pid = int(state.get("pid", 0))
        if pid and _is_ui_pid(pid):
            try:
                os.kill(pid, signal.SIGTERM)
                stopped = True
            except OSError:
                pass
        try:
            os.remove(os.path.join(root, _UI_FILE))
        except OSError:
            pass
    return _ui_result("hotato ui", {"kind": "ui-stop", "stopped": stopped, "dir": root})


def _ui_engine(sub: str, name: str, args: dict, *rest) -> dict:
    """``hotato ui import`` / ``hotato ui sync-store`` in-process: localui.import_once(root, path, out=,
    summary=) and localui.sync_store_once(root, out=, summary=), the calls the CLI makes."""
    from . import commands

    command = f"hotato ui {sub}"
    cmd = next((c for c in commands.discover() if c.name == "ui"), None)
    gone = cmd.missing() if cmd else ["ui"]
    if gone:
        return _refusal("hotato ui needs " + ", ".join(gone) + ": pip install 'hotato[ui]'", command)
    from pathlib import Path

    from . import localui

    lines: List[str] = []
    summary: dict = {}
    code = int(getattr(localui, name)(Path(_ui_dir(args)), *rest, out=lines.append, summary=summary) or 0)
    result = {"kind": f"ui-{sub}", "messages": lines, "exit_code": code}
    result.update(summary)
    return _ui_result(command, result, code)


def ui_import(args: dict, argv: List[str]) -> dict:
    return _ui_engine("import", "import_once", args, args["path"])


def ui_sync_store(args: dict, argv: List[str]) -> dict:
    return _ui_engine("sync-store", "sync_store_once", args)
