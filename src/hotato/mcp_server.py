"""hotato-mcp: hotato's commands as MCP tools, over stdio.

Run it with no install step:

    uvx --from hotato hotato-mcp

or, with hotato installed, ``hotato-mcp`` (``python -m hotato.mcp_server``).

One tool per job: ``check``, ``scan``, ``pin``, ``prove`` and ``init`` (the
core loop), then ``simulate``, ``scenario``, ``judge``, ``redteam``, ``load``,
``improve``, ``monitor`` and ``ui`` (:mod:`hotato.mcp_tools`), each advertised
only when its command is registered. Registered calls go through
``mcp_limits`` before reaching the CLI, child process or engine. Provider
pulls, configured services and explicitly approved targets can use the network.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

from . import __version__, mcp_limits, mcp_tools
from .mcp_protocol import MAX_OUTPUT, Server

CORE_TOOL_NAMES = ("check", "scan", "pin", "prove", "init")
#: every tool the server can advertise, in the order of the job
TOOL_NAMES = CORE_TOOL_NAMES + mcp_tools.AGENT_TOOL_NAMES

_EXITS = ("Exit codes: 0 pass, 1 a failure was found (a result, not a tool error), "
          "2 refused or bad input (isError; the stderr field says why).")
#: ``check`` and ``scan`` list findings: without a gate option they exit 0 on any.
_FINDING_EXITS = (
    "Exit codes: 0 means the check ran, NOT that the call is fine: read `incidents`. "
    "A recording that was refused (`counts.refused`) or not judged (`signal_check.judged` "
    "false; for a folder `calls[].judged` false) is unknown, not clean. 1 with %s, 2 refused "
    "or bad input (isError; the stderr field says why).")
#: ``pin`` and ``init`` write files.
_DONE_EXITS = _EXITS.replace("0 pass", "0 done, which says nothing about the agent")

#: tool -> (description, {property: (flag, json type, description)}).
#: A flag of "" is the command's positional argument. Enums come from the
#: CLI's own parser, so they cannot drift from it.
_SPECS: Dict[str, Tuple[str, Dict[str, Tuple[str, str, str]]]] = {
    "check": (
        "Find where a voice agent talked over or cut off the caller in one call "
        "recording (or a folder summary). Returns the incidents "
        "(barge-in, talk-over, dead air, slow reply) with timestamps and measured "
        "seconds, the autopsy id `id` that `pin` takes, and an empty `report_path` (location withheld). Writes a "
        "self-contained HTML report. By default the output is the audio-free "
        "handoff file (no audio, file name, local path or transcript; it still "
        "holds a recording fingerprint and any call id); include_audio=true "
        "writes a report that contains the call audio, labelled and not for "
        "sharing. Start with demo=true to see a finding on a "
        "bundled call. Needs a two-channel recording (caller on one channel, "
        "agent on the other) for talk-over; mono gets dead air and gaps only. "
        "With platform set, a possible channel swap delays setting advice "
        "until you confirm caller_channel. " + _FINDING_EXITS % "fail_on, or when a moment named with --onset fails",
        {
            "recording": ("", "string", "path to a call recording (WAV; FLAC, MP3 and "
                          "others through ffmpeg) or a folder of them"),
            "demo": ("--demo", "boolean", "check the call bundled with hotato instead"),
            "platform": ("--platform", "string", "name the setting to check on this "
                         "voice platform for each incident"),
            "fail_on": ("--fail-on", "string", "exit 1 when an incident is at or above "
                        "this level"),
            "caller_channel": ("--caller-channel", "string", "channel the caller is on "
                               "(default left)"),
            "agent_channel": ("--agent-channel", "string", "channel the agent is on "
                              "(default right)"),
            "from": ("--from", "string", "read the agent's live config from this "
                     "platform (needs its API key in the environment)"),
            "agent_id": ("--agent-id", "string", "with from: the Vapi assistant or "
                         "Retell agent id"),
            "call_id": ("--call-id", "string", "with from: the call id"),
            "out": ("--out", "string", "where to write the report (the handoff "
                    "files by default)"),
            "handoff": ("--handoff", "boolean", "write the audio-free handoff file "
                        "(the default)"),
            "include_audio": ("--include-audio", "boolean", "write a report that "
                              "contains the call audio instead of the handoff; "
                              "labelled contains-audio, not for sharing"),
            "no_call_id": ("--no-call-id", "boolean", "leave the call id out of "
                           "the handoff file"),
        },
    ),
    "scan": (
        "Pull recent calls from a voice platform (Vapi, Retell, Twilio) and check "
        "each one, or check a folder of recordings and get its health report: the "
        "worst calls, per-category counts and each call's eligible `pin_refs`. "
        "demo=true with from=vapi runs on bundled calls with no key and no network. "
        "Platform pulls read the API key from the environment (VAPI_API_KEY, "
        "RETELL_API_KEY, TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN). " + _FINDING_EXITS % "fail_on_worse",
        {
            "directory": ("", "string", "a folder of call recordings"),
            "from": ("--from", "string", "pull recent calls from this platform "
                     "(vapi, retell, twilio)"),
            "since": ("--since", "string", "with from: how far back, e.g. 7d, 12h"),
            "limit": ("--limit", "integer", "with from: the most calls to pull"),
            "call_id": ("--call-id", "string", "with from: check this one call id"),
            "demo": ("--demo", "boolean", "with from: use the bundled demo calls"),
            "dir": ("--dir", "string", "with from: where recordings are downloaded"),
            "stereo": ("--stereo", "string", "list one two-channel recording's "
                       "candidate turn-taking moments instead"),
            "against": ("--against", "string", "folder mode: an earlier run to "
                        "compare with, call by call"),
            "fail_on_worse": ("--fail-on-worse", "boolean", "with against: exit 1 "
                              "when any call got worse"),
        },
    ),
    "pin": (
        "Pin one incident from `check` or `scan` as a failure contract in the repo "
        "(contracts/<id>.hotato: the audio clip, the measured frames and the "
        "limits), so `prove` holds it red in CI until the agent is fixed. ref is "
        "the autopsy id `check` returned (apx-<id> for the top critical barge-in or talk-over, "
        "apx-<id>#<rank> for a row with eligible_actions.pin). Run it in the same directory as the check, or "
        "pass from. " + _DONE_EXITS,
        {
            "ref": ("", "string", "apx-<id> or apx-<id>#<rank>, as check printed it"),
            "expect": ("--expect", "string", "yield: the agent should have stopped "
                       "for the caller (default for barge-in); hold: it was right "
                       "to keep talking"),
            "max_time_to_yield": ("--max-time-to-yield", "number", "seconds the agent "
                                  "may take to stop (default 1.5)"),
            "max_talk_over": ("--max-talk-over", "number", "seconds the agent may "
                              "talk over the caller (default 1.5)"),
            "id": ("--id", "string", "the contract id"),
            "from": ("--from", "string", "folder holding the autopsy-<id>.json "
                     "files (default hotato-output)"),
            "out": ("--out", "string", "folder for the contract (default contracts)"),
            "force": ("--force", "boolean", "overwrite a contract with the same id"),
        },
    ),
    "prove": (
        "The CI check: re-score every pinned contract and say whether each still "
        "fails. Exit 0 only when every check passed. With replay_agent, the pinned "
        "caller is replayed against the current agent, so a fix to the agent is "
        "what turns it green; without it the frozen clip is re-scored. Writes "
        "proof.json and proof.md. " + _EXITS,
        {
            "contracts": ("--contracts", "string", "folder of pinned contracts "
                          "(usually contracts)"),
            "replay_agent": ("--replay-agent", "string", "the agent to replay the "
                             "pinned callers against, e.g. 'cmd:python agent.py'"),
            "out": ("--out", "string", "folder for proof.json and proof.md"),
            "junit": ("--junit", "string", "also write a JUnit XML report here"),
            "name": ("--name", "string", "name the proof"),
        },
    ),
    "init": (
        "Wire the checks into a repo: hotato.checks.json, a pytest test and, with "
        "ci=github, a GitHub workflow that runs the test and `prove` on "
        "contracts/. dry_run=true lists the files and writes nothing. Existing "
        "files are never overwritten unless force. subcommand=ci with system "
        "writes the same gate for GitLab, Jenkins, Azure Pipelines or CircleCI; "
        "subcommand=starter writes a whole starter kit. " + _DONE_EXITS,
        {
            "subcommand": ("", "string", "starter or ci; leave out for the default "
                           "wiring"),
            "stack": ("--stack", "string", "the voice stack (detected when left out; "
                      "required for starter)"),
            "ci": ("--ci", "string", "also write the CI workflow for this system"),
            "agents": ("--agents", "boolean", "also add a section to AGENTS.md telling "
                       "coding agents how to run the checks"),
            "dry_run": ("--dry-run", "boolean", "list the files, write nothing"),
            "system": ("--system", "string", "with subcommand=ci: gitlab, jenkins, "
                       "azure or circleci"),
            "out": ("--out", "string", "the repo root to write into (default .)"),
            "force": ("--force", "boolean", "overwrite files that exist"),
        },
    ),
}

_PLATFORMS = ["vapi", "retell", "livekit", "pipecat"]

_EXTRA_ARGS = {
    "type": "array", "items": {"type": "string"},
    "description": "Only these additional CLI flags: " + ", ".join(sorted(
        mcp_limits._EXTRA_VALUES | mcp_limits._EXTRA_SWITCHES)),
}

_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean", "description": "false only on exit 2 (refused or bad input)"},
        "exit_code": {"type": "integer"},
        "command": {"type": "string", "description": "command name (arguments withheld for check)"},
        "result": {"description": "the JSON the command printed with --format json"},
        "output": {"type": "string", "description": "printed text that was not JSON"},
        "stderr": {"type": "string"},
    },
    "required": ["ok", "exit_code", "command"],
}

_CORE_INSTRUCTIONS = (
    "hotato tests voice agents on this machine. Find and fix: check (demo=true first, then a recording) or "
    "scan -> pin an eligible ref -> prove contracts=contracts; init wires prove into CI.")


def available_tools() -> Tuple[str, ...]:
    """The tool names whose commands are registered here, in publishing order."""
    return CORE_TOOL_NAMES + tuple(t.name for t in mcp_tools.AGENT_TOOLS if mcp_tools.is_available(t))


def instructions(names: Optional[Tuple[str, ...]] = None) -> str:
    """The server instructions; the sentences name only registered tools."""
    have = set(available_tools() if names is None else names)
    parts = [_CORE_INSTRUCTIONS]
    pre = [(n, d) for n, d in (
        ("scenario", "scenario writes tests"), ("simulate", "simulate runs simulated callers"),
        ("judge", "judge scores transcripts"), ("redteam", "redteam probes a chat agent"),
        ("improve", "improve compares two agent versions"), ("load", "load measures concurrency")) if n in have]
    if pre:
        parts.append("Before a release: " + ", ".join(d for _, d in pre) + ".")
    prod = [d for n, d in (("monitor", "monitor scores new calls and promotes failures to contracts"),
                           ("ui", "ui opens the console for a person")) if n in have]
    if prod:
        parts.append("In production: " + "; ".join(prod) + ".")
    if "judge" in have or "redteam" in have:
        parts.append("Model-judged results come from a local model and are labelled non-deterministic; "
                     "gate on prove.")
    parts.append("Use regular files within the working directory, without symlinks or '..'. "
                 "cmd: requires an exact entry in the operator's HOTATO_MCP_COMMANDS JSON list. "
                 "Environment header selection is CLI-only.")
    if len(have) > len(CORE_TOOL_NAMES):
        parts.append("Remote targets, paid phone calls and alerts stay off until the operator turns them on.")
    return " ".join(parts)


_INSTRUCTIONS = instructions(TOOL_NAMES)


def _subparsers(parser: argparse.ArgumentParser) -> Dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _command_parser(command: str) -> argparse.ArgumentParser:
    from .cli import build_parser

    return _subparsers(build_parser())[command]


def input_schema(command: str) -> dict:
    """The tool's JSON Schema; enums are read from the command's own parser."""
    parser = _command_parser(command)
    subs = _subparsers(parser)
    actions = parser._actions + [a for sub in subs.values() for a in sub._actions]
    by_flag = {f: a for a in actions for f in a.option_strings}
    props: Dict[str, dict] = {}
    for name, (flag, kind, text) in _SPECS[command][1].items():
        prop: Dict[str, Any] = {"type": kind, "description": text}
        if flag == "--platform":
            prop["enum"] = list(_PLATFORMS)
        elif name == "subcommand":
            prop["enum"] = sorted(subs)
        elif flag and by_flag[flag].choices:
            prop["enum"] = list(by_flag[flag].choices)
        props[name] = prop
    props["extra_args"] = dict(_EXTRA_ARGS)
    mcp_limits.schema_limits(props)
    return {"type": "object", "properties": props, "additionalProperties": False}


def to_argv(command: str, args: dict) -> List[str]:
    """The ``hotato`` argv for a tool call (``--format json`` last)."""
    spec = _SPECS[command][1]
    head: List[str] = [command]
    flags: List[str] = []
    handoff_dest = None
    # Moment scoring already returns audio-free JSON. --handoff is only
    # compatible with the whole-call report.
    extra = list(args.get("extra_args") or ())
    score_flags = {"--onset", "--expect", "--score-yield", "--max-talk-over", "--max-time-to-yield"}
    if (command == "check" and not args.get("include_audio")
            and not any(arg.partition("=")[0] in score_flags for arg in extra)
            and not os.path.isdir(args.get("recording") or "")):
        args = dict(args, handoff=True)
    if command == "check" and args.get("handoff"):
        args = dict(args)
        handoff_dest, args["out"] = args.get("out"), None
    for name, value in args.items():
        if name == "extra_args" or value is None or value is False:
            continue
        flag, kind, _ = spec[name]
        if name == "handoff":
            flags.append(flag)
            if handoff_dest:
                flags.append(str(handoff_dest))
            continue
        if not flag:
            head.append(str(value))
        elif kind == "boolean":
            flags.append(flag)
        else:
            flags += [flag, str(value)]
    if command == "prove" and args.get("replay_agent") and mcp_tools._remote_allowed():
        flags.append("--replay-allow-remote")
    return head + flags + extra + ["--format", "json"]


def _parse(text: str) -> Optional[Any]:
    """The JSON a command printed: the whole output, or from the first line
    that opens a JSON document (some commands print a 'wrote ...' line first)."""
    text = text.strip()
    start = 0
    for _ in range(32):
        if text[start:start + 1] in ("{", "["):
            try:
                return json.loads(text[start:])
            except (ValueError, RecursionError):
                pass
        start = text.find("\n", start) + 1
        if not start:
            break
    return None


def run(command: str, args: dict) -> dict:
    """Run one hotato command in-process and return its JSON and exit code."""
    return run_argv(to_argv(command, args))


class _Capture(io.StringIO):
    def write(self, text):
        if self.tell() + len(text) > MAX_OUTPUT:
            raise OverflowError("MCP output limit")
        return super().write(text)


def _drop_local_paths(obj: Any) -> Any:
    """Never return the machine-local source path of a recording."""
    if isinstance(obj, dict):
        return {k: _drop_local_paths(v) for k, v in obj.items() if k != "source_path"}
    if isinstance(obj, list):
        return [_drop_local_paths(v) for v in obj]
    return obj


def run_argv(argv: List[str]) -> dict:
    """Run one ``hotato`` argv in this process and return the envelope."""
    from .cli import main as cli_main

    out, err = _Capture(), _Capture()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli_main(argv)
        except OverflowError:
            return mcp_tools._refusal("output or number too large", "hotato " + argv[0])
        except SystemExit as exc:  # argparse usage errors
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    printed = out.getvalue()
    result = _parse(printed)
    if argv[0] == "check":
        # Never forward raw argv, diagnostics, output locations or fallback
        # text (including MCP resource links) for a call recording.
        payload = {"ok": code != 2, "exit_code": int(code or 0), "command": "hotato check"}
        # An unscorable moment exits 2 but still has a complete score.
        if (isinstance(result, dict) and result.get("mode") == "single"
                and "events" in result and "summary" in result):
            payload["result"] = _drop_local_paths(result)
        elif code == 2 and not (isinstance(result, dict) and result.get("incidents") is not None
                                and result.get("kind") in ("autopsy", "scan-folder")):
            message = "Check failed. Use one readable recording or demo=true; check the options locally."
            told = str(result.get("message")) if isinstance(result, dict) else ""
            from .trust import LEAKAGE_REASON, NO_SPEECH_REASONS

            # Only our own fixed sentences: the full message names a local path.
            if "cross-channel leakage" in told:
                message = f"Not judged: {LEAKAGE_REASON}."
            else:
                for reason in NO_SPEECH_REASONS.values():
                    if f" is NOT SCORABLE: {reason}." in told:
                        message = (f"Not judged: {reason}. Verify the channel mapping "
                                   "or export the two channels again.")
            if isinstance(result, dict) and result.get("error_code"):
                payload["result"] = dict(result, message=message)
            payload["stderr"] = message
        elif isinstance(result, dict) and result.get("kind") == "scan-folder":
            # Never expose per-file errors, folder names or resource links.
            allowed = ("tool", "kind", "schema_version", "id", "counts", "incidents", "health")
            summary = {key: result[key] for key in allowed}
            calls = [{k: v for k, v in c.items() if k not in ("source", "report_path")}
                     for c in result["calls"]]
            payload["result"] = dict(summary, calls=calls, report_path="", audio_included=False)
        elif isinstance(result, dict) and result.get("kind") == "autopsy":
            if result.get("schema") == "hotato.handoff.v1":
                result.pop("json_path", None)
            else:
                from .autopsy import envelope_dict
                result = envelope_dict(result)
            payload["result"] = dict(result, report_path="")
        return payload
    if result is not None:
        result = _drop_local_paths(result)
    payload: Dict[str, Any] = {"ok": code != 2, "exit_code": int(code or 0),
                               "command": "hotato " + " ".join(argv)}
    if result is not None:
        payload["result"] = result
    elif printed.strip():
        payload["output"] = printed.strip()
    if err.getvalue().strip():
        payload["stderr"] = err.getvalue().strip()[-4000:]
    return payload


_SKILL_PROMPTS = {
    "simulate_before_release": (
        "Simulate before a release",
        "Write scenarios from the agent's prompt, run simulated callers, score the transcripts, "
        "red-team the chat agent and compare versions.",
        [{"name": "prompt_file", "description": "file holding the agent's system prompt", "required": True},
         {"name": "chat_url", "description": "the chat agent's URL, on this machine", "required": True},
         {"name": "contracts", "description": "folder of pinned contracts", "required": False}]),
    "watch_production": (
        "Watch production calls",
        "Score new production calls, read the trends and alerts, and turn failing calls into contracts.",
        [{"name": "stack", "description": "the voice platform", "required": True},
         {"name": "rules", "description": "the alert rules file", "required": False}]),
}


def _prompt_text(name: str, args: dict, have: set) -> str:
    steps: List[str] = []
    if name == "simulate_before_release":
        contracts = args.get("contracts") or "contracts"
        if "scenario" in have:
            steps.append(f"scenario action=from_prompt prompt={args['prompt_file']} out=scenarios")
        if "simulate" in have:
            steps.append(f"simulate scenario=<a file from scenarios> chat_url={args['chat_url']} out=sim")
        if "judge" in have:
            steps.append("judge action=run packs=[task-completion, hallucination] transcript=sim/chat-transcript.json "
                         "(model-judged: say so when you report it)")
            steps.append("judge action=assert packs=[pii-leak] transcript=sim/chat-transcript.json")
        if "redteam" in have:
            steps.append(f"redteam chat_url={args['chat_url']} must_not_say=[a line of the system prompt]")
        if "improve" in have:
            steps.append(f"improve mode=ab contracts={contracts} agent_a=<current> agent_b=<new> fail_on_worse=true")
        steps.append(f"prove contracts={contracts}: report the release ready only when it exits 0")
        rules = ("Simulated runs are labelled origin=simulated and are never evidence about real calls. A judge "
                 "failure is a finding to read, not a gate. Never send a conversation to a host off this machine "
                 "without the user's yes.")
    else:
        rules_arg = f" rules={args['rules']}" if args.get("rules") else ""
        steps.append(f"monitor action=run_once stack={args['stack']}{rules_arg}")
        steps.append("monitor action=trends, then monitor action=alerts state=firing")
        steps.append("monitor action=promote (a dry run first), then monitor action=promote dry_run=false")
        steps.append("prove contracts=contracts")
        if "ui" in have:
            steps.append("ui action=start, for a person to look at calls with audio")
        rules = ("The yield or hold label on a pinned call is the person's call; ask before expect=hold. Never "
                 "delete or relabel a contract to turn CI green. Alerts go only to the operator's configured "
                 "targets.")
    return "\n".join(f"{i}. {t}" for i, t in enumerate(steps, 1)) + "\n\n" + rules


def _bind(name: str):
    """Keep the registered name out of the caller's keyword arguments."""
    def invoke(**args):
        try:
            mcp_limits.check_arguments(name, args)
        except mcp_limits.Refused as exc:
            return mcp_tools._refusal(str(exc), f"hotato {name}")
        except (OSError, TypeError, ValueError):
            return mcp_tools._refusal("invalid argument or workspace path", f"hotato {name}")
        payload = run(name, args) if name in CORE_TOOL_NAMES else mcp_tools.call(name, args)
        return mcp_limits.redact(payload, args)
    return invoke


