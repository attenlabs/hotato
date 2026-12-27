"""hotato load: concurrency, ramp, latency percentiles and failure rate.

hotato load telephony run|verify drives provider call-lifecycle workloads;
hotato load caller run|verify runs full caller programs against a
WebSocket sidecar at a stated concurrency or arrival rate. Both write an
evidence package that an offline verifier re-derives (verify).

Standard library only at import; the workload modules load inside run.
Secrets come only from environment-variable or private-file references.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from hotato.commands import Command

_FORMATS = ("json", "text")


def _emit(payload: Mapping[str, Any], output_format: str, lines: Sequence[str]) -> None:
    if output_format == "json":
        print(
            json.dumps(
                dict(payload),
                sort_keys=True,
                indent=2,
                ensure_ascii=False,
                allow_nan=False,
            ),
            flush=True,
        )
        return
    for line in lines:
        print(line, flush=True)



def _add_format(parser: argparse.ArgumentParser, *, default: str = "json") -> None:
    parser.add_argument(
        "--format",
        choices=_FORMATS,
        default=default,
        help="stdout representation (default: json)",
    )


def _read_regular_bytes(
    path: str, maximum: int, label: str, *, require_private: bool = False
) -> bytes:
    before = os.lstat(path)
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
        raise ValueError(f"{label} must be a regular non-symlink file")
    if before.st_size > maximum:
        raise ValueError(f"{label} exceeds the {maximum}-byte safety limit")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
            or opened.st_size > maximum
        ):
            raise ValueError(f"{label} changed while it was opened")
        if require_private and os.name == "posix" and opened.st_mode & 0o077:
            raise ValueError(
                f"{label} must not grant group or other permissions"
            )
        chunks = []
        remaining = maximum + 1
        while remaining:
            chunk = os.read(descriptor, min(1024 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        value = b"".join(chunks)
        if len(value) > maximum:
            raise ValueError(f"{label} exceeds the {maximum}-byte safety limit")
        after = os.fstat(descriptor)
        if (
            after.st_size != opened.st_size
            or after.st_mtime_ns != opened.st_mtime_ns
            or len(value) != opened.st_size
        ):
            raise ValueError(f"{label} changed while it was read")
        return value
    finally:
        os.close(descriptor)



def _load_json(path: str, label: str, maximum: int = 64 * 1024 * 1024) -> Any:
    try:
        raw = _read_regular_bytes(path, maximum, label)
        return json.loads(
            raw.decode("utf-8"),
            parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} is not bounded UTF-8 JSON: {exc}") from exc




def _secret_from_file(path: str, label: str) -> str:
    try:
        raw = _read_regular_bytes(path, 65_536, label, require_private=True)
        value = raw.decode("utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{label} must contain bounded UTF-8 text") from exc
    if not value or any(character in value for character in ("\x00", "\r", "\n")):
        raise ValueError(f"{label} must contain exactly one secret value")
    return value


def _secret(env_name: Optional[str], file_path: Optional[str], label: str) -> str:
    if bool(env_name) == bool(file_path):
        raise ValueError(f"exactly one {label} environment or file reference is required")
    if env_name:
        value = os.environ.get(env_name)
        if value is None:
            raise ValueError(f"{label} names unset environment variable {env_name!r}")
        if not value or any(character in value for character in ("\x00", "\r", "\n")):
            raise ValueError(f"{label} environment variable must contain one value")
        if len(value.encode("utf-8")) > 65_536:
            raise ValueError(f"{label} environment variable exceeds 65536 bytes")
        return value
    assert file_path is not None
    return _secret_from_file(file_path, label)


def _headers(items: Sequence[str]) -> Dict[str, str]:
    if len(items) > 64:
        raise ValueError("--header-env exceeds the 64-header limit")
    output: Dict[str, str] = {}
    normalized_names = set()
    total_bytes = 0
    for raw in items:
        if "=" not in raw:
            raise ValueError(f"--header-env {raw!r} must be HEADER=ENV_VAR")
        name, env_name = raw.split("=", 1)
        if (
            not name
            or not env_name
            or any(character in name for character in "\r\n:")
            or any(character in env_name for character in "\r\n=")
        ):
            raise ValueError(f"--header-env {raw!r} is not a safe reference")
        normalized_name = name.lower()
        if normalized_name in normalized_names:
            raise ValueError(f"duplicate request header {name!r}")
        normalized_names.add(normalized_name)
        value = os.environ.get(env_name)
        if value is None:
            raise ValueError(f"--header-env {raw!r} names unset environment variable {env_name!r}")
        if any(character in value for character in ("\r", "\n")):
            raise ValueError(f"environment variable {env_name!r} contains a newline")
        total_bytes += len(name.encode("utf-8")) + len(value.encode("utf-8"))
        if total_bytes > 256 * 1024:
            raise ValueError("--header-env values exceed the 262144-byte limit")
        output[name] = value
    return output



@dataclass(frozen=True)
class _WebSocketFactory:
    endpoint: str
    header_references: Tuple[str, ...]
    allow_remote: bool
    connect_timeout: float
    command_timeout: float

    def __call__(self, context: Mapping[str, Any]) -> Any:
        del context
        from hotato.caller_session import WebSocketCallerSession

        return WebSocketCallerSession(
            self.endpoint,
            # Resolve values inside the consumer process.  The pickleable
            # factory contains only HEADER=ENV_VAR references, never secrets.
            headers=_headers(self.header_references),
            allow_remote=self.allow_remote,
            connect_timeout=self.connect_timeout,
            command_timeout=self.command_timeout,
        )


@dataclass(frozen=True)
class _LiveKitFactory:
    url: str
    token: str = field(repr=False)
    target_identity: str
    allow_remote: bool
    sample_rate_hz: int
    connect_timeout: float
    evidence_topic: Optional[str]

    def __call__(self, context: Mapping[str, Any]) -> Any:
        del context
        from hotato.livekit_session import LiveKitCallerSession

        return LiveKitCallerSession(
            self.url,
            self.token,
            target_identity=self.target_identity,
            allow_remote=self.allow_remote,
            sample_rate_hz=self.sample_rate_hz,
            receive_sample_rate_hz=self.sample_rate_hz,
            connect_timeout_seconds=self.connect_timeout,
            evidence_topic=self.evidence_topic,
        )


@dataclass(frozen=True)
class _OllamaFactory:
    model: str
    endpoint: str
    temperature: float
    seed: int
    timeout_seconds: float

    def __call__(self, context: Mapping[str, Any]) -> Any:
        del context
        from hotato.caller import OllamaCallerModel

        return OllamaCallerModel(
            self.model,
            endpoint=self.endpoint,
            temperature=self.temperature,
            seed=self.seed,
            timeout_seconds=self.timeout_seconds,
        )


@dataclass(frozen=True)
class _PiperFactory:
    model_path: str
    config_path: str
    command: str
    voice: str
    timeout_seconds: float
    max_output_bytes: int

    def __call__(self, context: Mapping[str, Any]) -> Any:
        del context
        from hotato.piper_tts import PiperCallerTTS

        return PiperCallerTTS(
            self.model_path,
            self.config_path,
            command=self.command,
            voice=self.voice,
            timeout_seconds=self.timeout_seconds,
            max_output_bytes=self.max_output_bytes,
        )


def _validate_caller_options(args: argparse.Namespace, plan: Mapping[str, Any]) -> None:
    piper_requested = bool(args.piper_model or args.piper_config)
    if piper_requested and not (args.piper_model and args.piper_config):
        raise ValueError("--piper-model and --piper-config must be supplied together")
    if args.livekit_url:
        if args.header_env:
            raise ValueError("--header-env applies only to --target-ws")
        if not args.livekit_target_identity:
            raise ValueError("--livekit-target-identity is required with --livekit-url")
        if not (args.livekit_token_env or args.livekit_token_file):
            raise ValueError(
                "--livekit-token-env or --livekit-token-file is required with --livekit-url"
            )
        caller_plan = plan.get("caller_plan", plan)
        spoken = any(
            node.get("type") == "say"
            or (node.get("type") == "generate" and "say" in node.get("allowed_actions", []))
            for node in caller_plan.get("nodes", [])
        )
        if spoken and not piper_requested and caller_plan.get("mode") != "frozen_replay":
            raise ValueError("direct LiveKit caller speech requires local Piper")
    else:
        livekit_values = (
            args.livekit_target_identity,
            args.livekit_token_env,
            args.livekit_token_file,
            args.livekit_evidence_topic,
            args.livekit_sample_rate,
        )
        if any(value is not None for value in livekit_values):
            raise ValueError("LiveKit-specific options require --livekit-url")


def _piper_factory(args: argparse.Namespace) -> Optional[_PiperFactory]:
    if not args.piper_model:
        return None
    return _PiperFactory(
        args.piper_model,
        args.piper_config,
        args.piper_command,
        args.piper_voice,
        args.piper_timeout,
        args.piper_max_output_bytes,
    )


def _piper_rate(factory: Optional[_PiperFactory]) -> Optional[int]:
    if factory is None:
        return None
    adapter = factory({})
    try:
        return int(adapter.sample_rate_hz)
    finally:
        adapter.close()


def _session_factory(
    args: argparse.Namespace,
    plan: Mapping[str, Any],
    piper_rate: Optional[int],
) -> Any:
    _validate_caller_options(args, plan)
    if args.livekit_url:
        token = _secret(
            args.livekit_token_env,
            args.livekit_token_file,
            "LiveKit token source",
        )
        sample_rate = args.livekit_sample_rate or piper_rate or 48_000
        if piper_rate is not None and sample_rate != piper_rate:
            raise ValueError("--livekit-sample-rate must match Piper audio.sample_rate")
        return _LiveKitFactory(
            args.livekit_url,
            token,
            args.livekit_target_identity,
            args.allow_remote,
            sample_rate,
            args.connect_timeout,
            args.livekit_evidence_topic,
        )
    # Validate references now and resolve them again in each child.  This
    # refuses missing/newline values before scheduling without serializing the
    # values into multiprocessing state.
    _headers(args.header_env)
    return _WebSocketFactory(
        args.target_ws,
        tuple(args.header_env),
        args.allow_remote,
        args.connect_timeout,
        args.command_timeout,
    )


def _model_factory(args: argparse.Namespace) -> Optional[_OllamaFactory]:
    if not args.ollama_model:
        return None
    return _OllamaFactory(
        args.ollama_model,
        args.ollama_endpoint,
        args.temperature,
        args.seed,
        args.model_timeout,
    )



def _refuse_remote_target(args: argparse.Namespace) -> None:
    """Refuse a non-loopback --target-ws without --allow-remote before any call
    is scheduled or any package is written. The transport keeps its own gate
    per connection; this only moves the refusal to the start (exit 2)."""
    if args.target_ws and getattr(args, "header_env", None):
        from hotato.errors import check_key_address

        check_key_address(args.target_ws)  # before the lookup below
    if args.allow_remote or not args.target_ws:
        return
    from hotato.errors import sanitize_url
    from hotato.websocket_transport import endpoint_is_loopback

    if not endpoint_is_loopback(args.target_ws):
        raise ValueError(
            f"--target-ws {sanitize_url(args.target_ws)} is not a loopback address; a remote "
            "target needs --allow-remote and a safety.remote_execution block in the plan. "
            "Nothing was run."
        )


def _load(args: argparse.Namespace) -> int:
    if args.load_family == "telephony":
        from hotato import loadtest

        try:
            if args.load_command == "run":
                run = loadtest.run(args.plan, args.out)
                payload = {
                    "schema": "hotato.telephony-load-cli-result.v1",
                    "output_dir": run.output_dir,
                    "summary": run.summary,
                    "verification": run.verification,
                }
                metrics = run.summary["metrics"]
                _emit(
                    payload,
                    args.format,
                    [
                        f"telephony load: {run.summary['status']}",
                        f"scheduled: {metrics['scheduled']}",
                        f"started: {metrics['started']}",
                        f"verified: {str(bool(run.verification.get('ok'))).lower()}",
                    ],
                )
                return run.exit_code if run.verification.get("ok") else 2
            verification = loadtest.verify(args.directory)
            _emit(
                verification,
                args.format,
                [
                    ("VERIFIED" if verification.get("ok") else "REFUSED")
                    + f": {verification.get('result_id', 'unknown result')}"
                ],
            )
            return 0 if verification.get("ok") else 2
        except (loadtest.LoadError, KeyError, TypeError, RuntimeError) as exc:
            raise ValueError(f"telephony load execution failed: {exc}") from exc

    from hotato import caller_load

    if args.load_command == "verify":
        verification = caller_load.verify_caller_load(args.directory)
        _emit(
            verification,
            args.format,
            [
                ("VERIFIED" if verification.get("ok") else "REFUSED")
                + f": {verification.get('package_id', 'unknown package')}"
            ],
        )
        return 0 if verification.get("ok") else 2
    _refuse_remote_target(args)
    try:
        plan = caller_load.load_plan(args.plan)
        _validate_caller_options(args, plan)
        piper_factory = _piper_factory(args)
        rate = _piper_rate(piper_factory)
        session_factory = _session_factory(args, plan, rate)
        run = caller_load.run_caller_load(
            plan,
            args.out,
            session_factory,
            model_factory=_model_factory(args),
            tts_factory=piper_factory,
            base_dir=os.path.dirname(os.path.abspath(args.plan)),
            created_at=args.created_at,
            remote_endpoint=args.target_ws if args.allow_remote else None,
            execution_scope="remote" if args.allow_remote else "local",
        )
    except (caller_load.CallerLoadError, OSError, RuntimeError) as exc:
        raise ValueError(
            f"caller load execution failed ({type(exc).__name__}); adapter text was suppressed"
        ) from None
    payload = {
        "schema": "hotato.caller-load-cli-result.v1",
        "output_dir": run.output_dir,
        "result": run.result,
        "verification": run.verification,
    }
    metrics = run.result["metrics"]
    _emit(
        payload,
        args.format,
        [
            f"caller load: {run.result['status']}",
            f"scheduled: {metrics['scheduled']}",
            f"started: {metrics['started']}",
            f"verified: {str(bool(run.verification.get('ok'))).lower()}",
        ],
    )
    return run.exit_code if run.verification.get("ok") else 2



def _add_transport_arguments(
    parser: argparse.ArgumentParser, *, allow_direct_livekit: bool = True
) -> None:
    if allow_direct_livekit:
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument("--target-ws", metavar="WS_URL")
        target.add_argument("--livekit-url", metavar="WS_URL")
    else:
        parser.add_argument("--target-ws", required=True, metavar="WS_URL")
        # One static room token and participant identity cannot safely be used
        # by concurrent processes.  Load uses a sidecar until an official
        # LiveKit token minter supplies a unique short-lived token per child.
        parser.set_defaults(
            livekit_url=None,
            livekit_target_identity=None,
            livekit_token_env=None,
            livekit_token_file=None,
            livekit_evidence_topic=None,
            livekit_sample_rate=None,
        )
    parser.add_argument("--header-env", action="append", default=[], metavar="HEADER=ENV_VAR")
    parser.add_argument("--allow-remote", action="store_true")
    parser.add_argument("--connect-timeout", type=float, default=10.0, metavar="SEC")
    parser.add_argument("--command-timeout", type=float, default=60.0, metavar="SEC")
    if allow_direct_livekit:
        parser.add_argument("--livekit-target-identity", metavar="IDENTITY")
        token = parser.add_mutually_exclusive_group()
        token.add_argument("--livekit-token-env", metavar="ENV_VAR")
        token.add_argument("--livekit-token-file", metavar="PATH")
        parser.add_argument("--livekit-evidence-topic", metavar="TOPIC")
        parser.add_argument("--livekit-sample-rate", type=int, metavar="HZ")
    parser.add_argument("--piper-model", metavar="VOICE_FILE", help="your Piper voice file")
    parser.add_argument("--piper-config", metavar="VOICE_CONFIG", help="the config file for your Piper voice")
    parser.add_argument("--piper-command", default="piper", metavar="PATH")
    parser.add_argument("--piper-voice", default="default", metavar="LABEL")
    parser.add_argument("--piper-timeout", type=float, default=60.0, metavar="SEC")
    parser.add_argument(
        "--piper-max-output-bytes",
        type=int,
        default=32 * 1024 * 1024,
        metavar="BYTES",
    )
    parser.add_argument("--ollama-model", metavar="MODEL")
    parser.add_argument("--ollama-endpoint", default="http://127.0.0.1:11434", metavar="URL")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--model-timeout", type=float, default=60.0, metavar="SEC")


_EXIT_CODES = {
    "load": ((2, "no workload family given (see hotato load telephony/caller --help)"),),
    "load telephony": ((2, "no subcommand given (see hotato load telephony run/verify --help)"),),
    "load telephony run": (
        (0, "the independently verified workload passed every declared SLO"),
        (1, "the independently verified workload failed at least one declared SLO"),
        (2, "execution was inconclusive, refused, errored, or failed package verification"),
    ),
    "load telephony verify": (
        (0, "the workload package reproduced and every bound artifact matched"),
        (2, "the package was malformed, incomplete, or failed independent verification"),
    ),
    "load caller": ((2, "no subcommand given (see hotato load caller run/verify --help)"),),
    "load caller run": (
        (0, "the independently verified caller workload passed every declared SLO"),
        (1, "the independently verified caller workload failed at least one declared SLO"),
        (2, "execution was inconclusive, refused, errored, or failed package verification"),
    ),
    "load caller verify": (
        (0, "the caller-load package reproduced and every bound artifact matched"),
        (2, "the package was malformed, incomplete, or failed independent verification"),
    ),
}


def _exit_epilog(key: str) -> str:
    return "Exit codes: " + ", ".join(f"{c} = {m}" for c, m in _EXIT_CODES[key]) + "."


def _assign_epilogs(parser: argparse.ArgumentParser, key: str) -> None:
    parser.epilog = _exit_epilog(key)
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                _assign_epilogs(child, f"{key} {name}")


def configure(parser: argparse.ArgumentParser) -> None:
    _configure(parser)
    _assign_epilogs(parser, "load")


def _configure(parser: argparse.ArgumentParser) -> None:
    families = parser.add_subparsers(dest="load_family", required=True)
    telephony = families.add_parser("telephony", help="provider lifecycle workload")
    _add_format(telephony, default=argparse.SUPPRESS)
    telephony_commands = telephony.add_subparsers(dest="load_command", required=True)
    telephony_run = telephony_commands.add_parser("run")
    telephony_run.add_argument("plan", metavar="PLAN.json")
    telephony_run.add_argument("--out", required=True, metavar="DIR")
    _add_format(telephony_run)
    telephony_verify = telephony_commands.add_parser("verify")
    telephony_verify.add_argument("directory", metavar="DIR")
    _add_format(telephony_verify)

    caller = families.add_parser("caller", help="full caller-program workload")
    _add_format(caller, default=argparse.SUPPRESS)
    caller_commands = caller.add_subparsers(dest="load_command", required=True)
    caller_run = caller_commands.add_parser("run")
    caller_run.add_argument("plan", metavar="PLAN.json")
    caller_run.add_argument("--out", required=True, metavar="DIR")
    caller_run.add_argument("--created-at", metavar="RFC3339")
    _add_transport_arguments(caller_run, allow_direct_livekit=False)
    _add_format(caller_run)
    caller_verify = caller_commands.add_parser("verify")
    caller_verify.add_argument("directory", metavar="DIR")
    _add_format(caller_verify)


COMMAND = Command(
    name="load",
    exit_codes=((0, "limits held, or package verified (verify only)"),
                (1, "run failed a declared limit"),
                (2, "refused, inconclusive or failed verification")),
    help="load-test a voice agent: concurrency, ramp, latency percentiles, failure rate",
    configure=configure,
    run=_load,
    description=(
        "Run a declared workload (closed concurrency or open arrival rate, with stages "
        "that ramp) and judge it against declared SLOs. `load caller run` places caller "
        "programs over the WebSocket sidecar; `load telephony run` drives provider call "
        "lifecycles. `verify` re-derives the verdict offline from the package."
    ),
    extra=None,
)
