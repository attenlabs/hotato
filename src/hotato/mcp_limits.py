"""Policy at the untrusted MCP boundary, before any CLI or engine side effects.

This preflights named paths in a stable local workspace. It isn't an OS
sandbox for concurrent filesystem changes or code launched by the operator.
"""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path

RANGES = {
    "limit": (1, 1000), "max": (1, 1000), "days": (1, 366), "incident": (1, 10000),
    "parallel": (1, 32), "repetitions": (1, 100), "variants": (0, 100), "rounds": (1, 20),
    "connect_timeout": (0.001, 600), "command_timeout": (0.001, 600), "timeout_sec": (10, 3600),
    "max_talk_over": (0, 3600), "max_time_to_yield": (0, 3600), "port": (1, 65535),
}
MAX_ITEMS = 128
MAX_ENTRIES = 4096
MIB = 1024 * 1024
_MEDIA = {".wav", ".flac", ".mp3", ".ogg", ".m4a", ".mp4", ".webm", ".opus", ".onnx"}
_PATHS = frozenset("""recording out directory dir stereo against contracts junit scenario noise_dir
    persona conversation_test prompt docs from_calls tools dataset transcript path suite rubrics
    trace knowledge assertions plan piper_model piper_config config sessions rules store watch
    reference metrics handoff_page""".split())
_DEFAULTS = {
    "check": ("hotato-output",), "scan": ("hotato-output",),
    "prove": (".hotato/proofs", "hotato-replay"), "simulate": (".hotato",),
    "improve": (".hotato/ab", ".hotato/improve"),
}


class Refused(ValueError):
    pass


def schema_limits(props):
    for key, prop in props.items():
        if key in RANGES:
            lo, hi = RANGES[key]
            prop.update(minimum=lo, maximum=hi)
        if prop.get("type") == "array":
            prop["maxItems"] = MAX_ITEMS


def workspace_path(value: str) -> Path:
    """Check each component without following links, including dangling links."""
    root = Path.cwd()
    path = Path(value)
    if not value or value.startswith("~") or ".." in path.parts or len(path.parts) > 64:
        raise Refused("expected a workspace path without '..' or '~'")
    # There, "inside the workspace" would mean every file the user can read.
    real = root.resolve()
    home = Path(os.path.expanduser("~")).resolve()
    if real == Path(real.anchor) or real == home or real in home.parents:
        raise Refused("start hotato-mcp in a project folder, not in /, the home folder "
                      "or a folder above it")
    try:
        parts = (root / path).relative_to(root).parts
    except ValueError:
        raise Refused("path outside the workspace; start hotato-mcp in the folder that holds the file") from None
    current = root
    for part in parts:
        current /= part
        try:
            st = current.lstat()
        except FileNotFoundError:
            break
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)) or getattr(st, 'st_reparse_tag', 0):
            raise Refused("workspace paths cannot use links or special files")
    return root / path


def _defaults(name, args):
    yield from _DEFAULTS.get(name, ())
    if name == "pin":
        yield args.get("from") or "hotato-output"
        yield args.get("out") or "contracts"
    if name == "init":
        from . import initwire as wire
        root = Path(args.get("out") or ".")
        for filename in (*wire._DEP_FILES, wire.CONFIG_PATH, wire.TEST_PATH, wire.WORKFLOW_PATH,
                         wire.AGENTS_PATH, wire.CLAUDE_PATH, '.gitlab-ci.yml', 'Jenkinsfile',
                         'azure-pipelines.yml', '.circleci/config.yml'):
            yield str(root / filename)
        if args.get('agents'):
            yield from ('AGENTS.md', '.claude', '.cursor', '.cursorrules', 'CLAUDE.md')
    if name == "monitor":
        yield args.get("store") or "hotato-monitor"
        if args.get("action") in ("pin", "promote"):
            yield args.get("out") or "contracts"
    if name == "simulate" and args.get("action") == "init":
        yield args.get("scenario") or "demo.scenario.json"
    if name == "scenario" and not args.get("out"):
        if args.get("action") == "init":
            yield "conversation-test.yaml"
        elif args.get("action") in ("describe", "from_dataset", "from_call"):
            yield "hotato-tests"