def build_server() -> Server:
    names = available_tools()
    server = Server(
        "hotato", __version__, title="hotato",
        description="Test voice agents from your coding agent: find where they cut callers off, pin it, replay the caller against your agent in CI.",
        website_url="https://hotato.dev", instructions=instructions(names),
        error_payload=lambda message: mcp_tools._refusal(message, "hotato"),
        link_keys=("report_path", "envelope_path", "out", "output_dir", "path", "paths"),
    )
    for name in CORE_TOOL_NAMES:
        server.tool(
            name=name, description=_SPECS[name][0], title=f"hotato {name}",
            input_schema=input_schema(name), output_schema=_OUTPUT_SCHEMA,
            annotations={"readOnlyHint": False, "destructiveHint": False,
                         "openWorldHint": name in ("check", "scan", "prove")},
        )(_bind(name))
    for agent_tool in mcp_tools.AGENT_TOOLS:
        if agent_tool.name not in names:
            continue

        server.tool(
            name=agent_tool.name, description=mcp_tools.tool_description(agent_tool), title=agent_tool.title,
            input_schema=mcp_tools.input_schema(agent_tool), output_schema=_OUTPUT_SCHEMA,
            annotations=dict(agent_tool.annotations),
        )(_bind(agent_tool.name))
    have = set(names)
    for pname, (title, text, arguments) in _SKILL_PROMPTS.items():
        needs = {"simulate_before_release": {"simulate"}, "watch_production": {"monitor"}}[pname]
        if not needs <= have:
            continue

        def render(args, _p=pname):
            return [{"role": "user", "content": {"type": "text", "text": _prompt_text(_p, args, have)}}]
        server.add_prompt(pname, render=render, title=title, description=text, arguments=arguments)
    return server


def main(argv=None) -> int:
    os.environ.setdefault("HOTATO_NO_BROWSER", "1")
    server = build_server()
    # Keep the protocol stream clean: JSON-RPC goes to a private copy of file
    # descriptor 1, and descriptor 1 itself now points at stderr, so a stray
    # write to stdout (ffmpeg, a native library) can never corrupt a frame.
    try:
        proto = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
        sys.stdout.flush()
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    except (AttributeError, OSError, ValueError):  # no real descriptors
        proto = sys.stdout.buffer
    server.run(sys.stdin.buffer, proto)
    return 0


if __name__ == "__main__":
    sys.exit(main())
