"""hotato-mcp: the five hotato commands as MCP tools, over stdio.

Run it with no install step:

    uvx --from hotato hotato-mcp

or, with hotato installed, ``hotato-mcp`` (``python -m hotato.mcp_server``).

One tool per public command: ``check``, ``scan``, ``pin``, ``prove`` and
``init``. Each tool turns its JSON arguments into that command's flags, runs
it in this process through ``hotato.cli.main`` (the function the ``hotato``
script runs; nothing is shelled out) with ``--format json``, and returns the
command's JSON with its exit code. Standard library only
(:mod:`hotato.mcp_protocol`); nothing leaves the machine except what
``scan --from`` pulls from the caller's own voice platform.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .mcp_protocol import Server

TOOL_NAMES = ("check", "scan", "pin", "prove", "init")

_EXITS = ("Exit codes: 0 pass, 1 a failure was found (a result, not a tool error), "
          "2 refused or bad input (isError; the stderr field says why).")

#: tool -> (description, {property: (flag, json type, description)}).
#: A flag of "" is the command's positional argument. Enums come from the
#: CLI's own parser, so they cannot drift from it.
_SPECS: Dict[str, Tuple[str, Dict[str, Tuple[str, str, str]]]] = {
    "check": (
        "Find where a voice agent talked over or cut off the caller in one call "
        "recording (or every recording in a folder). Returns the incidents "
        "(barge-in, talk-over, dead air, slow reply) with timestamps and measured "
        "seconds, the autopsy id `id` that `pin` takes, and `report_path`, a "
        "self-contained HTML report. Start with demo=true to see a finding on a "
        "bundled call. Needs a two-channel recording (caller on one channel, "
        "agent on the other) for talk-over; mono gets dead air and gaps only. "
        "With platform set, each incident carries the setting to change. " + _EXITS,
        {
            "recording": ("", "string", "path to a call recording (WAV; FLAC, MP3 and "
                          "others through ffmpeg) or a folder of them"),
            "demo": ("--demo", "boolean", "check the call bundled with hotato instead"),
            "platform": ("--platform", "string", "name the setting to change on this "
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
            "out": ("--out", "string", "where to write the HTML report"),
        },
    ),
    "scan": (
        "Pull recent calls from a voice platform (Vapi, Retell, Twilio) and check "
        "each one, or check a folder of recordings and get its health report: the "
        "worst calls, per-category counts and each call's autopsy id for `pin`. "
        "demo=true with from=vapi runs on bundled calls with no key and no network. "
        "Platform pulls read the API key from the environment (VAPI_API_KEY, "
        "RETELL_API_KEY, TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN). " + _EXITS,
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
        "the autopsy id `check` returned (apx-<id> for the top critical incident, "
        "apx-<id>#<rank> for one). Run it in the same directory as the check, or "
        "pass from. " + _EXITS,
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
        "subcommand=starter writes a whole starter kit. " + _EXITS,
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
    "description": "any other flag of this command, as separate strings, e.g. "
                   "[\"--caller-channel\", \"right\"]; `hotato <command> --help` "
                   "lists them",
}

_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean", "description": "false only on exit 2 (refused or bad input)"},
        "exit_code": {"type": "integer"},
        "command": {"type": "string", "description": "the equivalent hotato command line"},
        "result": {"description": "the JSON the command printed with --format json"},
        "output": {"type": "string", "description": "printed text that was not JSON"},
        "stderr": {"type": "string"},
    },
    "required": ["ok", "exit_code", "command"],
}

_INSTRUCTIONS = (
    "hotato finds where a voice agent talks over or cuts off callers in call "
    "recordings, names the setting to change, and holds the fix in CI. The loop: "
    "check (demo=true first, then a recording) -> pin the autopsy id it returns "
    "-> prove contracts=contracts; init wires prove into CI. Paths are relative "
    "to the server's working directory. Everything runs locally."
)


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
    return {"type": "object", "properties": props, "additionalProperties": False}


def to_argv(command: str, args: dict) -> List[str]:
    """The ``hotato`` argv for a tool call (``--format json`` last)."""
    spec = _SPECS[command][1]
    head: List[str] = [command]
    flags: List[str] = []
    for name, value in args.items():
        if name == "extra_args" or value is None or value is False:
            continue
        flag, kind, _ = spec[name]
        if not flag:
            head.append(str(value))
        elif kind == "boolean":
            flags.append(flag)
        else:
            flags += [flag, str(value)]
    return head + flags + list(args.get("extra_args") or ()) + ["--format", "json"]


def _parse(text: str) -> Optional[Any]:
    """The JSON a command printed: the whole output, or from the first line
    that opens a JSON document (some commands print a 'wrote ...' line first)."""
    text = text.strip()
    starts = [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n"]
    for start in starts:
        if text[start:start + 1] in ("{", "["):
            try:
                return json.loads(text[start:])
            except ValueError:
                continue
    return None


def run(command: str, args: dict) -> dict:
    """Run one hotato command in-process and return its JSON and exit code."""
    from .cli import main as cli_main

    argv = to_argv(command, args)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli_main(argv)
        except SystemExit as exc:  # argparse usage errors
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    printed = out.getvalue()
    result = _parse(printed)
    payload: Dict[str, Any] = {"ok": code != 2, "exit_code": int(code or 0),
                               "command": "hotato " + " ".join(argv)}
    if result is not None:
        payload["result"] = result
    elif printed.strip():
        payload["output"] = printed.strip()
    if err.getvalue().strip():
        payload["stderr"] = err.getvalue().strip()[-4000:]
    return payload


def build_server() -> Server:
    server = Server(
        "hotato", __version__, title="hotato",
        description="Find where your voice agent cuts callers off, pin it, prove the fix in CI.",
        website_url="https://hotato.dev", instructions=_INSTRUCTIONS,
        link_keys=("report_path", "envelope_path"),
    )
    for name in TOOL_NAMES:
        def tool(_name=name, **kwargs):
            return run(_name, kwargs)
        server.tool(
            name=name, description=_SPECS[name][0], title=f"hotato {name}",
            input_schema=input_schema(name), output_schema=_OUTPUT_SCHEMA,
            annotations={"readOnlyHint": False, "destructiveHint": False,
                         "openWorldHint": name == "scan"},
        )(tool)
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