def _check_paths(name, args):
    seen = set()
    total = 0

    def check(path, depth=0):
        nonlocal total
        if path in seen:
            return
        seen.add(path)
        if depth > 32 or len(seen) > MAX_ENTRIES:
            raise Refused("workspace directory too deep or too many entries")
        try:
            st = path.lstat()
        except FileNotFoundError:
            return  # may be an output; the command diagnoses missing inputs
        if getattr(st, 'st_reparse_tag', 0):
            raise Refused("workspace paths cannot use links")
        if stat.S_ISDIR(st.st_mode):
            with os.scandir(path) as entries:
                for entry in entries:
                    check(path / entry.name, depth + 1)
        elif stat.S_ISREG(st.st_mode):
            total += st.st_size
            limit = 256 if path.suffix.lower() in _MEDIA else 8
            if st.st_size > limit * MIB or total > 512 * MIB:
                raise Refused("workspace input exceeds size limit")
        else:
            raise Refused("expected a regular workspace file or directory")

    for key, value in args.items():
        # For pin, `from` is a folder; for check and scan it names a platform.
        is_path = key in _PATHS or (name == 'pin' and key == 'from')
        if not is_path or value is None or (key == 'persona' and isinstance(value, dict)):
            continue
        for item in value if isinstance(value, list) else [value]:
            path = workspace_path(item)
            # Hidden files such as .env hold secrets; .hotato is our own folder.
            if any(p.startswith('.') and p != '.hotato'
                   for p in path.relative_to(Path.cwd()).parts):
                raise Refused(f"hidden files and folders are not accepted for {key}")
            if name != 'init' or args.get('subcommand') == 'starter':
                check(path)
    for value in _defaults(name, args):
        check(workspace_path(value))


def _check_suite_refs(args):
    """A suite names test files, and a test names a scenario file. Hold each to
    the rule for a named path: inside the workspace and not hidden."""
    from . import conversation_test as ct
    from .errors import open_regular
    from .suite_run import load_suite_file

    root = Path.cwd().resolve()

    def inside(cand):
        real = Path(os.path.realpath(cand))
        if root not in real.parents:
            raise Refused("the suite names a file outside the workspace")
        if any(p.startswith('.') and p != '.hotato' for p in real.relative_to(root).parts):
            raise Refused("the suite names a hidden file")

    try:
        doc, base = load_suite_file(args["suite"])
    except (KeyError, TypeError, OSError, ValueError):
        return  # the command reads it the same way and reports the problem
    for ref in doc["tests"]:
        # Both places suite_run may look.
        for test in (ref, os.path.join(base, ref)):
            if not os.path.isfile(test):
                continue
            inside(test)
            try:
                with open_regular(test, "r", encoding="utf-8") as fh:
                    scenario = ct.parse_conversation_test(fh.read()).get("scenario")
            except (AttributeError, OSError, ValueError):
                continue
            if not isinstance(scenario, str) or not scenario:
                continue
            here = os.path.dirname(os.path.abspath(test))
            for cand in (scenario, os.path.join(here, scenario)):
                if os.path.isfile(cand):
                    inside(cand)


def check_arguments(name, args):
    persona = args.get("persona")
    if isinstance(persona, dict):
        if not 0.1 <= float(persona.get("rate", 1)) <= 10:
            raise Refused("persona rate must be between 0.1 and 10")
        if not -100 <= float(persona.get("snr_db", 0)) <= 100:
            raise Refused("persona snr_db must be between -100 and 100")
    for key, value in args.items():
        if value is None:
            continue
        if key in RANGES:
            lo, hi = RANGES[key]
            if type(value) not in (int, float) or not lo <= value <= hi:
                raise Refused(f"{key} must be between {lo} and {hi}")
        if isinstance(value, list) and len(value) > MAX_ITEMS:
            raise Refused(f"too many items in {key}")
        if key == "extra_args":
            continue
        for word in value if isinstance(value, list) else [value]:
            if isinstance(word, str):
                if word.startswith('-') or '\0' in word:
                    raise Refused(f"invalid CLI value for {key}")
                if key in ('id', 'ref', 'call_id', 'call_ids', 'agent_id', 'name') and (
                        '/' in word or '\\' in word or word in ('.', '..')):
                    raise Refused(f"expected a name, not a path for {key}")
    if args.get('since'):
        from .monitor import history_start
        start = history_start(args['since'])
        if start is not None and time.time() - start > 366 * 86400 + 1:
            raise Refused("since cannot exceed 366 days")
    _check_extra(args.get("extra_args") or ())
    _check_targets(name, args)
    _check_paths(name, args)
    if name == "scenario" and args.get("action") == "run_suite":
        _check_suite_refs(args)


# Only reviewed CLI options may supplement the named properties. Never pass
# arbitrary words through to argparse (which accepts abbreviated options).
_EXTRA_VALUES = {"--caller-channel", "--agent-channel", "--expect", "--onset",
                 "--max-time-to-yield", "--max-talk-over"}
_EXTRA_SWITCHES = {"--no-store", "--no-open", "--no-agents-md", "--no-cache"}


def _check_extra(words):
    it = iter(words)
    for word in it:
        if word in _EXTRA_SWITCHES:
            continue
        flag, sep, value = word.partition('=')
        if flag not in _EXTRA_VALUES:
            raise Refused("unsupported extra_args; use named arguments or a flag listed in the tool's schema")
        if not sep:
            value = next(it, '')
        if not value or value.startswith('-') or '\0' in value:
            raise Refused("invalid extra_args value")
        if flag in ('--onset', '--max-time-to-yield', '--max-talk-over') and not 0 <= float(value) <= 86400:
            raise Refused("extra_args duration out of range")


def _operator_commands():
    """The operator's exact entries. Read only when a call needs one, so a bad value stops no other tool."""
    import json
    try:
        allowed = json.loads(os.getenv('HOTATO_MCP_COMMANDS', '[]'))
    except ValueError:
        raise Refused("the operator's HOTATO_MCP_COMMANDS is not valid JSON; it must be an array of strings") from None
    return allowed if isinstance(allowed, list) else []


def _check_targets(name, args):
    from urllib.parse import urlsplit

    from . import mcp_tools as tools

    if args.get('header_refs'):
        raise Refused("environment header selection requires the CLI")
    targets = {'chat_url': ('http', 'https'), 'ollama_endpoint': ('http', 'https'),
               'target_ws': ('ws', 'wss'), 'model': ('http', 'https')}
    metrics = args.get('metrics') or []  # a metrics file is Python that hotato runs
    if not isinstance(metrics, list):
        raise Refused("metrics must be a list of paths")
    for path in metrics:
        if 'metrics:' + path not in _operator_commands():
            raise Refused("metrics runs Python: it requires an exact metrics:PATH entry in the operator's "
                          "HOTATO_MCP_COMMANDS")
    for key in ('agent_a', 'agent_b', 'replay_agent', 'proposer', 'agent'):
        if key == 'agent' and name != 'improve':
            continue
        value = (args.get(key) or '').strip()
        if value.startswith('cmd:'):
            if value not in _operator_commands():
                raise Refused("cmd: requires an exact entry in the operator's HOTATO_MCP_COMMANDS")
        elif key != 'proposer' and value and value not in ('demo', 'demo:fixed', 'demo:buggy'):
            targets[key] = ('ws', 'wss')
    for key, schemes in targets.items():
        value = args.get(key)
        if not value:
            continue
        if key == "model":
            urls = tools._hosts_in("judge", value)
        elif key in ("agent_a", "agent_b", "replay_agent", "agent"):
            urls = tools._hosts_in("url", value)
        else:
            urls = [value]
        if not urls and key != 'model':
            raise Refused(f"invalid {key} target")
        for url in urls:
            parsed = urlsplit(url)
            hosted = value.strip().startswith(('vapi:', 'elevenlabs:')) and key in ('agent_a', 'agent_b', 'replay_agent')
            if ((not hosted and parsed.scheme not in schemes) or not parsed.hostname or parsed.username is not None
                    or parsed.fragment or '\\' in url or any(ord(c) <= 32 for c in url) or parsed.port == 0):
                raise Refused(f"invalid {key} URL")
            if not tools.is_loopback_url(url) and not tools._remote_allowed():
                raise Refused(f"remote {key} requires {tools.REMOTE_ENV}=1")


def redact(payload, args):
    """Remove known credentials from every string, before rendering either MCP representation."""
    from . import mcp_tools as tools
    private = {value for key, value in os.environ.items() if value and (
        tools._NAME_RE.search(key) or key in tools.ALERT_ENV or key.startswith('HOTATO_MCP_HEADER_'))}
    private.update(args.get('must_not_say') or ())
    for key in ('chat_url', 'target_ws', 'ollama_endpoint', 'model', 'agent_a', 'agent_b', 'replay_agent', 'proposer', 'agent'):
        word = args.get(key) or ''
        if word.startswith('cmd:'):
            private.add(word[4:])
        if '?' in word:
            private.add(word.partition('?')[2].partition('#')[0])
    secrets = sorted(filter(None, private), key=len, reverse=True)
    if not secrets:
        return payload

    def clean(value):
        if isinstance(value, str):
            for secret in secrets:
                value = value.replace(secret, '*')
        elif isinstance(value, list):
            return [clean(v) for v in value]
        elif isinstance(value, dict):
            return {clean(k) if len(k) >= 8 else k: clean(v) for k, v in value.items()}
        return value
    return {key: clean(value) for key, value in payload.items()}
