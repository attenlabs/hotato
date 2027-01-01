"""Zero-install CLI.

    # score one recording (two-channel: caller on one channel, agent on the other)
    uvx hotato check call.wav --onset 2.0 --expect yield --stack livekit --format json

    # run the bundled 8-scenario battery; exits non-zero on any regression (for CI)
    uvx hotato run --suite barge-in --stack pipecat --format json

Scoring runs offline; hotato connects only to services you configure.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import shlex
import sys
import tempfile

from . import __version__
from . import capture as _capture
from . import commands as _commands
from . import errors as _errors
from . import retire as _retire
from ._advice import quote_path, quote_word
from ._engine.score import ScoreConfig
from ._engine.vad import VADParams
from ._safe_args import SafeParser, looks_like_a_key
from .channels import parse_channel as _channel_arg
from .channels import settle_agent_channel as _settle_channels
from .core import (
    SNR_GATE_DEFAULT_DB,
    SUITE_ID,
    _score_suite,
    dump_frames_for_input,
    process_exit_code,
    run_single,
    with_process_exit_code,
)
from .errors import open_regular as _open_regular
from .pause import pause_text


def _atomic_write_text(path: str, text: str) -> None:
    """Write ``text`` to ``path`` atomically: a temp file in the SAME directory,
    then ``os.replace`` (the pattern already proven in connections.py /
    loop.save_state). ``open(path, "w")`` truncates the target the instant it is
    opened, so a crash / full disk / kill mid-write leaves a previously-good
    ``--out`` file truncated in place; writing a temp file first and renaming it
    means the destination is only ever the old bytes or the complete new bytes,
    never a half-written mix. Never over a file the running command reads."""
    _errors.refuse_over_input(path)
    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".hotato-tmp-", suffix=".part")
    try:
        # newline="": several of these outputs are byte-compared or hashed
        # against their canonical "\n" text (a regression bundle's committed
        # failure-record.json regenerates byte-identically via `record
        # render`); text mode's default newline=None would rewrite "\n" to
        # os.linesep ("\r\n" on Windows, per the io docs) and break that.
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_json(path: str, obj) -> None:
    """Atomic JSON write mirroring the existing ``json.dump(obj, fh, indent=2)``
    + trailing newline form, but crash-safe (see ``_atomic_write_text``)."""
    _atomic_write_text(path, _errors.safe_json_dumps(obj, indent=2) + "\n")


# Printed to stderr when `--backend neural` is combined with `--suite`: the bundled
# self-test IS the energy reference, so it always scores with energy regardless.
_SUITE_ENERGY_ONLY_NOTE = (
    "note: --backend neural is ignored for --suite -- the bundled self-test is the "
    "ENERGY reference and always scores with energy so the numbers stay reproducible. "
    "--backend neural scores only your own recording, not the bundled suite."
)


_SELF_TEST_NOTE = (
    "note: --suite is Hotato's SELF-TEST on synthetic fixtures -- it checks the "
    "tool itself, not your agent. To score YOUR agent, bring a real dual-channel "
    "call: hotato scan --from vapi --call-id CALL_ID  (see: hotato)"
)

# The label contract, stated wherever yield/hold appears (canonical wording;
# also in README.md, METHODOLOGY.md, and docs/BAD-CALL-TO-CI.md).
_LABEL_NOTE = (
    "Hotato does not infer intent. You label the expected behavior for the "
    "event: yield means the agent should stop for the caller. hold means the "
    "agent should keep speaking through a backchannel/noise/acknowledgement. "
    "Hotato then measures whether the timing matched that label."
)

# The single source of truth for every subcommand's exit-code contract. Keyed
# by the dotted subcommand name ("benchmark compare", "fixture create", ...).
# Both the per-subparser "Exit codes:" epilog (below) AND `hotato describe`'s
# capability manifest are templated straight from this table, so the two
# surfaces can never drift apart. Append-only in spirit: a shipped code's
# meaning does not change once documented.
_EXIT_CODES: dict = {
    "run": (
        (0, "every event was judged and passed, or scoring completed with --no-fail"),
        (1, "a scorable event failed (regression)"),
        (2, "usage error or unusable input (bad flags, a corrupt file, a "
            "recording or battery with incomplete coverage, or a --scenarios "
            "directory with no scenario files)"),
    ),
    "setup": (
        (0, "the recording scaffold was printed"),
    ),
    "connect": (
        (0, "credentials stored (0600), including when the probe was skipped "
            "or inconclusive; with --setup, recording instructions printed instead"),
        (2, "usage error, missing credentials or authentication rejected (HTTP 401/403)"),
    ),
    "sweep": (
        (0, "pulled recent recordings then analyzed them (candidate moments "
            "listed, possibly zero; never a pass/fail and never a verdict)"),
        (2, "every listed recording failed to fetch (a vendor outage, not a "
            "sweep), a usage error, missing credentials, --allow-mono "
            "required, or a stack with no list endpoint and no explicit ids"),
    ),
    "vapi": (
        (2, "no subcommand given (see hotato scan --help)"),
    ),
    "vapi health": (
        (0, "pulled recent calls and wrote the health report; the Voice "
            "Stability Score is the measured share of dual-channel calls "
            "with zero critical incidents, times 100"),
        (2, "usage error, a missing API key (VAPI_API_KEY or hotato connect "
            "vapi), a malformed --last window, no calls in the window, every "
            "listed recording failed to fetch, or zero analyzable calls (no "
            "score is reported over zero calls)"),
    ),
    "retell": (
        (2, "no subcommand given (see hotato scan --help)"),
    ),
    "retell health": (
        (0, "pulled the given calls and wrote the health report; the Voice "
            "Stability Score is the measured share of dual-channel calls "
            "with zero critical incidents, times 100"),
        (2, "usage error, a missing API key (RETELL_API_KEY or hotato "
            "connect retell), every "
            "given recording failed to fetch, or zero analyzable calls (no "
            "score is reported over zero calls)"),
    ),
    "bland": (
        (2, "no subcommand given (see hotato scan --help)"),
    ),
    "bland health": (
        (0, "pulled recent calls and wrote the health report (Bland exports "
            "one mixed channel, so every call runs the measured-confidence "
            "mono path and reports into the best-effort mono observations "
            "block with its own counts)"),
        (2, "usage error, a missing API key (BLAND_API_KEY or hotato connect "
            "bland), a malformed --last window, no calls in the window, "
            "every listed recording failed to fetch, or zero analyzable "
            "calls (no score is reported over zero calls)"),
    ),
    "synthflow": (
        (2, "no subcommand given (see hotato scan --help)"),
    ),
    "synthflow health": (
        (0, "pulled recent calls and wrote the health report (Synthflow "
            "exports one mixed channel, so every call runs the "
            "measured-confidence mono path and reports into the best-effort "
            "mono observations block with its own counts)"),
        (2, "usage error, a missing API key (SYNTHFLOW_API_KEY or hotato "
            "connect synthflow), a missing model_id for the list step "
            "(SYNTHFLOW_MODEL_ID or hotato connect synthflow), a malformed "
            "--last window, no calls in the window, every listed recording "
            "failed to fetch, or zero analyzable calls (no score is "
            "reported over zero calls)"),
    ),
    "millis": (
        (2, "no subcommand given (see hotato scan --help)"),
    ),
    "millis health": (
        (0, "pulled recent calls and wrote the health report (Millis "
            "exports one mixed channel, so every call runs the "
            "measured-confidence mono path and reports into the best-effort "
            "mono observations block with its own counts)"),
        (2, "usage error, a missing API key (MILLIS_API_KEY or hotato "
            "connect millis), a malformed --last window, no calls in the "
            "window, every listed recording failed to fetch, or zero "
            "analyzable calls (no score is reported over zero calls)"),
    ),
    "twilio": (
        (2, "no subcommand given (see hotato scan --help)"),
    ),
    "twilio health": (
        (0, "pulled recent calls and wrote the health report; the Voice "
            "Stability Score is the measured share of dual-channel calls "
            "with zero critical incidents, times 100"),
        (2, "usage error, missing credentials (TWILIO_ACCOUNT_SID and "
            "TWILIO_AUTH_TOKEN, or hotato connect twilio), a malformed --last "
            "window, no calls in the window, every listed recording failed "
            "to fetch, or zero analyzable calls (no score is reported over "
            "zero calls)"),
    ),
    "telnyx": (
        (2, "no subcommand given (see hotato scan --help)"),
    ),
    "telnyx health": (
        (0, "pulled recent calls and wrote the health report; the Voice "
            "Stability Score is the measured share of dual-channel calls "
            "with zero critical incidents, times 100"),
        (2, "usage error, a missing API key (TELNYX_API_KEY or hotato "
            "connect telnyx), a malformed --last window, no calls in the "
            "window, every listed recording failed to fetch, or zero "
            "analyzable calls (no score is reported over zero calls)"),
    ),
    "elevenlabs": (
        (2, "no subcommand given (see hotato scan --help)"),
    ),
    "elevenlabs health": (
        (0, "pulled recent calls and wrote the health report (ElevenLabs "
            "exports one mixed channel, so every call runs the "
            "measured-confidence mono path and reports into the best-effort "
            "mono observations block with its own counts)"),
        (2, "usage error, a missing API key (ELEVENLABS_API_KEY or hotato "
            "connect elevenlabs), a malformed --last window, no calls in the "
            "window, every listed recording failed to fetch, or zero "
            "analyzable calls (no score is reported over zero calls)"),
    ),
    "cartesia": (
        (2, "no subcommand given (see hotato scan --help)"),
    ),
    "cartesia health": (
        (0, "pulled recent calls and wrote the health report (Cartesia "
            "exports one mixed channel, so every call runs the "
            "measured-confidence mono path and reports into the best-effort "
            "mono observations block with its own counts)"),
        (2, "usage error, a missing API key (CARTESIA_API_KEY or hotato "
            "connect cartesia), no agent id for the list step "
            "(CARTESIA_AGENT_ID, --agent-id, or name calls with --call-id), "
            "a malformed --last window, no calls in the window, every listed "
            "recording failed to fetch, or zero analyzable calls (no score "
            "is reported over zero calls)"),
    ),
    "report": (
        (0, "report written, every event was judged and passed, or scoring completed with --no-fail"),
        (1, "a scorable event failed"),
        (2, "usage error or unusable input (including an unreadable or "
            "schema-mismatched --trace file or incomplete coverage)"),
    ),
    "export": (
        (0, "exported, every event was judged and passed, or scoring completed with --no-fail"),
        (1, "a scorable event failed, or --max-response-gap latency SLA "
            "breached"),
        (2, "usage error or unusable input"),
    ),
    "demo": (
        (0, "ran (the battery fails by design; stays 0 unless --fail)"),
        (1, "with --fail, the real regression code -- this battery fails by "
            "design"),
    ),
    "diagnose": (
        (0, "no failing events (or, with --fleet, no failures clustered)"),
        (1, "failing events were diagnosed (or, with --fleet, clustered)"),
        (2, "unusable input (bad envelope, or with --fleet an empty/missing "
            "directory or a malformed member)"),
    ),
    "plan": (
        (0, "plan written (including refusals)"),
        (2, "unusable input or missing credentials"),
    ),
    "explain": (
        (0, "explained, nothing attributable (no failing/ambiguous events)"),
        (1, "explained: at least one attribution or refusal was produced"),
        (2, "usage error or unusable input (a bad candidate ref, a file that "
            "is not a hotato result, or an unreadable contract bundle)"),
    ),
    "contract": (
        (2, "no subcommand given (see hotato contract create --help or hotato contract verify --help)"),
    ),
    "contract create": (
        (0, "contract bundle written (scored immediately)"),
        (2, "refused: unusable input, a mono recording without --diarize, or "
            "a not-scorable moment; no bundle is written"),
    ),
    "contract verify": (
        (0, "verified: every contract's re-scored timing passes its policy, "
            "and every embedded assertion (if any) is PASS/INCONCLUSIVE"),
        (1, "at least one contract regressed (its re-scored timing no longer "
            "meets its policy pass_conditions) or is no longer scorable, OR "
            "at least one embedded assertion deterministically FAILed "
            "(reported as a separate dimension, never blended with timing)"),
        (2, "usage error, a directory with no contracts, a corrupt/"
            "unreadable contract.json, an unreadable --transcript file, or a "
            "malformed embedded assertions block"),
    ),
    "contract inspect": (
        (0, "contract printed"),
        (2, "usage error or an unreadable/corrupt contract.json"),
    ),
    "contract pack": (
        (0, "the bundle was packed into one deterministic .hotato archive "
            "with a sha256 manifest"),
        (2, "usage error, a bundle with no contract.json, or an existing "
            "--out without --force"),
    ),
    "contract unpack": (
        (0, "the archive was unpacked and every member verified against its "
            "sha256 manifest"),
        (2, "usage error, a corrupt/tampered archive (sha256 mismatch), an "
            "existing --out without --force, or a hostile archive (path "
            "traversal, a symlink or encrypted member, a duplicate or "
            "undeclared member, too many members, or a declared/actual "
            "decompressed size past --max-bytes)"),
    ),
    "baseline": (
        (2, "no subcommand given (see hotato prove --help)"),
    ),
    "baseline check": (
        (0, "every checked dimension stayed within its tolerance"),
        (1, "at least one dimension drifted beyond its tolerance"),
        (2, "usage error or unusable input: a malformed tolerance file, an "
            "unknown dimension, a result JSON that is not a run envelope, or "
            "a dimension with no measurements on a side (a refusal, never a "
            "silent pass)"),
    ),
    "record": (
        (2, "no subcommand given (see hotato record render --help or hotato record verify --help)"),
    ),
    "record render": (
        (0, "wrote failure-record.json, .md, .html, and .svg into --out; with "
            "--all, wrote index.json/index.md plus one sha256-<hex>/ child "
            "record per non-passing unit (an all-pass source writes a "
            "zero-record index and no child, never a fabricated failure)"),
        (2, "usage error or unusable input: a source that is not a hotato "
            "result, a selector matching zero or several failing results, an "
            "all-pass source without --all (no failure to record), a "
            "SOURCE#selector combined with --all, a duplicate unit id, or a "
            "field the share-safe projection refuses"),
    ),
    "record verify": (
        (0, "the record is valid: schema/oracle invariants, content address, "
            "the deterministic-gate authority wall, the reproduction "
            "contract, reliability semantics, and the share-safe privacy "
            "profile all hold (and, with --evidence-root, every evidence file "
            "re-hashed to its recorded digest)"),
        (2, "the record is malformed, tampered (content-address or evidence "
            "digest mismatch), unsafe (an absolute or traversing path), or "
            "missing a required evidence file under --evidence-root"),
    ),
    "compare": (
        (0, "compared (measures, does not gate by default)"),
        (1, "with --fail-on-worse, the result is regressed or worse"),
        (2, "usage error, unusable input, or a not-scorable side"),
    ),
    "check": (
        (0, "the recording was analyzed (incidents listed, possibly zero, and "
            "the report written), scoring completed with --no-fail (recordings "
            "not judged are named on stderr), or the no-argument quick start was printed"),
        (1, "with --fail-on LEVEL, an incident at or above that level "
            "(critical or warning) was found; check WAV failed the score of one "
            "moment (--onset, --score-yield --out or --format csv; default expectation: "
            "yield); or --explain produced an attribution or refusal"),
        (2, "usage error or unusable input (an unreadable file, a bad "
            "--cost-config, a FLAC/Ogg/Opus/mp3/m4a with no ffmpeg on PATH, or a "
            "two-channel recording the input-health gate refuses -- "
            "identical channels or a silent channel, as in hotato check --trust-only), "
            "cross-channel leakage when gating a verdict, a recording not "
            "clear enough to judge in which nothing was found (the report is "
            "still written; with --fail-on, nothing at that level) or which "
            "passed its --onset or --out score, or, on a "
            "FOLDER with --fail-on, any file that could not be analysed or "
            "judged (named on stderr), even when the others are clean"),
    ),
    "scan": (
        (0, "scanned: one recording's candidate moments were listed (with or "
            "without candidates; the count is reported), or a directory's "
            "folder health report was written (refused files listed with "
            "their reasons, never scored)"),
        (1, "folder mode with --against and --fail-on-worse: at least one "
            "call is worse than in the earlier run"),
        (2, "usage error, unreadable input (--stereo mode), a directory "
            "with no call recordings, failed or empty platform pull, or an unusable --against (not a scan "
            "envelope or folder, no matching names, or a matched call not judged)"),
    ),
    "pin": (
        (0, "pinned: the incident became a portable .hotato contract bundle "
            "(the bundle dir and the prove command are printed)"),
        (2, "refused with the reason and no artifact: a malformed ref, an "
            "unknown autopsy id (no stored envelope), a rank out of range, "
            "a missing or changed source recording, a mono-derived incident "
            "(contracts require the two-channel deterministic path), an "
            "incident kind with no yield/hold decision to pin, or a moment "
            "that is not scorable"),
    ),
    "trust": (
        (0, "the recording is eligible for scan (the input-health report is printed; "
            "never a turn-taking verdict)"),
        (2, "NOT SCORABLE (mono, identical channels, or a silent required "
            "channel -- the report names the reason and the next step), a usage "
            "error, or unreadable input"),
    ),
    "analyze": (
        (0, "ran (candidate moments listed across the folder, possibly zero; "
            "never a pass/fail and never a verdict)"),
        (2, "usage error (not a folder) or an IO error reading the folder"),
    ),
    "prove": (
        (0, "every check you activated passed (contracts, suite, "
            "before/after, gauntlet -- whichever flags you passed)"),
        (1, "at least one check failed or regressed"),
        (2, "usage error (no check activated, an incomplete flag pair, "
            "unusable input) or INCONCLUSIVE (a check refused or came back "
            "inconclusive and none failed) -- 'could not tell' is never "
            "green"),
    ),
    "candidate": (
        (2, "no subcommand given (see hotato prove --help)"),
    ),
    "candidate hash": (
        (0, "computed the candidate config hash (printed; optionally saved the "
            "canonicalized config); pass it to hotato prove "
            "--candidate-config-hash"),
        (2, "usage error (neither --config nor --provider/--assistant, an "
            "unknown provider, a missing API key, an unreadable config file) or "
            "a network/HTTP error fetching the live config"),
    ),
    "candidate verify": (
        (0, "the candidate configuration is unchanged: its recomputed hash "
            "matches --expect, so a candidate_revision proof over this run "
            "holds"),
        (1, "drift: the recomputed hash does not match --expect; a "
            "candidate_revision proof over this run is void"),
        (2, "usage error (an unknown provider, a missing API key, a missing "
            "--expect) or a network/HTTP error fetching the live config"),
    ),
    "investigate": (
        (0, "the recording is candidate-eligible: trust + scan ran and "
            "candidates (if any) were persisted; a real yield/hold VERDICT "
            "may still be refused (K6) -- see verdict_status"),
        (2, "usage error (neither SOURCE nor --stack/--call-id, both given, "
            "a bad channel/--min-gap flag, a missing credential, or an "
            "unreadable state file), or the recording is NOT SCORABLE at all"),
    ),
    "describe": (
        (0, "manifest printed"),
    ),
    "badge": (
        (0, "the badge JSON was written and the README snippet printed (a "
            "failing result still exits 0: the badge shows it red)"),
        (2, "usage error, an unreadable or unrecognised result file, or no "
            "raw URL (not a GitHub remote; pass --url)"),
    ),
    "init": (
        (0, "wired the turn-taking checks into the repo (bare, --stack, --ci, "
            "--dry-run; existing files are reported and skipped, never "
            "overwritten), scaffolded the auto-detected starter kit (--auto), "
            "or registered hotato with the project's coding agents (--agents)"),
        (2, "an unknown --stack or --ci, an AGENTS.md hotato section with a "
            "begin marker and no end marker, --auto detected neither a "
            "framework nor a recording, or a destination file already exists "
            "without --force (--auto and the subcommands)"),
    ),
    "init starter": (
        (0, "scaffolded the starter kit (CI gate, hotato.yaml, "
            "contracts/, reports/) to --out"),
        (2, "usage error (unknown --stack), or a destination file already "
            "exists without --force"),
    ),
    "init ci": (
        (0, "wrote the turn-taking gate config for --system to --out"),
        (2, "usage error (unknown --system), or the destination file already "
            "exists without --force"),
    ),
    "pr": (
        (2, "no subcommand given (see hotato pr comment --help)"),
    ),
    "pr comment": (
        (0, "rendered the pull-request comment Markdown (to --out, or to "
            "stdout); the verdict it reports never changes this exit code"),
        (2, "usage error: an unreadable RESULT, or one that is not a suite "
            "run, test run, or contract verification result"),
    ),
    "gauntlet": (
        (0, "the bundled turn-taking stress suite ran and every case cleared"),
        (1, "the bundled suite ran and a case did not clear (the scorer "
            "disagreed with a ground-truth label)"),
        (2, "usage error, unusable bundled suite data, or an unwritable --out"),
    ),
    "gauntlet badge": (
        (0, "the Gauntlet N/M badge SVG was rendered from a fresh suite run"),
        (2, "usage error, unusable bundled suite data, or an unwritable --out"),
    ),
}


def _exit_codes_epilog(key: str) -> str:
    """Render the ``Exit codes:`` line for subcommand ``key`` from the single
    ``_EXIT_CODES`` source of truth, so the CLI --help text and `hotato
    describe`'s manifest can never say something different."""
    parts = ", ".join(f"{code} = {desc}" for code, desc in _EXIT_CODES[key])
    return f"Exit codes: {parts}."


def _add_format_arg(parser, *, choices=("json", "text"), default="text",
                    help="output format (default text)") -> None:
    """Shared ``--format`` flag (audit finding #6). The common case (text
    default, json/text choices, the standard help) is a bare
    ``_add_format_arg(parser)``; callers with a different choice set / default /
    help pass them explicitly. ``choices`` is materialized to a list so argparse
    membership, the ``--help`` metavar, and ``hotato describe``'s manifest are
    byte-identical to the inline ``add_argument`` this replaces."""
    parser.add_argument("--format", default=default, choices=list(choices),
                        help=help)


def _add_brief_arg(parser, what: str) -> None:
    """Shared ``--brief`` flag for check, pin and prove: a few short lines of
    text output (the verdict and what to do next) instead of the full
    rendering. Text output only; ``--format json`` is unchanged."""
    parser.add_argument("--brief", action="store_true",
                        help=f"print {what} in a few short lines (text output "
                             "only; --format json is unchanged)")


def _add_cred_args(parser) -> None:
    """The shared credential flags for connect/pull/sweep. Each falls back to
    ~/.hotato/connections.json then the stack's environment variable, so after
    `hotato connect` they are optional."""
    parser.add_argument("--api-key", default=None,
                        help="vendor API key (vapi/retell/telnyx/bland/"
                             "elevenlabs/synthflow/millis/cartesia); else the "
                             "connection or the stack's env var")
    parser.add_argument("--account-sid", default=None,
                        help="[twilio] Account SID (else the connection or "
                             "TWILIO_ACCOUNT_SID)")
    parser.add_argument("--auth-token", default=None,
                        help="[twilio] Auth Token (else the connection or "
                             "TWILIO_AUTH_TOKEN)")
    parser.add_argument("--model-id", default=None,
                        help="[synthflow] model id required by its list endpoint "
                             "(else the connection or SYNTHFLOW_MODEL_ID)")
    parser.add_argument("--agent-id", default=None,
                        help="[cartesia] agent id required by its list endpoint "
                             "(else the connection or CARTESIA_AGENT_ID); "
                             "[elevenlabs] list one agent's conversations only "
                             "(else the connection or ELEVENLABS_AGENT_ID)")
    parser.add_argument("--base-url", default=None,
                        help="[millis] regional API base (else the connection or "
                             "the US default)")


def _timing_text(v: dict) -> str:
    tty, tov = v["seconds_to_yield"], v["talk_over_sec"]
    return (f"did_yield={v['did_yield']} "
            f"seconds_to_yield={'n/a' if tty is None else f'{tty:.2f}s'} "
            f"talk_over={'n/a' if tov is None else f'{tov:.2f}s'}")


def _emit(env: dict, fmt: str, *, code=None) -> None:
    if fmt == "json":
        print(_errors.safe_json_dumps(with_process_exit_code(env), indent=2))
        return
    # human-readable summary
    s = env["summary"]
    head = (
        f"hotato [{env['mode']}] stack={env['stack']} "
        f"offline={env['offline']}"
    )
    print(head)
    n_not_scorable = s.get("not_scorable", 0)
    counts = f"failed={s['failed']}"
    if n_not_scorable:
        counts += f", not_scorable={n_not_scorable}"
    # The pass RATE is over the SCORABLE events only (passed + failed). A
    # not-scorable event is an input problem, excluded from both sides of the
    # ratio, so it never silently deflates the headline. It is reported
    # separately in the counts above.
    n_scorable = s["passed"] + s["failed"]
    print(f"  {s['passed']}/{n_scorable} events pass  ({counts})")
    for e in env["events"]:
        v = e["verdict"]
        if e.get("scorable") is False:
            # An input problem, never an agent verdict: no PASS, no FAIL.
            print(f"  [NOT SCORABLE] {e['event_id']}")
            print(f"         reason: {e['not_scorable_reason']}")
            if e.get("signal_check"):
                print(f"         measured all the same: {_timing_text(v)}")
            continue
        mark = "PASS" if v["passed"] else "FAIL"
        print(f"  [{mark}] {e['event_id']}: {_timing_text(v)}")
        for fault in (e.get("signal_check") or {}).get("faults") or []:
            print(f"         WARNING: {fault['message']}")
        pause = (e.get("signals") or {}).get("pause")
        if pause:
            print(f"         not counted as a yield: the agent {pause_text(pause)}")
        # Non-fatal channel-mapping caveat (a suspected caller/agent SWAP): the
        # event still scored, but the mapping is unconfirmed. Printed as a caveat
        # under the verdict, never as a failure. --confirm-channels suppresses it.
        cav = e.get("channel_mapping_caveat")
        if cav:
            print(f"         caveat: {cav['reason']}")
            print(f"            {cav['hint']}")
        if not v["passed"] and e.get("fix"):
            fx = e["fix"]
            print(f"         fix[{fx['fix_class']}]: {fx['title']}")
            if fx["fix_class"] == "config" and fx.get("knob"):
                print(f"            knob: {fx['knob']['parameter']}")
                print(f"            move: {fx['knob']['direction']}")
            elif fx["fix_class"] == "engagement-control" and fx.get("pointer"):
                print(f"            -> {fx['pointer']['layer']}")
    if env.get("funnel"):
        print("  note: one sensitivity setting cannot fix both failing calls; "
              "docs/FIX.md lists what to try per platform.")
    if env.get("transcript"):
        _print_transcript_panel(env["transcript"])
    # The envelope exit_code is schema-frozen to 0|1 and reflects the 2.7
    # failure bit. When the process-level code differs (incomplete coverage
    # maps to exit 2), printing only the envelope code would mislead.
    pec = process_exit_code(env) if code is None else code
    if pec != env["exit_code"]:
        print(f"  process_exit_code={pec}")
    else:
        print(f"  exit_code={env['exit_code']}")


# --------------------------------------------------------------------------- #
# --transcribe: the --format text panel for the ``transcript`` envelope key
# core.run_single attaches (opt-in, CONTEXT ONLY -- see
# core._attach_transcript_context / hotato.transcribe for the seam itself and
# its honesty invariants). Nothing here touches scoring; this only renders a
# key that is already present in ``env`` by the time ``_emit`` sees it.
# --------------------------------------------------------------------------- #

_TRANSCRIPT_PANEL_MAX_CHARS = 400


def _print_transcript_panel(block: dict) -> None:
    """The --format text panel: short, clearly labelled 'context, not scored'
    so it can never be mistaken for a verdict. Full text/segments are always
    available in --format json; this is a terminal-sized preview."""
    print()
    print("  Transcript (context, not scored):")
    text = block.get("text") or ""
    if not text:
        print("    (no speech detected)")
    else:
        shown = text if len(text) <= _TRANSCRIPT_PANEL_MAX_CHARS else (
            text[:_TRANSCRIPT_PANEL_MAX_CHARS].rstrip() + "..."
        )
        print(f"    {shown}")
    print(
        f"    model={block.get('model')} device={block.get('device')} "
        "-- never affects the verdict above; see --format json for the full "
        "transcript"
    )
    cache = block.get("cache") or {}
    if cache:
        tag = "cached" if cache.get("cached") else "fresh"
        print(f"    transcript cache: {tag} (cache_key={cache.get('cache_key')})")
        drift = cache.get("drift")
        if drift:
            print(
                f"    DRIFT: fresh re-transcription differs from the cached "
                f"baseline (cached_sha256={drift.get('cached_sha256')} "
                f"fresh_sha256={drift.get('fresh_sha256')})"
            )


def _score_exit(env, no_fail, *, list_unjudged=False, local_names=None):
    # Only completed scores reach here. Usage and I/O errors still exit 2.
    # ``local_names``: the console names for a single recording whose shared
    # copy is labelled "recording" (stderr only; never written to a file).
    if no_fail:
        names = []
        for event in env["events"]:
            if event.get("scorable") is False:
                sides = event.get("audio_provenance", {}).get("sides", [])
                # Missing suite audio has no provenance. Use its scenario id.
                names.extend([side["path"] for side in sides if side.get("path")]
                             or list(local_names or ()) or [event["event_id"]])
        if names:
            print("hotato: --no-fail: not judged: " + ", ".join(map(repr, names)), file=sys.stderr)
        return 0
    if list_unjudged:
        for event in env["events"]:
            if event.get("scorable") is False:
                print(f"NOT SCORABLE {event['event_id']}: {event['not_scorable_reason']}", file=sys.stderr)
    return process_exit_code(env)


def _channels_confirmed(args) -> bool:
    """The user confirmed which channel is the caller: --confirm-channels, or by
    naming it with --caller-channel."""
    return bool(getattr(args, "confirm_channels", False)
                or getattr(args, "channel_explicit", False))


def _cmd_run(args) -> int:
    backend = getattr(args, "backend", "energy")
    # A battery runs on an explicit --suite, OR on --scenarios and --audio given
    # together without it: that is the exact command `fixture create` emits in
    # its own `next` field (and documents in this command's epilog and
    # docs/BAD-CALL-TO-CI.md) -- it must not need a bare --suite bolted on.
    suite_mode = bool(args.suite) or bool(args.scenarios and args.audio)
    # Conflicting inputs: a battery run scores multiple labelled scenarios and
    # silently ignoring a single recording passed alongside it would mislead.
    # Reject the combination up front (clean usage error -> exit 2) rather than
    # quietly dropping the user's file.
    if suite_mode and (args.stereo or args.caller or args.agent or getattr(args, "mono", None)):
        raise ValueError(
            "--suite (or --scenarios/--audio together) runs a labelled battery "
            "and cannot be combined with a single recording (--stereo / --caller "
            "/ --agent / --mono). Run one or the other."
        )
    if suite_mode and getattr(args, "transcribe", False):
        raise ValueError(
            "--transcribe works on a single recording; drop --suite (and/or "
            "--scenarios/--audio) and pass --stereo (or --mono --diarize)"
        )
    if suite_mode and getattr(args, "snr_gate_db", None) is not None:
        raise ValueError(
            "--snr-gate-db works on a single recording; drop --suite (and/or "
            "--scenarios/--audio) and pass --stereo, or --caller and --agent"
        )
    if args.dump_frames:
        if suite_mode:
            raise ValueError(
                "--dump-frames works on a single recording; drop --suite (and/or "
                "--scenarios/--audio) and pass --stereo, or --caller and --agent"
            )
        dump = dump_frames_for_input(
            stereo=args.stereo,
            caller=args.caller,
            agent=args.agent,
            aligned=getattr(args, "aligned", False),
            caller_channel=args.caller_channel,
            agent_channel=args.agent_channel,
            onset_sec=args.onset,
        )
        _atomic_write_json(args.dump_frames, dump)
        print(
            f"wrote per-frame evidence ({len(dump['frames'])} frames) to "
            f"{args.dump_frames}",
            file=sys.stderr,
        )
    if suite_mode:
        # The bundled battery is the ENERGY reference: it always scores with energy
        # so the golden numbers stay byte-stable, regardless of --backend.
        env = _score_suite(
            suite=args.suite or SUITE_ID,
            stack=args.stack,
            scenarios_dir=args.scenarios,
            audio_dir=args.audio,
            caller_channel=args.caller_channel,
            agent_channel=args.agent_channel,
            echo_gate=getattr(args, "echo_gate", False),
        )
        if backend != "energy":
            print(_SUITE_ENERGY_ONLY_NOTE, file=sys.stderr)
        # Keep stdout (and the JSON envelope) byte-for-byte the same; the self-test
        # framing goes to stderr so the hero output and machine output are untouched.
        if not args.scenarios and not args.audio:
            print(_SELF_TEST_NOTE, file=sys.stderr)
    else:
        # Energy stays the default and is passed as cfg=None (byte-identical to the
        # reference path). A non-energy backend is an explicit, opt-in cross-check
        # applied to BOTH channels; if its extra is missing this raises a clean
        # BackendUnavailable that main() surfaces as exit code 2 (never a fallback).
        cfg = None
        if backend != "energy":
            cfg = ScoreConfig(
                caller_vad=VADParams(backend=backend),
                agent_vad=VADParams(backend=backend),
            )
        # The transcript cache is only built when --transcribe is actually
        # requested, so a purely-timing run never touches ~/.hotato -- exactly
        # like the rubric judge/cache only being built when a rubric lane
        # exists.
        transcribe_on = getattr(args, "transcribe", False)
        transcribe_cache = None
        if transcribe_on and not getattr(args, "no_transcribe_store", False):
            transcribe_cache = _build_transcribe_cache(args)
        env = run_single(
            stereo=args.stereo,
            caller=args.caller,
            agent=args.agent,
            aligned=getattr(args, "aligned", False),
            mono=getattr(args, "mono", None),
            caller_channel=args.caller_channel,
            agent_channel=args.agent_channel,
            channel_map_confirmed=_channels_confirmed(args),
            # K6: the `hotato run` COMMAND is a load-bearing verdict surface, so
            # it routes the stereo verdict through the channel-mapping
            # verdict-eligibility gate (a swapped/high-crosstalk recording refuses
            # instead of passing). Raw-measurement callers that gate themselves
            # (e.g. contract re-scoring) keep the default-off engine behavior.
            gate_verdict_eligibility=True,
            snr_gate_db=getattr(args, "snr_gate_db", None),
            onset_sec=args.onset,
            expect=args.expect,
            stack=args.stack,
            max_talk_over_sec=args.max_talk_over,
            max_time_to_yield_sec=args.max_time_to_yield,
            cfg=cfg,
            echo_gate=getattr(args, "echo_gate", False),
            diarize=getattr(args, "diarize", False),
            diarizer=getattr(args, "diarizer", "pyannote"),
            caller_speaker=getattr(args, "caller_speaker", None),
            agent_speaker=getattr(args, "agent_speaker", None),
            egress_opt_in=getattr(args, "egress_opt_in", False),
            transcribe=transcribe_on,
            transcribe_model=getattr(args, "transcribe_model", "base.en"),
            transcribe_device=getattr(args, "transcribe_device", "auto"),
            transcribe_cache=transcribe_cache,
            transcribe_no_cache=bool(getattr(args, "no_transcribe_cache", False)),
        )
    code = _score_exit(env, args.no_fail)
    _emit(env, args.format, code=code)
    return code


def _cmd_setup(args) -> int:
    return _capture.run_setup(args.stack)


def _cmd_connect(args) -> int:
    return _capture.run_connect(
        args.stack,
        api_key=args.api_key,
        account_sid=args.account_sid,
        auth_token=args.auth_token,
        model_id=args.model_id,
        agent_id=args.agent_id,
        base_url=args.base_url,
        no_verify=args.no_verify,
        fmt=args.format,
    )


def _cmd_sweep(args) -> int:
    return _capture.run_sweep(
        args.stack,
        ids=args.call_id or None,
        since=args.since,
        limit=args.limit,
        dir=args.dir,
        out=args.out,
        allow_mono=args.allow_mono,
        demo=args.demo,
        top=args.top,
        audio_top=args.audio_top,
        pre=args.pre,
        post=args.post,
        min_gap=args.min_gap,
        no_open=args.no_open,
        api_key=args.api_key,
        account_sid=args.account_sid,
        auth_token=args.auth_token,
        model_id=args.model_id,
        agent_id=args.agent_id,
        base_url=args.base_url,
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
        fmt=args.format,
        notify=args.notify,
    )


def _load_base_envelope(path: str) -> dict:
    """Load a previous envelope JSON for --base. Anything that is not a hotato
    envelope is a clean usage error (exit 2), never a silent no-op diff."""
    with _open_regular(path, "r", encoding="utf-8") as fh:
        base = json.load(fh)
    if not (isinstance(base, dict) and base.get("tool") == "hotato"
            and base.get("kind") != "frame-dump"
            and isinstance(base.get("events"), list)):
        raise ValueError(
            f"--base {path!r} is not a hotato envelope JSON. Save one with: "
            "hotato run --suite barge-in --format json > base.json"
        )
    return base


_ALIGNED_HELP = (
    "[with --caller and --agent] say that both recordings start at the same "
    "instant. Without it, two recordings whose lengths differ by more than "
    "0.5 s are refused, because a start offset would be read as the agent's "
    "timing")


def _protect_report(path, args, recordings=()):
    """Do not turn an input (including an alias) into a report."""
    from .scanfolder import AUDIO_EXTS

    _errors.refuse_over_input(path)     # names the file when this command reads it
    if path.lower().endswith(AUDIO_EXTS) or os.path.realpath(path).lower().endswith(AUDIO_EXTS):
        raise ValueError("--out cannot replace a recording")
    if os.path.isdir(path):
        raise ValueError("--out must name a file, not a directory")
    if not os.path.isfile(path):
        return  # a new file, or a device such as /dev/stdout
    for key in ("recording", "stereo", "caller", "agent", "cost_config",
                "trace", "otel", "base", "before", "after", "before_caller",
                "before_agent", "after_caller", "after_agent"):
        src = getattr(args, key, None)
        if isinstance(src, str) and os.path.exists(src) and os.path.samefile(src, path):
            raise ValueError("--out cannot replace an input file")
    if any(os.path.samefile(src, path) for src in recordings if os.path.exists(src)):
        raise ValueError("--out cannot replace a recording")
    # open-ok: isfile() above has ruled out a pipe or device
    with open(path, "rb") as existing:
        header = existing.read(12)
    if (header.startswith((b"RIFF", b"RF64", b"fLaC", b"OggS", b"ID3"))
            or header[4:8] == b"ftyp"):
        raise ValueError("--out cannot replace a recording")


def _report_destination(args, name, recordings=()):
    path = args.out
    if os.path.isdir(path) or path.endswith(("/", os.sep)):
        path = os.path.join(path, os.path.basename(name))
    _protect_report(path, args, recordings)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    return path


def _cmd_report(args) -> int:
    from . import report as _report

    # --suite is the bundled self-test battery; combining it with one recording
    # would silently drop the file, so reject the mix (clean usage error -> 2).
    if args.suite and (args.stereo or args.caller or args.agent):
        raise ValueError(
            "--suite renders the bundled self-test battery and cannot be combined "
            "with a single recording (--stereo / --caller / --agent). Run one or "
            "the other."
        )
    base = _load_base_envelope(args.base) if args.base else None
    base_label = os.path.basename(args.base) if args.base else None
    # An optional voice trace is loaded here (import inside the function so
    # report.py never imports hotato.trace -- that would be a circular import)
    # and handed to the report builder purely as CONTEXT; it is never scored.
    trace = None
    if args.trace and args.otel:
        raise ValueError(
            "--trace and --otel both attach a voice trace; pass one of them")
    if args.trace:
        from . import trace as _trace
        trace = _trace.load_voice_trace_jsonl(args.trace)
    elif args.otel:
        from . import trace as _trace
        trace = _trace.load_otel_trace(args.otel)
    out = args.out
    if out is None:
        out = "hotato-report.md" if args.format == "md" else "hotato-report.html"
    if getattr(args, "check_copy", False):
        from . import handoff
        out = _report_destination(args, "hotato-report." + args.format)
        if args.embed_audio:
            if args.format != "html":
                raise ValueError("audio requires HTML, not Markdown")
            if not args.explicit_audio:
                print("warning: --embed-audio is deprecated; use --include-audio", file=sys.stderr)
            out = handoff.contains_audio_name(out)
            _protect_report(out, args)
            print("contains audio, not for sharing", file=sys.stderr)
        else:
            # raw trace text and metadata can hold speech or local paths
            trace = handoff.timing_only_trace(trace)
            base = base_label = None
    if args.suite:
        env = _report.write_report(
            out,
            fmt=args.format,
            embed_audio=args.embed_audio,
            base=base,
            base_label=base_label,
            trace=trace,
            suite=args.suite,
            stack=args.stack,
            scenarios_dir=args.scenarios,
            audio_dir=args.audio,
        )
    else:
        if not (args.stereo or (args.caller and args.agent)):
            raise ValueError(
                "provide --stereo FILE, or both --caller FILE and --agent FILE, "
                "or --suite to render the bundled battery"
            )
        options = dict(
            base=base, base_label=base_label, trace=trace,
            stereo=args.stereo,
            caller=args.caller,
            agent=args.agent,
            aligned=getattr(args, "aligned", False),
            caller_channel=args.caller_channel,
            agent_channel=args.agent_channel,
            onset_sec=args.onset,
            expect=args.expect,
            stack=args.stack,
            max_talk_over_sec=args.max_talk_over,
            max_time_to_yield_sec=args.max_time_to_yield,
        )
        if getattr(args, "check_copy", False):
            options["hide_source"] = True
            if args.format == "md":
                page, env = _report.build_report_md(**options)
            else:
                page, env = _report.build_report_html(embed_audio=args.embed_audio, **options)
            if args.embed_audio:
                page = handoff.label_audio_view(page)
            else:
                handoff.require_audio_free(page)
            _atomic_write_text(out, page)
        else:
            env = _report.write_report(out, fmt=args.format, embed_audio=args.embed_audio, **options)
    kind = ("self-contained HTML report" if args.format == "html"
            else "markdown report")
    print(
        f"wrote {kind} ({env['summary']['events']} events) to {out}",
        file=sys.stderr,
    )
    if args.embed_audio:
        # Embedding grows the file by roughly the audio size; state the total
        # plainly so nobody ships a page they have not sized.
        size = os.path.getsize(out)
        print(f"report size: {size} bytes ({size / 1048576.0:.1f} MB) "
              f"with audio embedded", file=sys.stderr)
    local_names = None
    if getattr(args, "check_copy", False):
        local_names = [n for n in (args.stereo, args.caller, args.agent) if n]
    return _score_exit(env, args.no_fail, list_unjudged=True, local_names=local_names)


def _cmd_export(args) -> int:
    from . import export as _export

    if args.suite and (args.stereo or args.caller or args.agent):
        raise ValueError(
            "--suite exports the bundled self-test battery and cannot be "
            "combined with a single recording (--stereo / --caller / --agent). "
            "Run one or the other."
        )
    if not args.suite and not (args.stereo or (args.caller and args.agent)):
        raise ValueError(
            "provide --stereo FILE, or both --caller FILE and --agent FILE, "
            "or --suite to export the bundled battery"
        )
    if getattr(args, "check_copy", False):
        for name in ("events.csv", "frames.csv", "envelope.json"):
            _protect_report(os.path.join(args.out, name), args)
    res = _export.run_export(
        hide_source=getattr(args, "check_copy", False), out_dir=args.out,
        stereo=args.stereo,
        caller=args.caller,
        agent=args.agent,
        aligned=getattr(args, "aligned", False),
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
        onset_sec=args.onset,
        expect=args.expect,
        stack=args.stack,
        suite=args.suite,
        scenarios_dir=args.scenarios,
        audio_dir=args.audio,
        max_talk_over_sec=args.max_talk_over,
        max_time_to_yield_sec=args.max_time_to_yield,
        max_response_gap_sec=args.max_response_gap,
    )
    print(
        f"wrote {res['events_rows']} event rows to {res['paths']['events']}, "
        f"{res['frames_rows']} frame rows to {res['paths']['frames']}, "
        f"and the envelope to {res['paths']['envelope']}",
        file=sys.stderr,
    )
    d = res["latency_summary"]["response_gap_sec"]
    if d:
        print(f"response gap: mean {d['mean']:.2f}s median {d['median']:.2f}s "
              f"p90 {d['p90']:.2f}s p95 {d['p95']:.2f}s (n={d['n']})",
              file=sys.stderr)
    sla = res["latency_sla"]
    if sla["bound_sec"] is not None:
        observed = (f'{sla["observed_p95_sec"]:.2f}s'
                    if sla["observed_p95_sec"] is not None else "no measurements")
        verdict = "not judged" if sla["passed"] is None else "pass" if sla["passed"] else "fail"
        print(f"latency SLA: p95 response gap {observed} vs bound "
              f"{sla['bound_sec']:.2f}s ({verdict})", file=sys.stderr)
    local_names = None
    if getattr(args, "check_copy", False):
        local_names = [n for n in (args.stereo, args.caller, args.agent) if n]
    code = _score_exit(res["env"], args.no_fail, list_unjudged=True, local_names=local_names)
    if not args.no_fail and sla["passed"] is False:
        return 1
    return code


def _try_open(path: str, *, hint_file=None) -> None:
    """Best-effort: open the report in a browser. Never crash if headless; on a
    clearly-headless machine, or when ``$HOTATO_NO_BROWSER`` or ``$CI`` is set
    (the same rule ``hotato ui`` follows), just print the path. The
    fallback hint prints to ``hint_file`` (stdout when None); ``--format json``
    callers pass ``sys.stderr`` so stdout carries exactly one JSON document."""
    from ._browser import browser_disabled

    abspath = os.path.abspath(path)
    headless = browser_disabled() or (
        sys.platform.startswith("linux")
        and not os.environ.get("DISPLAY")
        and not os.environ.get("WAYLAND_DISPLAY")
    )
    if not headless:
        try:
            import webbrowser

            if webbrowser.open("file://" + _browser_readable_target(abspath)):
                return
        except Exception:
            pass
    print(f"open it in your browser to see the per-event timelines: {abspath}",
          file=sys.stdout if hint_file is None else hint_file)


def _browser_readable_target(abspath: str) -> str:
    """Return a path the default browser can actually read.

    A snap-confined default browser (Ubuntu ships Chromium and Firefox as
    snaps) can read non-hidden files under $HOME but not files elsewhere --
    notably the system temp dir, where ``file://`` opens to "file not found",
    and ``webbrowser.open`` still reports success so no fallback fires. If
    ``abspath`` is not somewhere such a browser can reach, stage a copy under a
    non-hidden $HOME directory and return that; otherwise return it unchanged."""
    if not sys.platform.startswith("linux"):
        return abspath
    home = os.path.realpath(os.path.expanduser("~"))
    if not home or not os.path.isdir(home):
        return abspath
    real = os.path.realpath(abspath)
    if real == home or real.startswith(home + os.sep):
        first = os.path.relpath(real, home).split(os.sep)[0]
        if not first.startswith("."):  # non-hidden path under $HOME: readable
            return abspath
    try:
        import shutil

        dest_dir = os.path.join(home, "hotato-open")
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, os.path.basename(abspath))
        shutil.copyfile(abspath, dest)
        return dest
    except Exception:
        return abspath


# --- the guarded fix ladder (read-only phase): diagnose -> inspect -> plan ---

def _load_envelope_for(path: str, flag: str) -> dict:
    """Load an envelope JSON for diagnose/plan; anything else (a frame dump,
    a benchmark result, a compare result, arbitrary JSON) is a clean usage
    error (exit 2). A run envelope carries no ``kind`` key."""
    with _open_regular(path, "r", encoding="utf-8") as fh:
        env = json.load(fh)
    if not (isinstance(env, dict) and env.get("tool") == "hotato"
            and env.get("kind") is None
            and isinstance(env.get("events"), list)):
        raise ValueError(
            f"{flag} {path!r} is not a hotato run envelope JSON (frame dumps, "
            "benchmark results, and compare results are not run envelopes). "
            "Save one with: hotato run --suite barge-in --format json > "
            "result.json"
        )
    return env


def _cmd_diagnose(args) -> int:
    from . import diagnose as _diagnose

    # --fleet DIR: cross-run failure clustering over a folder of envelopes.
    # A clean exit-2 refusal (empty dir / no envelopes / a malformed member)
    # is raised as ValueError and handled at the CLI boundary; never a crash.
    if getattr(args, "fleet", None):
        result = _diagnose.scan_fleet(args.fleet)
        if args.format == "json":
            print(_errors.safe_json_dumps(result, indent=2))
        else:
            print(_diagnose.render_fleet_text(result))
        # 0 = no failures anywhere, 1 = failures were clustered.
        return 1 if result["failures"] else 0

    if not args.envelope:
        raise ValueError(
            "hotato check --diagnose needs a RESULT.json envelope (hotato run --suite barge-in --format "
            "json > result.json), or --fleet DIR to cluster a folder of them"
        )
    env = _load_envelope_for(args.envelope, "diagnose")
    diagnosis = _diagnose.diagnose_envelope(env, source=args.envelope)
    if args.format == "json":
        print(_errors.safe_json_dumps(diagnosis, indent=2))
    else:
        print(_diagnose.render_text(diagnosis))
    # 0 = nothing failed, 1 = failing events were diagnosed, 2 = unusable input.
    return 1 if diagnosis["battery"]["failed"] else 0


def _cmd_plan(args) -> int:
    from . import diagnose as _diagnose
    from . import fixplan as _fixplan
    from . import inspectcfg as _inspectcfg

    # The result JSON arrives either as the positional argument
    # (hotato check --fix-plan result.json) or as --run result.json; exactly one.
    if args.result_json and args.run and args.result_json != args.run:
        raise ValueError(
            "two different result files were given (positional "
            f"{args.result_json!r} and --run {args.run!r}); pass one"
        )
    run_path = args.run or args.result_json
    if not run_path:
        raise ValueError(
            "provide the finished run to plan from: hotato check --fix-plan result.json "
            "(or --run result.json). Save one with: hotato run --suite "
            "barge-in --format json > result.json"
        )
    env = _load_envelope_for(run_path, "plan input")
    diagnosis = _diagnose.diagnose_envelope(env, source=run_path)

    inspected = None
    target_info = {}
    has_target = bool(args.assistant_id or args.agent_id or args.config)
    if has_target:
        if args.stack == "twilio":
            raise ValueError(
                "Twilio carries the audio but has no turn-taking agent "
                "config to inspect; point the target flag at the stack that "
                "runs the agent (--stack vapi|retell|livekit|pipecat)"
            )
        if not args.stack or args.stack == "generic":
            raise ValueError(
                "a target flag (--assistant-id / --agent-id / --config) needs "
                "--stack vapi|retell|livekit|pipecat so plan knows how to "
                "inspect it"
            )
        inspected = _inspectcfg.run_inspect(
            stack=args.stack,
            assistant_id=args.assistant_id,
            agent_id=args.agent_id,
            config=args.config,
            api_key=args.api_key,
        )
        target_info = {
            k: v for k, v in (
                ("assistant_id", args.assistant_id),
                ("agent_id", args.agent_id),
                ("config_path", args.config),
            ) if v
        }

    plan = _fixplan.build_plan(
        diagnosis=diagnosis,
        inspected=inspected,
        stack=args.stack,
        target_info=target_info,
    )
    _atomic_write_json(args.out, plan)
    if args.format == "json":
        print(_errors.safe_json_dumps(plan, indent=2))
    else:
        print(_fixplan.render_text(plan))
    print(f"wrote fix plan ({plan['decision']}) to {args.out}", file=sys.stderr)
    return 0


def _cmd_explain(args) -> int:
    from . import explain as _explain

    explanation = _explain.explain(args.source)
    if args.html:
        _atomic_write_text(args.html, _explain.render_html(explanation))
        print(f"wrote {args.html}", file=sys.stderr)
    if args.format == "json":
        print(_errors.safe_json_dumps(explanation, indent=2))
    else:
        print(_explain.render_text(explanation))
    if explanation["attributions"] or explanation["refusals"]:
        return 1
    return 0


def _noise_scenes_arg(text):
    from .noise_scenes import parse_arg
    return parse_arg(text)


_PROOF_KINDS = {
    "replay": "a replay against the agent",
    "frozen": "a run without an agent (stored clips re-scored)",
}


def _note_replaced_proof(json_path: str, document: str, out_dir: str) -> None:
    """Say so, in one line on stderr, when this save replaces a proof of the other kind.

    A replay and a run without an agent answer different questions and have a folder
    each by default. `--name` or `--out` can send both to one folder; the later one
    then replaces the earlier, as it always did, but no longer without a word."""
    from . import evidence_mode as _em

    try:
        with _open_regular(json_path, "r", encoding="utf-8") as fh:
            old = _em.of(json.load(fh))
        new = _em.of(json.loads(document))
        # hotato's demo agent and the reader's own share the replay folder.
        old, new = (_em.REPLAY if _em.ran(m) else m for m in (old, new))
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        # A damaged earlier proof gets no note; the new one is saved all the same.
        return
    if old == new or old not in _PROOF_KINDS or new not in _PROOF_KINDS:
        return
    replay_dir = os.path.join(".hotato", "proofs", "proof-replay")
    frozen_dir = os.path.join(".hotato", "proofs", "proof")
    print(f"note: {out_dir} held the proof of {_PROOF_KINDS[old]}; this proof of "
          f"{_PROOF_KINDS[new]} replaces it. To keep both, leave out --name and --out: "
          f"a replay is saved in {replay_dir}, a run without an agent in {frozen_dir}.",
          file=sys.stderr)


def _cmd_prove(args) -> int:
    from . import prove as _prove

    # run_prove raises ValueError (exit 2) BEFORE anything runs or is written
    # when zero lanes are activated or a flag pair is incomplete.
    sink: dict = {}
    proof = _prove.run_prove(
        sink=sink,
        contracts=args.contracts, suite=args.suite, agent=args.agent,
        before=args.before, after=args.after, min_n=args.min_n,
        gauntlet=args.gauntlet, name=args.name,
        candidate_config_hash=args.candidate_config_hash,
        provider=args.provider, deployment_id=args.deployment_id,
        replay=_prove_replay_options(args),
        variants=args.variants, variants_seed=args.variants_seed,
        noise=args.noise,
    )
    # A replay and the frozen re-score of the same contracts answer different
    # questions, so by default neither overwrites the other's proof.
    folder = args.name or ("proof-replay" if args.replay_agent else "proof")
    out_dir = args.out or os.path.join(".hotato", "proofs", folder)
    os.makedirs(out_dir, exist_ok=True)
    json_path = os.path.join(out_dir, "proof.json")
    md_path = os.path.join(out_dir, "proof.md")
    document = _prove.serialize(proof)
    _note_replaced_proof(json_path, document, out_dir)
    _atomic_write_text(json_path, document)
    _atomic_write_text(md_path, _prove.render_md(proof))
    if args.before and args.after:
        from . import prove_view as _prove_view
        try:
            _cmp = _prove_view.write_compare(
                args.before, args.after, os.path.join(out_dir, "compare.html"))
        except (OSError, ValueError):
            _cmp = None
        if _cmp:
            print(f"wrote {_cmp}", file=sys.stderr)
    if args.junit:
        _atomic_write_text(args.junit, _prove.render_junit(proof))
        print(f"wrote {args.junit}", file=sys.stderr)
    _write_prove_contract_outputs(args, sink.get("contracts"))
    if args.format == "json":
        print(_errors.safe_json_dumps(proof, indent=2))
        print(f"wrote {json_path}", file=sys.stderr)
        print(f"wrote {md_path}", file=sys.stderr)
    elif getattr(args, "brief", False):
        print(_prove.render_brief(proof), end="")
    else:
        print(_prove.render_text(proof, proof_path=json_path), end="")
    return proof["exit_code"]


def _write_prove_contract_outputs(args, v) -> None:
    """The contracts lane's own per-contract outputs (the same documents
    ``contract verify`` writes), for the CI Action: the full verify JSON, a
    per-contract JUnit file, the job-summary Markdown and the PR-comment
    block. The two Markdown outputs are presentation and fail-open; the
    other two are written plainly. Nothing here changes the exit code."""
    if v is None:
        return
    from . import contract as _contract

    if getattr(args, "contracts_result", None):
        _atomic_write_text(
            args.contracts_result,
            _errors.safe_json_dumps(_contract.verify_result_json(v), indent=2)
            + "\n")
    if getattr(args, "contracts_junit", None):
        _atomic_write_text(args.contracts_junit,
                           _contract.render_verify_junit(v))
    for flag, render in (("step_summary", _contract.render_verify_step_summary),
                         ("pr_comment", _contract.render_verify_pr_comment)):
        dest = getattr(args, flag, None)
        if not dest:
            continue
        try:
            with open(dest, "a", encoding="utf-8") as fh:
                fh.write(render(v))
        except Exception as exc:
            print(f"note: {flag.replace('_', '-')} not written ({exc}); the "
                  "proof is unchanged", file=sys.stderr)


def _cmd_candidate_hash(args) -> int:
    from . import candidate as _candidate

    if args.config:
        # Local path: hash a config FILE, no network, no provider, no key.
        if args.assistant or args.provider or args.api_key:
            raise ValueError(
                "candidate hash --config hashes a LOCAL config file and takes no "
                "--provider / --assistant / --api-key (those fetch a live config "
                "instead). Pass either --config FILE or "
                "--provider NAME --assistant ID."
            )
        chash, canonical = _candidate.hash_from_config_file(args.config)
        provider = None
    else:
        if not args.provider:
            raise ValueError(
                "candidate hash needs either --config FILE (hash a local config) "
                "or --provider NAME --assistant ID (fetch and hash a live config)"
            )
        if not args.assistant:
            raise ValueError(
                "candidate hash --provider NAME needs --assistant ID to fetch"
            )
        chash, canonical = _candidate.hash_from_provider(
            args.provider, args.assistant, args.api_key, base_url=args.base_url,
        )
        provider = args.provider.strip().lower()
    if args.out:
        # The canonicalized config (volatile keys stripped), written
        # deterministically. It is share-safe: the API key is never in the
        # provider's config response, and no absolute path is embedded.
        _atomic_write_text(
            args.out,
            json.dumps(canonical, indent=2, sort_keys=True, ensure_ascii=True)
            + "\n",
        )
        print(f"wrote canonical config -> {args.out}", file=sys.stderr)
    if args.format == "json":
        result = {"tool": "hotato", "command": "candidate hash",
                  "config_hash": chash}
        if provider:
            result["provider"] = provider
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print("hotato [candidate hash]")
        if provider:
            print(f"  provider: {provider}")
        print(f"  config_hash: {chash}")
        prov_txt = provider or "vapi"
        print(
            "  pass to prove: hotato prove --before ... --after ... "
            f"--candidate-config-hash {chash} --provider {prov_txt}"
        )
        print(
            "  note: a MEASURED binding of the candidate's configuration, not an "
            "authentication of the runner (evidence_authority stays 'measured')"
        )
    return 0


def _cmd_candidate_verify(args) -> int:
    from . import candidate as _candidate

    result = _candidate.verify_from_provider(
        args.provider, args.assistant, args.expect, args.api_key,
        base_url=args.base_url,
    )
    held = result["held"]
    if args.format == "json":
        print(_errors.safe_json_dumps({
            "tool": "hotato", "command": "candidate verify",
            "provider": result["provider"],
            "expected": result["expected"], "actual": result["actual"],
            "held": held, "exit_code": 0 if held else 1,
        }, indent=2))
    else:
        print("hotato [candidate verify]")
        print(f"  provider: {result['provider']}")
        if held:
            print(f"  config_hash: {result['actual']}")
            print("  HELD: the candidate configuration is unchanged; a "
                  "candidate_revision proof over this run is valid")
        else:
            print(f"  expected (before): {result['expected']}")
            print(f"  actual   (after):  {result['actual']}")
            print("  DRIFTED: the candidate configuration changed; a "
                  "candidate_revision proof over this run is void")
    return 0 if held else 1


# --- investigate: one call-id -> ranked candidates + the label commands ---

def _cmd_investigate(args) -> int:
    from . import investigate as _investigate

    if args.transcript is not None:
        if args.source or args.demo or args.stack or args.call_id:
            raise ValueError(
                "--transcript scores a text transcript directly; do not also "
                "pass a SOURCE path, --demo, --stack, or --call-id"
            )
        result, code = _investigate.run_investigate_transcript(
            args.transcript,
            caller_role=args.caller_role,
            agent_role=args.agent_role,
            min_gap=args.min_gap,
            top=args.top,
            state_path=args.state,
        )
    else:
        result, code = _investigate.run_investigate(
            args.source,
            stack=args.stack,
            call_id=args.call_id,
            api_key=args.api_key,
            account_sid=args.account_sid,
            auth_token=args.auth_token,
            model_id=args.model_id,
            agent_id=args.agent_id,
            base_url=args.base_url,
            allow_mono=args.allow_mono,
            caller_channel=args.caller_channel,
            agent_channel=args.agent_channel,
            min_gap=args.min_gap,
            top=args.top,
            state_path=args.state,
            channel_map_confirmed=_channels_confirmed(args),
            demo=args.demo,
            channel_explicit=getattr(args, "channel_explicit", False),
            # The default file holds the last call only; a file the user named is theirs.
            snapshot_refs=args.state is None,
        )
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        from .scan import DEFAULT_MIN_GAP_SEC

        flags = list(args.channel_flags)
        if args.confirm_channels:
            flags.append("--confirm-channels")
        if args.min_gap != DEFAULT_MIN_GAP_SEC:
            flags += ["--min-gap", str(args.min_gap)]
        for name, value in (("--caller-role", args.caller_role), ("--agent-role", args.agent_role)):
            if value:
                flags += [name, value]
        if args.state:
            flags += ["--state", _path_arg(args.state)]
        source = None  # a pulled call: render_text names its --stack and --call-id
        if args.source:
            source = _recording_ref(args.source, [])
        elif args.transcript:
            source = "--transcript " + quote_path(args.transcript)
        elif args.demo:
            source = "--demo"
        print(_investigate.render_text(result, show_all=args.all, source_ref=source, flags=flags))
    return code


# --- the regression loop: scan -> fixture create -> run -> compare ---------


# --- fleet: the local Guardian control plane over the evidence kernel ------
#
# `hotato fleet ...` exposes the already-built domain API (hotato.fleet.api.
# FleetAPI) as an umbrella CLI, mirroring the `contract` group: a nested
# subparser (dest="fleet_command") whose leaves each set `func=_cmd_fleet_*`.
# Every leaf carries --home / --workspace|-w / --format via `_fleet_common`, and
# every handler runs its work in try/finally with `api.close()` so the SQLite
# connection is always released. Live routing (clone/canary) is NOT implemented
# here: canary is recommendation-only and exits non-zero.


def _cmd_gauntlet_list(args) -> int:
    """List the bundled turn-taking gauntlet cases and exit. Each case is a
    packaged reference recording (some with a seeded synthetic perturbation)
    scored by the deterministic timing scorer at a labelled onset; a case clears
    when the yield/hold verdict agrees with its ground-truth label."""
    from . import gauntlet as _gauntlet

    manifest = _gauntlet.load_manifest()
    cases = _gauntlet.list_cases()
    if args.format == "json":
        payload = {
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "gauntlet-list",
            "suite": manifest.get("suite", _gauntlet.SUITE_NAME),
            "count": len(cases),
            "families": _gauntlet.families(),
            "cases": cases,
        }
        print(_errors.safe_json_dumps(payload, indent=2))
        return 0
    print(
        f"hotato prove --gauntlet: {manifest.get('suite', _gauntlet.SUITE_NAME)} -- "
        f"{len(cases)} bundled turn-taking stress case(s)"
    )
    print(
        "each scores a packaged deterministic stimulus at a labelled onset; a "
        "case clears when the yield/hold verdict matches its ground-truth label"
    )
    width = max((len(c["id"]) for c in cases), default=0)
    for c in cases:
        pert = c.get("perturbation")
        tag = f" +{pert['transform']}" if pert else ""
        print(
            f"  {c['id']:<{width}}  [{c.get('family', '')}] "
            f"expect={c['expect']}{tag}  {c.get('title', '')}"
        )
        note = c.get("note")
        if note:
            print(f"      {note}")
    print("run the whole suite with: hotato prove --gauntlet")
    print("render the shareable badge with: hotato prove --gauntlet --badge gauntlet.svg")
    return 0


def _render_gauntlet_text(result: dict) -> str:
    lines = [
        f"hotato prove --gauntlet: {result['suite']} -- {result['passed']}/"
        f"{result['total']} case(s) cleared",
        "scores the bundled deterministic stimulus (a fixed suite scores the "
        "same on every machine)",
    ]
    for c in result["cases"]:
        mark = "PASS" if c["passed"] else ("n/s" if not c["scorable"] else "FAIL")
        pert = c.get("perturbation")
        tag = f" +{pert['transform']}" if pert else ""
        lines.append(
            f"  [{mark}] {c['id']} [{c.get('family', '')}] "
            f"expect={c['expect']}{tag} did_yield={c['did_yield']}"
        )
        if not c["scorable"]:
            lines.append(f"      not scorable: {c.get('not_scorable_reason')}")
    return "\n".join(lines)


def _cmd_gauntlet(args) -> int:
    from . import gauntlet as _gauntlet

    if getattr(args, "list_cases", False):
        return _cmd_gauntlet_list(args)
    result = _gauntlet.run_gauntlet(out_dir=args.out)
    if getattr(args, "format", "text") == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_render_gauntlet_text(result))
        if args.out:
            print(f"wrote gauntlet result + derived clips under {args.out}/",
                  file=sys.stderr)
    # A cleared suite exits 0; a case the scorer got wrong is a regression in
    # the deterministic suite (exit 1), so `hotato prove --gauntlet` gates in CI.
    return 0 if result["all_passed"] else 1


def _cmd_gauntlet_badge(args) -> int:
    from . import gauntlet as _gauntlet

    # The badge score is READ from a fresh suite run -- never invented.
    result = _gauntlet.run_gauntlet(out_dir=None)
    svg = _gauntlet.render_badge(result)
    if args.out:
        _atomic_write_text(args.out, svg)
        print(f"wrote Gauntlet {result['passed']}/{result['total']} badge to "
              f"{args.out}", file=sys.stderr)
    else:
        sys.stdout.write(svg)
    return 0


def _cmd_contract_create(args) -> int:
    from . import contract as _contract

    # `pin --promote` uses the contract parser, not the apx pin parser.
    # It is still a pin, with the same advertised yield limits.
    if args.from_candidate and getattr(args, "require_eligible", False):
        from . import pincmd
        args.max_time_to_yield, args.max_talk_over = pincmd.pin_limits(
            args.expect, args.max_time_to_yield, args.max_talk_over)

    result = _contract.create_contract(
        from_candidate=args.from_candidate,
        stereo=args.stereo,
        caller=args.caller,
        agent=args.agent,
        aligned=getattr(args, "aligned", False),
        mono=args.mono,
        diarize=args.diarize,
        diarizer=args.diarizer,
        caller_speaker=args.caller_speaker,
        agent_speaker=args.agent_speaker,
        egress_opt_in=args.egress_opt_in,
        contract_id=args.id,
        expect=args.expect,
        out_dir=args.out,
        onset_sec=args.onset,
        folder=args.folder,
        stack=args.stack,
        max_talk_over_sec=args.max_talk_over,
        max_time_to_yield_sec=args.max_time_to_yield,
        rationale=args.rationale,
        pre_sec=args.pre,
        post_sec=args.post,
        no_clip=args.no_clip,
        force=args.force,
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
        include_identifiers=args.include_identifiers,
        confirm_channels=_channels_confirmed(args),
        require_eligible=getattr(args, "require_eligible", False),
        reviewer_principal=args.reviewer,
        human_review_attested=args.i_attest_human_review,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(_contract.create_result_json(result), indent=2))
    else:
        print(_contract.render_create_text(result))
    return 0


def _prove_replay_options(args):
    """``hotato prove --replay-agent TARGET``: the contracts lane in replay
    mode (``--agent`` already names the suite lane's agent on prove)."""
    from . import replay as _replay

    target = getattr(args, "replay_agent", None)
    if not target:
        return None
    return {
        "target": _replay.parse_target(
            target, allow_remote=bool(getattr(args, "replay_allow_remote", False))),
        "out_dir": getattr(args, "replay_out", None) or "hotato-replay",
        "seed": None,
        "frame_ms": _replay.DEFAULT_FRAME_MS,
        "pace": getattr(args, "replay_pace", None) or "lockstep",
        "timeout": None,
        "max_calls": _max_calls(args),
    }


def _max_calls(args):
    n = getattr(args, "replay_max_calls", None)
    if n is not None and n < 1:
        raise ValueError("--replay-max-calls must be 1 or more")
    return n


def _contract_replay_options(args):
    """Validate the replay-lane flags up front (exit 2 on any misuse, before
    any contract is read or any agent is started); ``None`` = frozen lane."""
    from . import replay as _replay

    agent = getattr(args, "agent", None)
    if not getattr(args, "replay", False):
        stray = [flag for flag, val in (
            ("--agent", agent),
            ("--replay-out", getattr(args, "replay_out", None)),
            ("--replay-seed", getattr(args, "replay_seed", None)),
            ("--replay-pace", getattr(args, "replay_pace", None)),
            ("--replay-frame-ms", getattr(args, "replay_frame_ms", None)),
            ("--replay-timeout", getattr(args, "replay_timeout", None)),
            ("--replay-max-calls", getattr(args, "replay_max_calls", None)),
        ) if val is not None]
        if getattr(args, "replay_allow_remote", False):
            stray.append("--replay-allow-remote")
        if stray:
            raise ValueError(
                f"{', '.join(stray)} only applies with --replay (replay the "
                "pinned caller against the agent under test)")
        return None
    if not agent:
        raise ValueError(
            "--replay needs --agent TARGET: cmd:<command> for a local agent "
            "process, livekit:ws://host:port for a LiveKit Agents room, "
            "pipecat:ws://host:port for a Pipecat bot, vapi:<assistantId> for an "
            "assistant hosted on Vapi, elevenlabs:<agentId> for an agent hosted "
            "on ElevenLabs, or ws://host:port/path for a "
            "hotato.replay.v1 bridge")
    target = _replay.parse_target(
        agent, allow_remote=bool(getattr(args, "replay_allow_remote", False)))
    frame_ms = args.replay_frame_ms if args.replay_frame_ms is not None else _replay.DEFAULT_FRAME_MS
    timeout = args.replay_timeout  # None: replay_call's defaults
    if timeout is not None and not (timeout > 0):
        raise ValueError("--replay-timeout must be a positive number of seconds")
    if args.replay_seed is not None and args.replay_seed < 0:
        raise ValueError("--replay-seed must be a non-negative integer")
    return {
        "target": target,
        "out_dir": args.replay_out or "hotato-replay",
        "seed": args.replay_seed,
        "frame_ms": frame_ms,
        "pace": args.replay_pace or "lockstep",
        "timeout": None if timeout is None else float(timeout),
        "max_calls": _max_calls(args),
    }


def _cmd_contract_verify(args) -> int:
    from . import contract as _contract
    from . import notify as _notify

    # Validate --notify URLs BEFORE the re-score (same discipline as sweep /
    # fleet run): a bad scheme is an immediate exit-2 usage error, never a
    # surprise emitted after verify already ran.
    notify_urls = _notify.validate_notify_urls(getattr(args, "notify", None))
    replay = _contract_replay_options(args)
    broke_off = []
    if replay is not None and args.format != "json":
        replay["on_error"] = lambda cid, error: broke_off.append((cid, error))
    v = _contract.verify_contracts(
        args.dir, transcript_path=getattr(args, "transcript", None),
        replay=replay,
    )
    if args.html:
        _atomic_write_text(args.html, _contract.render_verify_html(v))
        print(f"wrote {args.html}", file=sys.stderr)
    if args.junit:
        _atomic_write_text(args.junit, _contract.render_verify_junit(v))
        print(f"wrote {args.junit}", file=sys.stderr)
    # A tight Markdown job summary (--step-summary, typically GitHub's
    # $GITHUB_STEP_SUMMARY) is APPENDED, matching that file's shared-across-
    # steps convention. Presentation only and fail-open by contract: any
    # render or write problem reports on stderr and never changes the verify
    # exit code returned below.
    if getattr(args, "step_summary", None):
        try:
            md = _contract.render_verify_step_summary(v)
            with open(args.step_summary, "a", encoding="utf-8") as fh:
                fh.write(md)
            print(f"appended step summary to {args.step_summary}",
                  file=sys.stderr)
        except Exception as exc:
            print(f"note: step summary not written ({exc}); the verify "
                  "result is unchanged", file=sys.stderr)
    # A tight, share-safe PR-comment block (--pr-comment) heroing the single
    # caught moment with an ASCII barge-in timeline, for a sticky PR comment.
    # Same fail-open discipline as --step-summary: any render or write problem
    # reports on stderr and never changes the verify exit code. Posting the
    # rendered block to a PR is a separate, opt-in step.
    if getattr(args, "pr_comment", None):
        try:
            md = _contract.render_verify_pr_comment(v)
            with open(args.pr_comment, "a", encoding="utf-8") as fh:
                fh.write(md)
            print(f"wrote PR-comment block to {args.pr_comment}",
                  file=sys.stderr)
        except Exception as exc:
            print(f"note: PR-comment block not written ({exc}); the verify "
                  "result is unchanged", file=sys.stderr)
    if args.format == "json":
        print(_errors.safe_json_dumps(_contract.verify_result_json(v), indent=2))
    else:
        print(_contract.render_verify_text(v))
        # Only here, never in the result or a file: it can hold what the agent printed.
        for cid, error in broke_off:
            print(f"  why {cid} broke off (keep this to yourself, it can quote your "
                  f"agent): {error}")
    # A share-safe run-summary on every verify (pass or fail) when --notify is
    # set; fail-open, so a down webhook never changes the exit code below.
    if notify_urls:
        _notify.notify_all(notify_urls, _notify.contract_verify_payload(v))
    return v["exit_code"]


def _cmd_contract_inspect(args) -> int:
    from . import contract as _contract

    contract = _contract.inspect_contract(args.path)
    if args.format == "json":
        print(_errors.safe_json_dumps(contract, indent=2))
    else:
        print(_contract.render_inspect_text(contract))
    return 0


def _cmd_contract_pack(args) -> int:
    from . import contract as _contract

    result = _contract.pack_contract(args.bundle, out_path=args.out, force=args.force)
    if args.format == "json":
        print(_errors.safe_json_dumps(_contract.pack_result_json(result), indent=2))
    else:
        print(_contract.render_pack_text(result))
    return 0


def _cmd_contract_unpack(args) -> int:
    from . import contract as _contract

    result = _contract.unpack_contract(
        args.archive, args.out, force=args.force, max_bytes=args.max_bytes,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(_contract.unpack_result_json(result), indent=2))
    else:
        print(_contract.render_unpack_text(result))
    return 0


def _default_rubric_cache_dir() -> str:
    return os.path.join(os.path.expanduser("~"), ".hotato", "rubric-cache")


def _build_cache(args):
    from . import rubric as R
    if getattr(args, "no_cache", False) and getattr(args, "cache_dir", None) is None:
        # --no-cache still needs the cache to DIFF against (surface drift); use
        # the default cache location unless the caller pointed elsewhere.
        pass
    explicit = getattr(args, "cache_dir", None)
    cache_dir = explicit or _default_rubric_cache_dir()
    try:
        return R.VerdictCache(cache_dir)
    except OSError as exc:
        if explicit is not None:
            # An explicit --cache-dir is a persistence REQUEST: honor it strictly
            # so a replay/drift baseline is never silently discarded. This stays
            # the exit-2 usage error it always was.
            raise
        # The DEFAULT cache lives under HOME. On a read-only or uncreatable HOME
        # (a first run in a locked-down container) it is auxiliary replay state,
        # not evidence, and must not block an explicitly located run. Degrade to
        # no verdict caching and say so, loudly, on stderr. Verdicts are still
        # computed by the judge and every artifact digest is still verified;
        # bypassing this cache relaxes no boundary.
        print(
            "warning: the default rubric cache is unavailable "
            f"({cache_dir}: {exc}); continuing without verdict caching.",
            file=sys.stderr,
        )
        return None


def _build_transcribe_cache(args):
    """Construct the content-addressed transcript cache from
    ``--transcribe-cache-dir``, gracefully degrading to no caching (with a
    stderr warning) only when the DEFAULT ``~/.hotato/transcribe-cache``
    location is unwritable -- mirrors ``_build_cache`` above (the rubric
    verdict cache's own graceful-degrade) via
    ``hotato.transcribe.build_transcript_cache``. An EXPLICIT
    --transcribe-cache-dir is a persistence request and stays a strict
    exit-2 usage error on failure."""
    from . import transcribe as T

    explicit = getattr(args, "transcribe_cache_dir", None)
    cache, warning = T.build_transcript_cache(explicit)
    if warning:
        print(f"warning: {warning}", file=sys.stderr)
    return cache


def _cmd_record_render(args) -> int:
    from . import failure_record as FR
    from . import failure_render as FRR

    raw = args.source
    selector = None
    if "#" in raw:
        raw, selector = raw.split("#", 1)
        if not selector:
            raise ValueError(
                "empty selector after the number sign; use SOURCE#TEST_ID "
                "(for example suite-run.json#greeting-test) or drop the "
                "number sign entirely"
            )

    render_all_units = getattr(args, "all", False)
    limit = getattr(args, "limit", None)
    if limit is not None and limit < 1:
        raise ValueError(
            "--limit must be a positive integer: it caps how many records a "
            "record set renders, in source order"
        )
    if limit is not None and not render_all_units:
        raise ValueError(
            "--limit caps a record SET; add --all to render one record per "
            "non-passing unit, or drop --limit to render a single record"
        )
    if render_all_units and selector is not None:
        raise ValueError(
            "cannot combine a SOURCE#selector with --all: --all renders one "
            "record for every non-passing unit, while SOURCE#selector renders "
            "exactly the one unit you name -- use one or the other"
        )

    doc = _errors.load_json_file(raw, label=f"source result {raw!r}")
    if not isinstance(doc, dict):
        raise ValueError(
            f"source result {raw!r} is not a JSON object; expected a "
            "hotato test-run, suite-run, or contract-verify result saved "
            "with --format json"
        )

    if render_all_units:
        return _render_record_set(FR, FRR, doc, raw, args.out, limit)

    # The reproduction argv inside the record always says `--out record` (a
    # fixed relative name): the record's content address must not change with
    # the caller's output directory, which is presentation, not identity.
    record = FR.project(doc, selector=selector, source_path=raw)
    outputs = FRR.render_all(record)
    os.makedirs(args.out, exist_ok=True)
    for name in sorted(outputs):
        _atomic_write_text(os.path.join(args.out, name), outputs[name])
    print(f"wrote failure record ({record['status']}, "
          f"{record['subject']['test_id']}) to {args.out}/: "
          + ", ".join(sorted(outputs)))
    print(f"record_id: {record['record_id']}")
    return 0


def _render_record_set(FR, FRR, doc, source_path, out_dir, limit) -> int:
    """Render one share-safe Failure Record for every non-passing unit of
    ``doc`` into ``out_dir`` under content-addressed ``sha256-<hex>`` child
    directories, plus a deterministic ``index.json`` / ``index.md``. Selection
    (and the duplicate-id refusal) happens BEFORE any directory is created, so a
    refused set writes nothing; an all-pass source writes a zero-record index
    and no child directory (it never fabricates a failure)."""
    selectors = FR.failure_selectors(doc)
    total = len(selectors)
    rendered_selectors = selectors if limit is None else selectors[:limit]
    truncated = limit is not None and total > limit

    with _open_regular(source_path, "rb") as fh:
        source_digest = FR.digest_bytes(fh.read())

    records = [
        FR.project(doc, selector=sel, source_path=source_path)
        for sel in rendered_selectors
    ]
    index_out = FRR.render_record_set(
        records, source_digest, total, truncated=truncated,
        source_kind=doc.get("kind"),
    )

    os.makedirs(out_dir, exist_ok=True)
    for record in records:
        child = os.path.join(out_dir, FRR.record_directory(record))
        os.makedirs(child, exist_ok=True)
        for name, content in FRR.render_all(record).items():
            _atomic_write_text(os.path.join(child, name), content)
    _atomic_write_text(os.path.join(out_dir, "index.json"),
                       index_out["index.json"])
    _atomic_write_text(os.path.join(out_dir, "index.md"),
                       index_out["index.md"])

    print(f"wrote {len(records)} failure record(s) of {total} non-passing "
          f"unit(s) to {out_dir}/: index.json, index.md")
    if truncated:
        print(f"truncated to the first {len(records)} of {total} in source "
              f"order (--limit {limit})")
    for record in records:
        print(f"record_id: {record['record_id']}")
    return 0


def _cmd_record_verify(args) -> int:
    from . import failure_record as FR

    record = FR.load_record(args.record)
    valid = True
    reason = None
    checks: list = []
    try:
        checks = FR.validate_record(record, root=args.evidence_root)
    except ValueError as exc:
        valid = False
        reason = str(exc)

    record_id = record.get("record_id")
    status = record.get("status")
    privacy_profile = (record.get("privacy") or {}).get("profile") \
        if isinstance(record.get("privacy"), dict) else None

    if args.format == "json":
        payload = {
            "tool": _errors.TOOL,
            "schema_version": _errors.SCHEMA_VERSION,
            "kind": "hotato.failure-record-verification.v1",
            "valid": valid,
            "record_id": record_id,
            "status": status,
            "privacy_profile": privacy_profile,
            "checks": checks,
        }
        if not valid:
            payload["reason"] = reason
        print(_errors.safe_json_dumps(payload, indent=2))
        return 0 if valid else 2

    if valid:
        print(f"VALID {record_id}")
        print(f"  status: {status} · privacy profile: {privacy_profile}")
        print(f"  checks: {', '.join(checks)}")
        # The reproduction argv REGENERATES the projection from the privately
        # held source result; it does NOT replay the call (that needs the
        # private artifacts the share-safe record deliberately omits).
        print("  Regenerate from the private source result: "
              + shlex.join(record["reproduction"]["argv"]))
        return 0

    print(f"INVALID {record_id or '(no record_id)'}: {reason}", file=sys.stderr)
    return 2


def _cmd_baseline_check(args) -> int:
    from . import baseline as _baseline

    check = _baseline.check_files(args.tolerances, args.baseline,
                                  args.candidate)
    if args.junit:
        _atomic_write_text(args.junit, _baseline.render_junit(check))
        print(f"wrote {args.junit}", file=sys.stderr)
    if args.format == "json":
        payload = {"tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
                   **check}
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(_baseline.render_text(check), end="")
    return check["exit_code"]


def _cmd_compare(args) -> int:
    from . import compare as _compare
    from . import report as _report

    cmp_env = _compare.compare_recordings(
        before_stereo=args.before,
        before_caller=args.before_caller,
        before_agent=args.before_agent,
        after_stereo=args.after,
        after_caller=args.after_caller,
        after_agent=args.after_agent,
        aligned=args.aligned,
        onset_sec=args.onset,
        before_onset_sec=args.before_onset,
        after_onset_sec=args.after_onset,
        expect=args.expect,
        stack=args.stack,
        max_talk_over_sec=args.max_talk_over,
        max_time_to_yield_sec=args.max_time_to_yield,
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
    )
    before_name = _compare.input_name(args.before, args.before_caller,
                                      args.before_agent)
    after_name = _compare.input_name(args.after, args.after_caller,
                                     args.after_agent)
    if args.out:
        _protect_report(args.out, args)
    if args.out and cmp_env["result"] == "not_scorable":
        _atomic_write_text(args.out, "<!doctype html><title>hotato prove</title>"
                           "<p>No comparison: one or both recordings not judged.</p>")
    elif args.out:
        # The shareable HTML report: the after take scored in full, with the
        # before take as the base for the per-scenario regression deltas.
        _report.write_report(
            args.out,
            fmt="html",
            base=cmp_env["before"]["envelope"],
            base_label=f"before: {before_name}",
            stereo=args.after,
            caller=args.after_caller,
            agent=args.after_agent,
            aligned=args.aligned,
            caller_channel=args.caller_channel,
            agent_channel=args.agent_channel,
            onset_sec=(args.after_onset if args.after_onset is not None
                       else args.onset),
            expect=args.expect,
            stack=args.stack,
            max_talk_over_sec=args.max_talk_over,
            max_time_to_yield_sec=args.max_time_to_yield,
        )
        print(f"wrote before/after HTML report to {args.out}",
              file=sys.stderr)
    if args.format == "json":
        print(_errors.safe_json_dumps(cmp_env, indent=2))
    else:
        print(_compare.render_text(cmp_env, before_name, after_name))
    if cmp_env["result"] == "not_scorable":
        # No verdict is invented for an unjudgeable side: unusable input.
        return 2
    if args.fail_on_worse and cmp_env["result"] in ("regressed", "worse"):
        return 1
    return 0


def _path_arg(path):
    """A path that argparse cannot take for an option."""
    return os.path.join(".", path) if path.startswith("-") else path


def _recording_ref(path, channel_flags):
    """Shell arguments for checking the same file with the same channels."""
    return " ".join([quote_path(path), *map(quote_word, channel_flags)])


def _files_read(args, check: bool) -> list:
    """The files a command reads that no result of it may replace."""
    names = ("recording", "stereo", "mono") + ((
        "caller", "agent", "words", "trace", "cost_config", "result_json", "config") if check else ())
    return [v for v in (getattr(args, n, None) for n in names) if isinstance(v, str) and os.path.exists(v)]


def _refuse_to_overwrite_an_input(args) -> None:
    """The names known before the call is measured, so that nothing is written
    at all: ``--words call.json --handoff call.html`` would put the handoff's
    JSON where the transcript is. Every writer asks again with the final name."""
    from . import handoff as _handoff

    dest, out = getattr(args, "handoff", None), getattr(args, "out", None)
    if getattr(args, "recording", None):
        _errors.refuse_over_input(*(_handoff._paths(dest, "", "") if dest else ()), *([out] if out else ()))


def _cmd_autopsy(args) -> int:
    from . import autopsy as _autopsy

    _refuse_to_overwrite_an_input(args)
    handoff_arg = getattr(args, "handoff", None)
    if handoff_arg and not args.recording and not getattr(args, "demo", False) \
            and os.path.isfile(handoff_arg):
        # `check --handoff call.wav`: argparse gave the recording to --handoff.
        args.recording, handoff_arg = handoff_arg, ""
        args.handoff = ""
    if getattr(args, "demo", False) and not args.recording:
        # The stereo call shipped inside the wheel. Resolved through the
        # existing helper rather than a second path of our own: one resolver
        # for the bundled audio, so it cannot drift from `investigate --demo`.
        from . import investigate as _investigate

        args.recording = _investigate.demo_recording_path()
        if not getattr(args, "brief", False):
            print(f"check --demo: the call bundled in this install\n"
                  f"  {args.recording}", file=sys.stderr)
    if getattr(args, "format", "text") in ("csv", "md", "html") and not getattr(args, "out", None):
        print(f"hotato check: --format {args.format} needs --out DIR/FILE "
              "(csv writes a folder, md a file)", file=sys.stderr)
        return 2
    if getattr(args, "format", "text") in ("csv", "md") and not args.recording:
        print(f"hotato check: --format {args.format} needs a recording (or --demo)",
              file=sys.stderr)
        return 2
    if handoff_arg is not None and (not args.recording or os.path.isdir(args.recording)):
        raise ValueError("--handoff requires one recording, not a folder; use hotato check CALL.wav --handoff")
    if args.words and not args.recording:
        raise ValueError("--words needs a recording: hotato check CALL.wav --words FILE")
    if args.words and args.format == "csv":
        raise ValueError("--words does not reach the CSV export; use --format json, text or md")
    if not args.recording:
        # The zero-config greeting, not an error: the usage line plus the one
        # command to try on the bundled rendered example call.
        print(_autopsy.quick_start_text())
        return 0
    # A moment that can be scored has gone to run/report before this point. What
    # is left would be ignored, and the whole call reported as if it had passed.
    given = ["--" + opt.replace("_", "-") for opt in
             ("onset", "expect", "max_talk_over", "max_time_to_yield", "dump_frames") if hasattr(args, opt)]
    if args.fail_on and (given or hasattr(args, "no_fail")):
        raise ValueError("--fail-on checks the whole recording; do not combine it with moment limits or --no-fail")
    if given:
        raise ValueError(f"{given[0]} belongs to a check of one moment: give one recording and "
                         "--onset SECONDS, without --demo, --platform, --handoff or another flag for the whole call")
    if getattr(args, "score_yield", False) and not args.fail_on:
        raise ValueError("--score-yield needs --out on one recording without whole-call flags")
    if os.path.isdir(args.recording):
        if args.words:
            raise ValueError("--words is the transcript of one call; give one recording, not a folder")
        if args.include_audio or args.embed_audio or args.no_call_id:
            raise ValueError("--include-audio, --embed-audio and --no-call-id require one recording")
        return _cmd_check_folder(args)
    cost_config = (_autopsy.load_cost_config(args.cost_config)
                   if args.cost_config else None)
    otel_export = _otel_export_requested(args)
    trace_vt = None
    if getattr(args, "trace", None):
        from . import autopsy_trace as _autopsy_trace

        # Validated up front, with trace attach's own loader: an invalid
        # trace is exit 2 before any audio is read.
        trace_vt = _autopsy_trace.load_trace(args.trace)
    caller_words = None
    if args.words:
        from . import words as _words

        caller_words = _words.load_words(args.words)
    from . import fixline as _fixline

    from_platform = getattr(args, "from_platform", None)
    if (getattr(args, "agent_id", None) or getattr(args, "call_id", None)) \
            and not from_platform:
        raise ValueError("--agent-id and --call-id need --from vapi|retell.")
    platforms = _fixline.resolve_platforms(
        getattr(args, "platform", None), from_platform,
        getattr(args, "stack", None))
    if not platforms and getattr(args, "demo", False) \
            and not getattr(args, "platform", None):
        # The bundled call was recorded on a Vapi-style stack: show its
        # "change this" line with no flag. An explicit --platform wins.
        platforms = ["vapi"]
    live, fix_notes = {}, []
    if platforms:
        live, fix_notes = _fixline.live_context(
            from_platform, agent_id=getattr(args, "agent_id", None),
            call_id=getattr(args, "call_id", None))
    out_copy = getattr(args, "out", None)
    markdown = args.format == "md" or (out_copy and not os.path.isdir(out_copy)
        and out_copy.lower().endswith((".md", ".markdown")))
    if markdown and args.format == "html":
        raise ValueError("--format html requires an HTML destination")
    # --no-audio outranks the deprecated --embed-audio alias (as it always
    # did); against the explicit --include-audio it is a contradiction.
    include_audio = bool(getattr(args, "include_audio", False)
                         or (getattr(args, "embed_audio", False) and not args.no_audio))
    if getattr(args, "embed_audio", False) and not getattr(args, "include_audio", False):
        print("warning: --embed-audio is deprecated; use --include-audio "
              "(it writes a file named ...contains-audio... that is not for "
              "sharing).", file=sys.stderr)
    if handoff_arg is not None and (include_audio or out_copy):
        raise ValueError(
            "--handoff never carries audio and writes its own files: do not "
            "combine it with " + ("--include-audio" if include_audio else "--out")
            + (" (give the path to --handoff instead)" if not include_audio else ""))
    if getattr(args, "no_call_id", False) and handoff_arg is None:
        raise ValueError("--no-call-id belongs to --handoff")
    if include_audio and (args.no_audio or markdown):
        raise ValueError("--include-audio writes an HTML report with audio; "
                         "it cannot combine with --no-audio or Markdown output")
    # Audio is embedded for the local listening view and for --include-audio
    # only. An --out copy and the handoff never carry it.
    embed = include_audio or (handoff_arg is None and not out_copy
                              and not args.no_audio)
    sharing = bool(out_copy or handoff_arg is not None) and not include_audio
    if sharing:
        # Trace names and metadata, live config values and notes are free text.
        trace_vt, live, fix_notes = None, {}, []
        cost_config = _autopsy.share_cost_config(cost_config)
    result, html_str = _autopsy.run_autopsy(
        args.recording, hide_source=sharing, cost_config=cost_config, trace=trace_vt,
        embed_audio=embed,
        stack=getattr(args, "stack", None),
        caller_channel=args.caller_channel, agent_channel=args.agent_channel,
        channel_explicit=getattr(args, "channel_explicit", False),
        channel_known=getattr(args, "channel_known", False),
        platforms=platforms, live=live, fix_notes=fix_notes,
        require_verdict=bool(args.fail_on), words=caller_words)
    from . import handoff as _handoff

    out_base = os.path.dirname(result["report_path"])
    if out_base:
        os.makedirs(out_base, exist_ok=True)
    # Only the local pin sidecar names the recording.
    _autopsy.persist_envelope(result, _atomic_write_json)
    handoff_doc = None
    csv_refused = False
    if handoff_arg is not None:
        html_path, json_path, handoff_doc = _handoff.write_handoff(
            result, args.recording, dest=handoff_arg or None,
            out_dir=out_base or _autopsy.OUT_DIR,
            call_id=(getattr(args, "call_id", None) if from_platform else None),
            no_call_id=getattr(args, "no_call_id", False),
            write_text=_atomic_write_text)
        result["report_path"] = html_path
        result["handoff_json_path"] = json_path
    elif out_copy and args.format == "csv":
        from . import export as _export
        exported = _export.run_export(hide_source=True, out_dir=out_copy, stereo=args.recording, stack=args.stack,
                                      caller_channel=args.caller_channel, agent_channel=args.agent_channel,
                                      whole_call=result, whole_exit=_whole_exit(args, result))
        result["report_path"] = exported["paths"]["events"]
        csv_refused = _score_exit(exported["env"], getattr(args, "no_fail", False),
                                  list_unjudged=True, local_names=[args.recording]) == 2
    elif out_copy:
        # `check WAV --out PATH` and `check --demo --out PATH`: the same
        # whole-call report, written to PATH, without audio unless
        # --include-audio (then the name says contains-audio).
        name = result["report_path"]
        out_copy = _report_destination(args, os.path.splitext(name)[0] + ".md" if markdown else name)
        # Keep the same incidents and platform advice. Indentation makes the
        # text a literal Markdown block, including any markup in a filename.
        content = html_str
        if markdown:
            content = "# hotato check\n\n" + "".join(
                "    " + line + "\n" for line in _autopsy.render_text(dict(result, report_path="this file")).splitlines())
        elif include_audio:
            named = _handoff.contains_audio_name(out_copy)
            if named != out_copy:
                print(f"check: the file name now says contains-audio: {named}",
                      file=sys.stderr)
            out_copy = named
            _protect_report(out_copy, args)
            content = _handoff.label_audio_view(html_str)
        if not include_audio:
            _handoff.require_audio_free(content)
        _atomic_write_text(out_copy, content)
        result["report_path"] = out_copy
        print(f"check: report written to {out_copy}", file=sys.stderr)
    elif include_audio:
        path = os.path.join(out_base, "local", f"listen-contains-audio-{result['id']}.html")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _atomic_write_text(path, _handoff.label_audio_view(html_str))
        result["report_path"] = path
    else:
        # The local listening view: its own folder and name, so a file with
        # audio can never be mistaken for (or overwritten by) a handoff.
        path = os.path.join(out_base, "local", f"listen-{result['id']}.html")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _atomic_write_text(path, _handoff.label_local_view(html_str))
        result["report_path"] = path
    if args.format == "json":
        if handoff_doc is not None:
            shown = dict(handoff_doc, tool="hotato", kind="autopsy", schema_version="1")
            for entry in shown["incidents"]:
                entry["t_sec"] = entry["start_sec"]
                if "platform_fix" in entry:
                    entry["fix"] = entry["platform_fix"]
            shown["report_path"] = result["report_path"]
            shown["json_path"] = result["handoff_json_path"]
            print(_errors.safe_json_dumps(shown, indent=2))
        else:
            print(_errors.safe_json_dumps(result, indent=2))
    elif getattr(args, "brief", False):
        print(_autopsy.render_brief(result))
    else:
        print(_autopsy.render_text(result, verbose=getattr(args, "verbose", False)))
        if handoff_doc is not None:
            print(f"  handoff json: {result['handoff_json_path']}")
            print("  " + _handoff.SHARE_WARNING)
            print("  contains no audio, file name, local path or transcript; "
                  "it still holds a recording fingerprint"
                  + ("" if getattr(args, "no_call_id", False) or not handoff_doc["source_call_id"]
                     else " and the call id (--no-call-id drops it)"))
        elif not out_copy and not include_audio:
            print("  local view: contains audio, not for sharing"
                  if _handoff.has_audio_player(html_str) else
                  "  local view: not a handoff file")
            source = _recording_ref(args.recording, args.channel_flags)
            if getattr(args, "platform", None) or from_platform:
                source += "".join(f" --platform {quote_word(p)}" for p in platforms)
            if args.words:
                source += " --words " + quote_path(args.words)
            print(f"  to send this call to engineering: hotato check {source} --handoff")
        elif include_audio:
            print("  contains audio: do not forward" if _handoff.has_audio_player(html_str)
                  else "  no audio clips in this copy; not a handoff file")
    if csv_refused:
        return 2
    if otel_export:
        _otel_export_result(result, args)
    code = _whole_exit(args, result)
    if code == 2:
        print(f"hotato check: {result['signal_check']['message']}", file=sys.stderr)
    return code


def _whole_exit(args, result: dict) -> int:
    code = _fail_on_exit(args, result["summary"])
    return 2 if code == 0 and _not_judged(result, bool(args.fail_on)) else code


def _not_judged(call: dict, gating: bool) -> bool:
    """A call too unclear to judge, with nothing found (or, under --fail-on,
    nothing at that level): it did not pass."""
    from . import words as _words
    from .signal_check import is_judged

    return not is_judged(call) and (gating or call["total_incidents"] <= _words.added(call))


def _fail_on_exit(args, summary: dict) -> int:
    """``check --fail-on LEVEL``: 1 when an incident at or above LEVEL was
    found, else 0 (the default, 0 = analysed, is unchanged without it)."""
    level = getattr(args, "fail_on", None)
    if level == "critical" and summary["critical"] > 0:
        return 1
    if level == "warning" and (summary["critical"] + summary["warning"]) > 0:
        return 1
    return 0


def _cmd_check_folder(args) -> int:
    """``hotato check DIR``: every recording the folder commands accept, one
    verdict line per call, a one-line summary, and the folder report the
    ``scan DIR`` command writes (reused, not a second viewer)."""
    from . import autopsy as _autopsy
    from . import scanfolder as _scanfolder

    cost_config = (_autopsy.load_cost_config(args.cost_config)
                   if args.cost_config else None)
    result, calls_raw = _scanfolder.run_scan_folder(
        args.recording, cost_config=cost_config, require_verdict=bool(args.fail_on),
        caller_channel=args.caller_channel, agent_channel=args.agent_channel,
        channel_explicit=getattr(args, "channel_explicit", False),
        channel_known=getattr(args, "channel_known", False))
    dest = None
    if getattr(args, "out", None):
        if args.format in ("csv", "md") or (not os.path.isdir(args.out)
                and args.out.lower().endswith((".md", ".markdown"))):
            raise ValueError("folder reports require an HTML destination")
        recordings = (os.path.join(args.recording, name) for name in
                      [c["source"] for c in result["calls"]] + [r["file"] for r in result["refused"]])
        dest = _report_destination(args, result["report_path"], recordings)
    prior_runs = _scanfolder.persist_run(result, calls_raw)
    result["prior_runs"] = prior_runs
    if dest:
        summary = _scanfolder.shared_summary(result)
        if not os.path.samefile(os.path.dirname(dest) or ".", os.path.dirname(result["report_path"])):
            # The linked listening pages live only next to the local dashboard.
            for call in summary["calls"]:
                call["report_path"] = ""
        _atomic_write_text(dest, _scanfolder.build_scan_report_html(summary, prior_runs))
        result["report_path"] = dest
        print(f"check: report written to {dest}", file=sys.stderr)
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        from . import channels as _channels

        for c in sorted(result["calls"], key=lambda c: c["source"]):
            if c["critical"]:
                verdict = "CRITICAL"
            elif c["warning"]:
                verdict = "WARNING"
            elif not c["judged"]:
                verdict = "not judged"
            elif c["mode"] == "mono":
                verdict = "silence only"
            elif _channels.assumption(c.get("advice_withheld")):
                verdict = "swapped?"
            else:
                verdict = "clean"
            n = c["incidents"]
            print(f"  {'[' + verdict + ']':<10} {c['source']}  "
                  f"{c['critical']} critical, {c['warning']} warning "
                  f"({n} incident{'s' if n != 1 else ''}"
                  + (f", {c['short_overlaps']} short overlap"
                     f"{'s' if c['short_overlaps'] != 1 else ''} not counted"
                     if c["short_overlaps"] else "")
                  + (f", {c['short_stops']} stop"
                     f"{'s' if c['short_stops'] != 1 else ''} for one short word "
                     "not counted" if c["short_stops"] else "")
                  + (f", {c['pause_starts']} answer"
                     f"{'s' if c['pause_starts'] != 1 else ''} begun in a caller's pause "
                     "not counted" if c["pause_starts"] else "")
                  + (", crosstalk" if c["crosstalk"] else "") + ")")
            if c["mode"] == "mono" and n:
                print("             one mixed channel: only silences were measured")
            for line in c["input_warnings"] + c["signal_faults"]:
                print(f"             {line}")
        for r in result["refused"]:
            print(f"  {'[refused]':<10} {r['file']}  {r['reason']}")
        counts = result["counts"]
        crit = result["incidents"]["critical"]
        warn = result["incidents"]["warning"]
        quiet = [c for c in result["calls"]
                 if not c["critical"] and not c["warning"]]
        swapped = sum(1 for c in quiet if c["judged"] and c["mode"] != "mono"
                      and _channels.assumption(c.get("advice_withheld")))
        clean = sum(1 for c in quiet if c["judged"] and c["mode"] != "mono") - swapped
        mono = sum(1 for c in quiet if c["mode"] == "mono")
        unjudged = sum(1 for c in quiet if not c["judged"])
        leaking = sum(1 for c in result["calls"] if c["crosstalk"])
        print(f"hotato check: {counts['scanned']} calls, "
              f"{counts['analyzed']} analyzed, {counts['refused']} refused; "
              f"{clean} clean, "
              + (f"{swapped} maybe with swapped channels, " if swapped else "")
              + (f"{unjudged} not judged, " if unjudged else "")
              + (f"{mono} checked for silence only, " if mono else "")
              + f"{crit} critical and {warn} warning incidents"
              + (f"; {leaking} with crosstalk" if leaking else ""))
        advice = _scanfolder._folder_advice(result)
        if advice:
            print(f"  {advice}")
        print(f"  report: {result['report_path']}")
    if getattr(args, "fail_on", None) and result["refused"]:
        # A gate that could not analyse a file must not pass: exit 2 (unusable
        # input), naming each file, even when the others are clean.
        for r in result["refused"]:
            print(f"hotato check: --fail-on {args.fail_on}: could not analyse "
                  f"{r['file']} ({r['reason']})", file=sys.stderr)
        return 2
    code = _fail_on_exit(args, result["incidents"])
    unjudged = [c for c in result["calls"] if not c["judged"]]
    if getattr(args, "fail_on", None) and code == 0 and unjudged:
        for c in unjudged:
            print(f"hotato check: --fail-on {args.fail_on}: {c['source']} "
                  f"{c['not_judged_reason']}", file=sys.stderr)
        return 2
    return code


def _otel_export_requested(args) -> bool:
    """`--otel` or HOTATO_OTEL_EXPORT=1 opts in to the OTLP export. The extra
    is checked BEFORE the analysis runs, so a missing install is a clean
    exit 2 rather than a finished analysis followed by an error."""
    from .integrations import otel as _otel

    if not _otel.export_enabled(getattr(args, "otel", False)):
        return False
    try:
        import opentelemetry.exporter.otlp.proto.http.trace_exporter  # noqa: F401
        import opentelemetry.sdk.trace  # noqa: F401
    except ImportError:
        raise ValueError(
            "--otel (or HOTATO_OTEL_EXPORT=1) needs the optional extra: "
            "pip install 'hotato[otel]'. See docs/OTEL-EXPORT.md.") from None
    return True


def _otel_export_result(result: dict, args) -> None:
    from .integrations import otel as _otel

    endpoint = getattr(args, "otel_endpoint", None)
    trace_id = _otel.export_report(result, endpoint=endpoint)
    shown = (endpoint
             or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
             or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
             or "http://localhost:4318 (the OpenTelemetry default)")
    print(f"otel: trace {trace_id} handed to the OTLP exporter for {shown}; "
          "the OpenTelemetry SDK logs any delivery error. Findings only: no "
          "audio, no transcript.", file=sys.stderr)


def _cmd_pin(args) -> int:
    from . import pincmd as _pincmd

    result = _pincmd.run_pin(
        args.ref,
        from_dir=args.from_dir,
        out_dir=args.out,
        expect=args.expect,
        contract_id=args.contract_id,
        reviewer=args.reviewer,
        force=args.force,
        max_time_to_yield_sec=args.max_time_to_yield,
        max_talk_over_sec=args.max_talk_over,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps({"tool": _errors.TOOL, "kind": "pin", **result}, indent=2))
    elif getattr(args, "brief", False):
        print(_pincmd.render_brief(result))
    else:
        print(_pincmd.render_text(result))
    return 0


def _cmd_scan_folder(args) -> int:
    from . import autopsy as _autopsy
    from . import scanfolder as _scanfolder

    cost_config = (_autopsy.load_cost_config(args.cost_config)
                   if args.cost_config else None)
    from . import scangate as _scangate

    if args.against is None and (args.fail_on_worse
                                 or args.tolerance is not None):
        raise ValueError(
            "--fail-on-worse and --tolerance belong to the build-vs-build "
            "gate: add --against PREVIOUS (an earlier scan envelope or the "
            "earlier build's folder).")
    tolerance = (_scangate.DEFAULT_TOLERANCE_SEC if args.tolerance is None
                 else args.tolerance)
    if tolerance < 0:
        raise ValueError(f"--tolerance must be >= 0 seconds; got {tolerance}.")
    scan_options = dict(min_gap_sec=args.min_gap, caller_channel=args.caller_channel,
                        agent_channel=args.agent_channel,
                        channel_explicit=getattr(args, "channel_explicit", False))
    known = {"channel_known": getattr(args, "channel_known", False)}
    previous = None
    if args.against is not None:
        # Validate the baseline before writing anything for the current run.
        previous = _scangate.load_previous(args.against, **scan_options)
    result, calls_raw = _scanfolder.run_scan_folder(
        args.directory, cost_config=cost_config, **known, **scan_options)
    gate = None
    if previous is not None:
        gate = _scangate.compare_runs(
            _scangate.gate_calls(result), previous[0], previous[1],
            tolerance_sec=tolerance, current_policy_sha=result["policy_sha"])
        result["gate"] = gate
    # The per-call autopsy artifacts the worst-calls ranking links to (and
    # the envelopes `hotato pin` resolves), the folder report, and the
    # content-addressed summary envelope (its recorded_at provenance stamped
    # once; a re-run of unchanged content leaves the stored file untouched)
    # -- the same persistence the platform health commands reuse.
    prior_runs = _scanfolder.persist_run(result, calls_raw)
    result["prior_runs"] = prior_runs
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_scanfolder.render_text(result, prior_runs))
        if gate is not None:
            print(_scangate.render_text(gate))
    if gate is not None:
        if args.fail_on_worse and gate["tally"]["worse"]:
            return 1
        if gate["result"] == "not_judged":
            return 2
    return 0


def _healthcmd_labels() -> dict:
    from . import healthcmd as _healthcmd

    return dict(_healthcmd.HEALTH_LABELS)


def _cmd_platform_health(args) -> int:
    from . import healthcmd as _healthcmd

    return _healthcmd.run_health(
        args.stack,
        caller_channel=args.caller_channel, agent_channel=args.agent_channel,
        last=args.last,
        limit=args.limit,
        output=args.output,
        dir=args.dir,
        ids=args.call_id,
        api_key=args.api_key,
        fmt=args.format,
        account_sid=getattr(args, "account_sid", None),
        auth_token=getattr(args, "auth_token", None),
        agent_id=getattr(args, "agent_id", None),
    )


def _cmd_scan(args) -> int:
    from . import scan as _scan

    stack = getattr(args, "from", None)
    if stack in _capture.PLATFORM_MODULES:
        # The later adapters have no <vendor> health alias to fold into.
        # Use the same report, keeping capture's explicit mixed-audio gate.
        from . import healthcmd

        if (args.directory or args.stereo or args.against or args.fail_on_worse
                or args.tolerance is not None or args.cost_config):
            raise ValueError("--from cannot be combined with a local scan")
        return healthcmd.run_health(
            stack, last=getattr(args, "since", healthcmd.DEFAULT_LAST),
            limit=getattr(args, "limit", healthcmd.DEFAULT_LIMIT),
            output=args.out, dir=getattr(args, "dir", None),
            ids=getattr(args, "call_id", None), fmt=args.format,
            api_key=getattr(args, "api_key", None),
            caller_channel=args.caller_channel if args.channel_explicit else None,
            agent_channel=(args.agent_channel if "--agent-channel" in args.channel_flags else None),
            allow_mono=getattr(args, "allow_mono", False))
    if stack is not None:
        raise ValueError(
            f"--from {stack!r} is not a voice stack hotato pulls calls from "
            f"({', '.join(_capture.PULL_STACKS)}). Run, e.g.: hotato scan --from "
            "vapi --since 7d, or hotato scan --from vapi --demo with no key.")
    if args.directory is not None and args.stereo:
        raise ValueError(
            "pass either a directory (the folder health report) or "
            "--stereo WAV (one recording's candidate moments), not both."
        )
    if args.directory is not None:
        if os.path.isfile(args.directory):
            from . import audioin

            # Only inspect the WAV header; don't decode a file to print a hint.
            try:
                with audioin._open_wav(args.directory) as wav:
                    stereo = wav.getnchannels() == 2
            except (OSError, ValueError):
                stereo = False
            command = "scan --stereo" if stereo else "check"
            source = _recording_ref(args.directory, args.channel_flags)
            raise ValueError(f"{args.directory!r} is not a directory. Try: hotato {command} {source}")
        if args.out:
            raise ValueError(
                "--out names the single-recording candidates file; the "
                "folder health report writes its content-addressed report "
                "and envelope under hotato-output/."
            )
        return _cmd_scan_folder(args)
    if not args.stereo:
        raise ValueError(
            "hotato scan needs a directory (hotato scan ./calls -- the "
            "folder health report) or --stereo WAV (one recording's "
            "candidate moments)."
        )
    if args.against is not None or args.fail_on_worse or args.tolerance is not None:
        raise ValueError(
            "--against, --fail-on-worse and --tolerance apply to the folder "
            "mode (hotato scan DIR --against PREVIOUS), not to --stereo.")
    if args.cost_config:
        raise ValueError(
            "--cost-config applies to the folder health report "
            "(hotato scan DIR); for one recording's est. cost lines use "
            "hotato check RECORDING --cost-config FILE."
        )
    result = _scan.scan_recording(
        args.stereo,
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
        channel_explicit=args.channel_explicit,
        channel_known=args.channel_known,
        min_gap_sec=args.min_gap,
    )
    # A saved scan must resolve its own recording even when the result is
    # written to another directory or a namesake exists in the working dir.
    result["folder_path"] = os.path.dirname(os.path.abspath(args.stereo))
    if args.out or args.format == "json":
        from .contract import _sha256_file
        result["source_sha256"] = _sha256_file(args.stereo)
    if args.out:
        # The file gets EVERY candidate; --top caps only the stdout listing.
        _atomic_write_json(args.out, result)
        count = result["total_candidates"]
        print(f"wrote {count} candidate{'s' if count != 1 else ''} to {args.out}", file=sys.stderr)
    if args.format == "json":
        capped = dict(result)
        if args.top > 0:
            capped["candidates"] = result["candidates"][:args.top]
        from .scan import visible_note
        capped["note"] = visible_note(capped["note"], capped["candidates"])
        capped["shown"] = len(capped["candidates"])
        print(_errors.safe_json_dumps(capped, indent=2))
    else:
        print(_scan.render_text(result, top=args.top))
    return 0


def _cmd_trust(args) -> int:
    from . import trust as _trust

    report = _trust.trust_report(
        args.stereo,
        channel_map_confirmed=_channels_confirmed(args),
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
        diarize=getattr(args, "diarize", False),
        diarizer=getattr(args, "diarizer", "pyannote"),
        egress_opt_in=getattr(args, "egress_opt_in", False),
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(report, indent=2))
    else:
        print(_trust.render_text(report))
    # 0 when eligible for scan, 2 when not scorable (the report's own exit_code, which
    # matches the CLI's unusable-input convention).
    return int(report["exit_code"])


def _cmd_analyze(args) -> int:
    from . import analyze as _analyze

    aggregate, per_file = _analyze.analyze_folder(
        args.folder,
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
        min_gap_sec=args.min_gap,
        pre_sec=args.pre,
        post_sec=args.post,
    )
    if args.format == "json":
        # stdout is the machine surface: the ranked candidates capped by --top,
        # with the full count kept in total_candidates so nothing is hidden.
        capped = dict(aggregate)
        if args.top > 0:
            capped["candidates"] = aggregate["candidates"][:args.top]
        from .scan import visible_note
        capped["note"] = visible_note(capped["note"], capped["candidates"])
        capped["shown"] = len(capped["candidates"])
        text = _errors.safe_json_dumps(capped, indent=2)
        if args.out:
            _atomic_write_text(args.out, text + "\n")
            print(f"wrote ranked candidates JSON to {args.out}", file=sys.stderr)
        print(text)
        return 0
    # Default: the self-contained HTML dashboard with the hear-the-bug player.
    out = args.out or "hotato-analyze.html"
    sidecar = _analyze.write_report_json(aggregate, out, name=_analyze.DEFAULT_REPORT_JSON,
                                         top=args.top)
    html_str = _analyze.build_dashboard_html(
        aggregate, per_file, top=args.top, audio_top=args.audio_top,
        report_json=os.path.basename(sidecar),
    )
    _atomic_write_text(out, html_str)
    size = os.path.getsize(out)
    print(
        f"wrote analyze dashboard ({aggregate['total_candidates']} candidate "
        f"moments across {aggregate['calls_scanned']} calls"
        + (f", {aggregate['calls_skipped']} skipped" if aggregate['calls_skipped'] else "")
        + f") to {out}  [{size / 1048576.0:.1f} MB]",
        file=sys.stderr,
    )
    for s in aggregate["scanned"]:
        if s.get("not_judged"):
            print(f"  {s['source']}: {s['not_judged']}", file=sys.stderr)
    if not args.no_open:
        _try_open(out)
    return 0


def _cmd_init_group(args) -> int:
    """``hotato init`` with no subcommand: ``--auto`` auto-detects the stack
    and scaffolds a tuned starter kit; ``--agents`` on its own registers
    hotato with the agent config surfaces in the current project; otherwise
    (bare, or with --stack / --ci / --dry-run) it wires the turn-taking
    checks into the repo (see :mod:`hotato.initwire`)."""
    from . import initcmd as _initcmd

    if getattr(args, "auto", False):
        result = _initcmd.scaffold_auto(
            os.getcwd(), args.out, force=args.force,
        )
        if args.format == "json":
            print(_errors.safe_json_dumps(_initcmd.auto_result_json(result), indent=2))
        else:
            print(_initcmd.render_auto_text(result), end="")
        return 0
    wire = (getattr(args, "wire_stack", None) or getattr(args, "wire_ci", None)
            or getattr(args, "dry_run", False) or args.no_agents_md
            or not getattr(args, "agents", False))
    if wire:
        from . import initwire as _initwire

        result = _initwire.run_init(
            args.out, stack=args.wire_stack, ci=args.wire_ci,
            agents=not args.no_agents_md, dry_run=args.dry_run,
        )
        if args.format == "json":
            print(_errors.safe_json_dumps(_initwire.result_json(result), indent=2))
        else:
            print(_initwire.render_text(result), end="")
        return 0
    if getattr(args, "agents", False):
        result = _initcmd.register_agents(os.getcwd())
        if args.format == "json":
            print(_errors.safe_json_dumps(_initcmd.agents_result_json(result), indent=2))
        else:
            print(_initcmd.render_agents_text(result), end="")
        return 0
    raise AssertionError("unreachable: bare init wires the repo")


def _cmd_init_starter(args) -> int:
    from . import initcmd as _initcmd

    result = _initcmd.scaffold_starter(args.stack, args.out, force=args.force)
    if args.format == "json":
        print(_errors.safe_json_dumps(_initcmd.starter_result_json(result), indent=2))
    else:
        print(_initcmd.render_starter_text(result), end="")
    return 0


def _cmd_init_ci(args) -> int:
    from . import initcmd as _initcmd

    result = _initcmd.scaffold_ci(args.system, args.out, force=args.force)
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_initcmd.render_ci_text(result), end="")
    return 0


_DEMO_HEADER = "hotato check --demo --all: bundled calls an agent fails"
_DEMO_NOTE = ("these are two bundled calls -- a synthesized talk-over and a "
              "recorded provider-default call -- both failing; run it to see "
              "what Hotato catches.")


def _cmd_demo(args) -> int:
    # The packaged demo battery: a deterministically-synthesized talk-over
    # (fd-01, the agent talks over an addressed interruption) and an
    # operator-recorded probe call on a provider's DEFAULT interruption
    # settings (fd-02 false-stops on a backchannel). Both fail, on both
    # axes, so a first-time user hears exactly what Hotato catches: the [FAIL]
    # verdicts, both fix classes (config and engagement-control), the report
    # timelines, and the exact scored audio embedded under each one. Same
    # scorer, same envelope, same report as `run` and `doctor`; nothing new is
    # claimed. The clips are operator-recorded and MIT-licensed (see each
    # scenario's provenance block).
    from importlib import resources

    from . import report as _report

    demo_root = resources.files("hotato").joinpath("data", "demo", "failing")
    scenarios_dir = str(demo_root.joinpath("scenarios"))
    audio_dir = str(demo_root.joinpath("audio"))
    # cwd, not the system temp dir (see _browser_readable_target): a confined
    # snap browser cannot open a file:// URL under /tmp.
    from . import handoff as _handoff

    if args.include_audio and args.no_audio:
        raise ValueError("do not combine --include-audio with --no-audio")
    embed = args.include_audio or (not args.no_audio and not args.out)
    out = args.out
    if not out:
        # Same place as other reports; a page that carries audio goes in the
        # local/ folder, which is never the one to share.
        folder = os.path.join("hotato-output", "local") if embed else "hotato-output"
        os.makedirs(folder, exist_ok=True)
        out = os.path.join(folder, "hotato-demo-report.html")
    if args.include_audio:
        out = _handoff.contains_audio_name(out)
    page, env = _report.build_report_html(
        suite=SUITE_ID,
        stack="generic",
        scenarios_dir=scenarios_dir,
        audio_dir=audio_dir,
        embed_audio=embed,
    )
    if embed:
        page = _handoff.label_demo_view(page)
    else:
        _handoff.require_audio_free(page)
    _atomic_write_text(out, page)

    if args.format == "json":
        # stdout stays the pure machine envelope; the report path goes to stderr.
        _emit(env, "json")
        print(f"report: {out}", file=sys.stderr)
    else:
        print(_DEMO_HEADER)
        _emit(env, "text")
        if not args.fail:
            print("  (that is the score of the two calls, which fail on purpose; "
                  "this demo command ends with exit code 0)")
        print(_DEMO_NOTE)
        print(f"report: {out}" + ("  (contains the audio of the bundled demo calls)" if embed else ""))

    if not args.no_open:
        # In json mode the headless fallback hint goes to stderr, so stdout
        # stays exactly one JSON document.
        _try_open(out, hint_file=sys.stderr if args.format == "json" else None)

    if args.fail:
        # The real regression code (1: this battery fails by design).
        return process_exit_code(env)
    # Default exit 0: the failures are intentional, so a demo run never breaks
    # a script or a CI job that merely wanted to see the output.
    return 0


# --- describe: the generated capability manifest (machine-drivability) -----

def _scalar_type_name(py_type) -> str:
    if py_type is float:
        return "float"
    if py_type is int:
        return "int"
    return "str"


def _arg_type_name(action: argparse.Action) -> str:
    if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
        return "bool"
    if action.nargs in ("+", "*"):
        return f"list[{_scalar_type_name(action.type)}]"
    return _scalar_type_name(action.type)


def _manifest_arg(action: argparse.Action) -> "dict | None":
    """One argparse action -> a manifest arg entry, or None to skip an action
    that is not a real user-facing argument (-h/--help, and the subparsers
    action itself, which is walked separately as ``subcommands``)."""
    if isinstance(action, (argparse._HelpAction, argparse._SubParsersAction)):
        return None
    positional = not action.option_strings
    name = action.dest if positional else "/".join(action.option_strings)
    required = (action.nargs not in ("?", "*")) if positional else bool(action.required)
    default = action.default if action.default is not argparse.SUPPRESS else None
    entry = {
        "name": name,
        "type": _arg_type_name(action),
        "required": required,
        "default": default,
        "help": action.help or "",
    }
    if action.choices:
        entry["choices"] = list(action.choices)
    return entry


def _describe_subcommand(name: str, parser: argparse.ArgumentParser, prefix: str) -> dict:
    """Walk one subparser (recursing into any nested subparsers, e.g.
    ``benchmark compare`` / ``fixture create``) into a manifest entry."""
    full_name = f"{prefix} {name}".strip()
    args = []
    subcommands = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub_name, sub_parser in action.choices.items():
                subcommands.append(_describe_subcommand(sub_name, sub_parser, full_name))
            continue
        entry = _manifest_arg(action)
        if entry is not None:
            args.append(entry)
    out = {
        "name": full_name,
        "purpose": parser.description or parser.format_usage().strip(),
        "args": args,
    }
    if not prefix:
        # Top-level commands carry their surface: "public" (listed in
        # --help) or "hidden" (runs as typed, not listed). Nested subcommands
        # inherit the surface of their top-level parent.
        reg = _commands.get(name)
        listed = name in _PUBLIC_SURFACE or (reg is not None and reg.listed)
        out["surface"] = "public" if listed else "hidden"
        out["canonical"] = name
        if reg is not None:
            # a command a package registered (hotato.commands) states its own codes
            out["registered"] = True
            out["exit_codes"] = [{"code": c, "meaning": m} for c, m in reg.exit_codes]
    row = _retire.removed_row(full_name.split())
    if row is not None:
        out["removed"] = {"in": row.removed_in, "replacement": row.new, "note": row.why}
    if full_name in _EXIT_CODES:
        out["exit_codes"] = [
            {"code": code, "meaning": meaning}
            for code, meaning in _EXIT_CODES[full_name]
        ]
    if subcommands:
        out["subcommands"] = subcommands
    return out


def build_capability_manifest(include_registered: bool = True,
                              entry_points: bool = True) -> dict:
    """Generate the CAPABILITY MANIFEST straight from ``build_parser()``'s own
    argparse structure: every subcommand's name, purpose, argument list, and
    documented exit codes, plus the tool version and the schema URLs. This
    is the ``hotato describe`` payload -- one call for an agent to learn the
    whole CLI instead of scraping --help across every subcommand. Because it
    is generated from the live parser (not hand-maintained), it can never
    drift from the real flags; it is otherwise pure and deterministic."""
    from importlib import resources

    parser = build_parser(include_registered=include_registered, entry_points=entry_points)
    if not include_registered:
        registered = frozenset()
    elif entry_points:
        registered = _commands.registered_names()
    else:
        registered = frozenset(c.name for c in _commands.in_package())
    subs_action = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subs_action = action
            break
    # The internal code paths behind the public commands (retire.fold) are
    # not commands anyone types, so the manifest leaves them out.
    subcommands = [
        _describe_subcommand(name, sub_parser, "")
        for name, sub_parser in (subs_action.choices.items() if subs_action else ())
        if name in _PUBLIC_SURFACE or name in _HIDDEN_COMMANDS or name in registered
    ]
    # These options belong to the delegated parser only. Describe them with
    # their real defaults without accepting them on an ordinary whole-call check.
    check = next(c for c in subcommands if c["name"] == "check")
    for mode, target, flags in (
        ("--rank", "investigate", {"--top", "--min-gap", "--state"}),
        ("--trust-only", "trust", {"--diarize", "--diarizer", "--egress-opt-in"}),
    ):
        for action in subs_action.choices[target]._actions:
            if flags.intersection(action.option_strings):
                arg = _manifest_arg(action)
                arg["help"] = f"with {mode}: {arg['help']}"
                check["args"].append(arg)

    def _schema_id(filename: str) -> str:
        return json.loads(
            resources.files("hotato").joinpath("schema", filename)
            .read_text(encoding="utf-8")
        )["$id"]

    return {
        "tool": _errors.TOOL,
        "schema_version": _errors.SCHEMA_VERSION,
        "version": __version__,
        "stability": " ".join(_STABILITY_STATEMENT.split()),
        # core_loop is the first-run funnel every other surface documents
        # (README first screenful, `hotato --help`, llms.txt); deep_loop is the
        # longer path from first touch to a CI gate, the same tuple AGENTS.md
        # renders. An agent reading describe gets the same start as a human.
        "core_loop": [
            {"step": i, "command": cmd, "purpose": blurb}
            for i, (cmd, blurb) in enumerate(_START_HERE_STEPS, 1)
        ],
        "deep_loop": [
            {"step": i, "command": cmd, "purpose": blurb}
            for i, (cmd, blurb) in enumerate(_CORE_LOOP_STEPS, 1)
        ],
        "schemas": {
            "envelope": _schema_id("envelope.v1.json"),
            "envelope_v2": _schema_id("envelope.v2.json"),
            "error": _schema_id("error.v1.json"),
        },
        "subcommands": subcommands,
    }


def _render_describe_text(manifest: dict) -> str:
    lines = [f"hotato {manifest['version']} -- capability manifest"]
    lines.append("schemas: " + " ".join(
        f"{name}={url}" for name, url in manifest["schemas"].items()
    ))
    if manifest.get("stability"):
        lines.append(manifest["stability"])
    lines.append("")
    for key, heading in (
        ("core_loop", "core loop -- five steps, on your own calls:"),
        ("deep_loop", "deep loop -- the demo-first path to a CI gate:"),
    ):
        if manifest.get(key):
            lines.append(heading)
            for step in manifest[key]:
                lines.append(
                    f"  {step['step']}  {step['command'].ljust(38)} {step['purpose']}"
                )
            lines.append("")

    def _walk(cmds, indent=""):
        for c in cmds:
            lines.append(f"{indent}hotato {c['name']}")
            if c.get("removed"):
                r = c["removed"]
                use = f"use: hotato {r['replacement']}" if r["replacement"] else r["note"]
                lines.append(f"{indent}  (removed in {r['in']}; {use})")
            if c.get("purpose"):
                lines.append(f"{indent}  {c['purpose']}")
            for a in c["args"]:
                tag = "required" if a["required"] else f"default={a['default']!r}"
                lines.append(f"{indent}    {a['name']} ({a['type']}, {tag}): {a['help']}")
            if c.get("exit_codes"):
                codes = ", ".join(f"{e['code']}={e['meaning']}" for e in c["exit_codes"])
                lines.append(f"{indent}    exit codes: {codes}")
            if c.get("subcommands"):
                _walk(c["subcommands"], indent + "  ")

    _walk(manifest["subcommands"])
    return "\n".join(lines) + "\n"


def _cmd_describe(args) -> int:
    manifest = build_capability_manifest()
    if args.format == "json":
        print(_errors.safe_json_dumps(manifest, indent=2))
    else:
        print(_render_describe_text(manifest), end="")
    return 0


def _cmd_pr_comment(args) -> int:
    from . import pr_report as _report

    if args.max_rows < 1:
        raise ValueError(f"--max-rows must be 1 or more, got {args.max_rows}")
    for flag, value in (("--run-url", args.run_url),
                        ("--artifact-url", args.artifact_url)):
        if value is not None and _report.safe_url(value) is None:
            raise ValueError(
                f"{flag} {value!r}: not a plain https:// URL (no spaces,"
                " quotes, brackets or parentheses)")
    # Offline rendering from result files already on disk. The one optional
    # write besides --out is --cards (SVG evidence cards); nothing here reaches
    # the network -- posting the comment is the Action's separate step.
    doc, err = _report.load_result(args.result)
    if doc is None:
        raise ValueError(f"RESULT {args.result!r}: {err}")
    base_doc, base_note = None, None
    if args.base:
        if not os.path.isfile(args.base):
            base_note = ("No base result is available for this run (the base "
                         "branch has not produced one yet), so there is "
                         "nothing to compare against.")
        else:
            base_doc, base_err = _report.load_result(args.base)
            if base_doc is None:
                base_note = (f"The base result could not be used ({base_err}),"
                             " so there is nothing to compare against.")
    records = (_report.load_records_index(args.records_index)
               if args.records_index else {})
    cards = (_report.render_cards(doc, args.cards, result_path=args.result,
                                  limit=args.max_rows)
             if args.cards else {})
    md = _report.render_pr_report(
        doc, base_doc=base_doc, base_note=base_note,
        base_label=args.base_label, records=records, cards=cards,
        run_url=args.run_url, artifact_url=args.artifact_url,
        artifact_root=args.artifact_root, reproduce=args.reproduce,
        max_rows=args.max_rows,
    )
    if args.format == "json":
        units = _report.units_of(doc)
        payload = {
            "kind": "hotato.pr-report",
            "version": "1",
            "marker": _report.MARKER,
            "verdict": _report.verdict_of(doc, units),
            "source_kind": doc.get("kind"),
            "compared": base_doc is not None
            and base_doc.get("kind") == doc.get("kind"),
            "cards": {k: _report._rel(v, args.artifact_root)
                      for k, v in sorted(cards.items())},
            "markdown": md,
        }
        text = _errors.safe_json_dumps(payload, indent=2, sort_keys=True) + "\n"
    else:
        text = md
    if args.out:
        _atomic_write_text(args.out, text)
        print(f"wrote PR comment to {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def _cmd_badge(args) -> int:
    from . import badge as _badge

    text = _badge.render(args.result)
    raw_url = args.url or _badge.github_raw_url(args.out, branch=args.branch)
    if not raw_url:
        raise ValueError(
            "could not derive the badge JSON's raw URL from the git remote "
            "(not a git checkout, no origin, or not a GitHub remote); pass "
            "--url with the public raw URL of " + args.out)
    parent = os.path.dirname(os.path.abspath(args.out))
    os.makedirs(parent, exist_ok=True)
    _atomic_write_text(args.out, text)
    print(f"wrote {args.out}", file=sys.stderr)
    print("Commit that file, then add this line to your README:", file=sys.stderr)
    print(_badge.readme_snippet(raw_url))
    return 0


# The canonical deep loop: one linear path, first touch to a CI gate. It is the
# single source of truth for `hotato describe`'s deep_loop and the AGENTS.md
# scaffold (src/hotato/initcmd.py); docs/GETTING-STARTED.md walks the same
# commands. Keep the commands byte identical across those surfaces. The block
# atop `hotato --help` and describe's core_loop render _START_HERE_STEPS: the
# first-run funnel
# (autopsy -> scan -> health -> pin -> prove) that matches the README's first
# screenful.
_CORE_LOOP_STEPS = (
    ("hotato check --demo", "see it catch a failure on the bundled calls"),
    ("hotato check ./call.wav", "score your own two-channel recording"),
    ("hotato pin apx-<id>", "commit the caught moment as a regression"),
    ("hotato init ci", "add the CI gate to your repository"),
    ("hotato prove --contracts contracts/", "re-score the stored clips; add --replay-agent to test the agent"),
)

# The first run rendered atop `hotato --help`, in lockstep with the README
# quickstart and docs/GETTING-STARTED.md: a finding on the bundled call, your
# own call (or pull one), pin it, prove it in CI.
_START_HERE_STEPS = (
    ("hotato check --demo --platform vapi", "a finding on a bundled call and the setting to check"),
    ("hotato check ./call.wav", "your own two-channel call recording"),
    ("hotato scan --from vapi", "or pull recent calls from Vapi, Retell or Twilio"),
    ("hotato pin apx-<id>", "pin the finding as a contract in your repo"),
    ("hotato prove --contracts contracts", "re-score the stored clips; add --replay-agent to test the agent"),
)

# One line per first-run command, in display order.
_FIRST_RUN_COMMANDS = {
    "check": "Find timing problems in a call recording.",
    "scan": "Look for incidents across recordings.",
    "pin": "Save one incident as a contract.",
    "prove": "Re-score clips; add --replay-agent to run an agent.",
    "init": "Set up checks in this project.",
}


def _get_started_block() -> str:
    """The first-run block: numbered, one command per step."""
    lines = ["THE FIRST RUN -- a first finding in under a minute (5 s install, 0.4 s check):"]
    for i, (cmd, blurb) in enumerate(_START_HERE_STEPS, 1):
        lines.append(f"  {i}  {cmd.ljust(38)} {blurb}")
    return "\n".join(lines)


class _CompactHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Keep the first screen short without changing parser registrations."""

    def _format_action(self, action):
        if not isinstance(action, argparse._SubParsersAction):
            return super()._format_action(action)
        return "  <command>\n" + "".join(
            f"    {name:<12}{description}\n"
            for name, description in _FIRST_RUN_COMMANDS.items())


# --- the public surface (2.0) -----------------------------------------------
#
# ONE registration layer decides every command's visibility. `hotato --help`
# lists ONLY the five public commands below. Every other registered parser is
# hidden: an argparse subparser is listed in the parent's help only when
# ``add_parser`` received a ``help=`` kwarg, so dropping it hides the entry.
# Hidden parsers are either commands that still run as typed (retire.EXEMPT:
# connect, describe, contract, analyze, pr comment, record render) or the
# internal code paths a public command folds into (retire.fold); typing an
# internal name prints its retire.REMOVED line and exits 2.
_PUBLIC_SURFACE = frozenset(_FIRST_RUN_COMMANDS)

#: Hidden commands that still run as typed (not in --help).
_HIDDEN_COMMANDS = frozenset({"connect", "describe", "contract", "analyze", "pr", "record"})

# The stability statement, stated once and rendered on the --help epilog tail
# and the describe manifest.
_STABILITY_STATEMENT = (
    "The public commands are durable. Commands removed in 2.0 print one line\n"
    "saying what replaced them or where they went (docs/RETIRED.md)."
)


class _SurfaceRouter:
    """The single registration layer for the public surface.

    Wraps the top-level subparsers action. A public command registers
    untouched (and so is listed in ``hotato --help``). Any other command has
    its ``help=`` stripped, so argparse registers the parser without listing
    it. A command a package registers (hotato.commands) passes ``listed=``
    to decide for itself. Everything else delegates to the wrapped action.
    """

    def __init__(self, action: argparse._SubParsersAction, *, full_help: bool):
        self._action = action
        self.full_help = full_help
        self.hidden_help = {}

    def add_parser(self, name: str, *, listed=None, **kwargs) -> argparse.ArgumentParser:
        if listed is None:
            listed = name in _PUBLIC_SURFACE or (self.full_help and name in _HIDDEN_COMMANDS)
        elif self.full_help:
            # All registered commands, including those normally unlisted.
            listed = True
        if not listed:
            help_line = kwargs.pop("help", None) or ""
            self.hidden_help[name] = " ".join(help_line.split())
        return self._action.add_parser(name, **kwargs)

    def __getattr__(self, attr):
        return getattr(self._action, attr)


def build_parser(include_registered: bool = True,
                 entry_points: bool = True, *, full_help: bool = False) -> argparse.ArgumentParser:
    """The whole CLI. ``include_registered=False`` leaves out the commands
    packages register through hotato.commands (the built-ins only);
    ``entry_points=False`` keeps this package's own commands and leaves out
    third-party plugins (what the generated docs describe)."""
    p = SafeParser(
        prog="hotato",
        description=(
            "Your voice agent talks over people. hotato has the timestamps.\n"
            "It finds where on your real calls, names the setting to check, "
            "and replays the caller against your agent in CI.\n\n"
            + _get_started_block()
            + "\n\n"
            "Reads call recordings on your machine. Scoring runs offline; hotato connects\n"
            "out only to services you configure. Caller and agent on separate channels\n"
            "gives talk-over and barge-in; a mono file gets silence timing only.\n"
            "Measured timings, no accuracy percentage. MIT."
        ),
        epilog=(
            "Pull from a platform: hotato scan --from STACK (vapi, retell, twilio, telnyx,\n"
            "bland, synthflow, millis, elevenlabs, cartesia); store the key once with\n"
            "hotato connect.\n"
            f"The GitHub Action: uses: attenlabs/hotato@v{__version__} (docs/CI.md).\n\n"
            + _STABILITY_STATEMENT + "\n"
            "Exit codes: 0 pass, 1 regression, 2 refuse."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter if full_help else _CompactHelpFormatter,
    )
    if not full_help:
        p.description = ("Your voice agent talks over people. hotato has the timestamps.\n"
                         "Measured timings, no accuracy percentage.")
        p.epilog = "All commands: hotato --help-all"
    p.add_argument("--version", action="version", version=f"hotato {__version__}")
    p.add_argument("--no-attribution", action="store_true",
                   help="leave the one \"made with hotato\" footer line off "
                        "every HTML report this run writes (same as "
                        "HOTATO_NO_ATTRIBUTION=1)")
    # Not required: bare `hotato` prints the first-run guide (score your OWN call),
    # rather than an argparse usage error.
    # metavar collapses the command names into one token in the usage line and
    # the positional-arguments header, so a newcomer reads the GET STARTED loop
    # first. The router narrows the listing below it to the public surface;
    # every other command registers unlisted and stays callable (see
    # _SurfaceRouter above).
    sub = _SurfaceRouter(
        p.add_subparsers(dest="command", required=False, metavar="<command>"),
        full_help=full_help,
    )

    r = sub.add_parser(
        "run",
        help="score one recording, or run the synthetic self-test battery",
        description=(
            "Score one dual-channel recording's turn-taking, or run the "
            "bundled synthetic self-test battery. Scoring runs offline; hotato "
            "connects only to services you configure. There is no accuracy "
            "percentage anywhere: results are reproducible timing measurements with every threshold "
            "exposed and every frame inspectable (see --dump-frames)."
        ),
        epilog=(
            _exit_codes_epilog("run") + "\n\n"
            "Scoring runs offline; hotato connects only to services you configure. There is no "
            "accuracy percentage anywhere -- results are reproducible timing "
            "measurements with every threshold exposed and every frame inspectable "
            "(see --dump-frames).\n\n" + _LABEL_NOTE
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # single-recording inputs
    r.add_argument("--stereo", help="two-channel WAV (caller on one channel, agent on the other)")
    r.add_argument("--caller", help="mono WAV of the caller channel")
    r.add_argument("--agent", help="mono WAV of the agent channel")
    r.add_argument("--aligned", action="store_true", help=_ALIGNED_HELP)
    r.add_argument("--onset", type=float, default=None, help="caller onset in seconds (else auto-detected)")
    r.add_argument("--expect", default="yield", choices=["yield", "hold"],
                   help="expected behaviour for a single recording: 'yield' (stop for the caller) or 'hold' (keep the floor; the caller event is a backchannel)")
    r.add_argument("--max-talk-over", type=float, default=None, help="fail if talk-over exceeds this many seconds")
    r.add_argument("--max-time-to-yield", type=float, default=None, help="fail if the yield is slower than this many seconds")
    # battery input
    r.add_argument("--suite", nargs="?", const=SUITE_ID, default=None,
                   help=f"run a labelled battery instead of a single file (default suite: {SUITE_ID!r})")
    r.add_argument("--scenarios", default=None, help="dir of scenario JSON labels (defaults to the bundled battery)")
    r.add_argument("--audio", default=None, help="dir of scenario audio (defaults to the bundled fixtures)")
    # shared
    r.add_argument("--stack", default="generic",
                   choices=["generic", "vapi", "twilio", "livekit", "pipecat", "retell"],
                   help="voice stack the recording came from (livekit|pipecat|vapi|generic); tunes the config-fix knob names")
    r.add_argument("--backend", default="energy", choices=["energy", "neural"],
                   help="VAD backend for a single recording: 'energy' (default -- the "
                        "deterministic REFERENCE behind every published number) or "
                        "'neural' (OPTIONAL, non-reference cross-check via the [neural] "
                        "extra; tightens onset precision but does NOT recover intent -- a "
                        "cough still reads as speech energy, and no accuracy is claimed). "
                        "The --suite self-test always uses the energy reference. Without "
                        "the [neural] extra installed, --backend neural errors cleanly.")
    # single-channel (mono) scoring via the opt-in, quality-gated [diarize] front-end
    r.add_argument("--mono", default=None, metavar="WAV",
                   help="single-channel WAV to score by first separating it into "
                        "caller/agent via speaker diarization (requires --diarize). "
                        "The dual-channel --stereo path stays the gold reference.")
    r.add_argument("--diarize", action="store_true",
                   help="separate a --mono recording into caller/agent via speaker "
                        "diarization, then score it. Quality-gated: below the "
                        "confidence bar the verdict is labeled indicative only (no "
                        "SLA gate fires) and a non-separable file is not scorable "
                        "(exit 2). Opt-in [diarize] extra; absent it errors cleanly "
                        "and NEVER scores raw mono.")
    r.add_argument("--diarizer", default="pyannote",
                   choices=["pyannote", "sortformer", "pyannoteai"],
                   help="diarizer backend for --mono: 'pyannote' (local, offline, "
                        "CPU-viable, default), 'sortformer' (local, GPU, best "
                        "self-hostable on phone), 'pyannoteai' (HOSTED, best "
                        "absolute, needs --egress-opt-in)")
    r.add_argument("--caller-speaker", default=None, metavar="LABEL",
                   help="override the caller<-speaker mapping (e.g. SPEAKER_00) "
                        "instead of the floor-dominance proposal")
    r.add_argument("--agent-speaker", default=None, metavar="LABEL",
                   help="override the agent<-speaker mapping (e.g. SPEAKER_01)")
    r.add_argument("--egress-opt-in", action="store_true",
                   help="permit the HOSTED --diarizer pyannoteai to upload your "
                        "audio off this machine (audio leaves this machine); local "
                        "backends never need this")
    # optional, non-reference transcript CONTEXT layer (faster-whisper)
    r.add_argument("--transcribe", action="store_true",
                   help="attach a transcript as CONTEXT next to the score (opt-in "
                        "[transcribe] extra, faster-whisper, fully offline). It NEVER "
                        "changes did_yield / talk_over_sec / time_to_yield / the "
                        "verdict -- the same run without --transcribe is byte-identical "
                        "on timing. Needs a single audio file (--stereo, or --mono "
                        "--diarize); not supported with separate --caller/--agent. "
                        "Absent the extra, errors cleanly and never skips silently.")
    r.add_argument("--transcribe-model", default="base.en", metavar="NAME",
                   help="faster-whisper model name or local path (default base.en)")
    r.add_argument("--transcribe-device", default="auto", choices=["auto", "cpu", "cuda"],
                   help="device for --transcribe (default auto: cuda if available, else cpu)")
    r.add_argument("--transcribe-cache-dir", default=None, metavar="DIR",
                   help="the content-addressed transcript cache (default: "
                        "~/.hotato/transcribe-cache); a cache hit replays a "
                        "byte-identical transcript and skips the model")
    r.add_argument("--no-transcribe-cache", action="store_true",
                   help="re-transcribe fresh and DIFF against the cached "
                        "transcript, surfacing drift instead of replaying")
    r.add_argument("--no-transcribe-store", action="store_true",
                   help="do not read or write the transcript cache at all "
                        "(every --transcribe run transcribes fresh; no drift "
                        "baseline is kept)")
    r.add_argument("--caller-channel", type=_channel_arg, default=0)
    r.add_argument("--agent-channel", type=_channel_arg, default=1)
    r.add_argument("--confirm-channels", action="store_true",
                   help="confirm the caller/agent channel mapping is correct, "
                        "suppressing the channel-mapping caveat a suspected swap "
                        "(caller-dominant timing) otherwise attaches to a scored "
                        "--stereo verdict. (Genuine cross-channel leakage still "
                        "refuses the verdict as not-scorable, exit 2 -- confirming "
                        "the mapping does not fix echo bleed.)")
    r.add_argument("--snr-gate-db", type=float, nargs="?",
                   const=SNR_GATE_DEFAULT_DB, default=None, metavar="DB",
                   help="refuse to score (not-scorable, exit 2) when either channel's "
                        "estimated stationary noise floor sits within the energy VAD's "
                        "dynamic margin of its speech (estimated SNR below DB; bare flag = "
                        f"{SNR_GATE_DEFAULT_DB:.1f}, which equals dyn_margin_db, the point where "
                        "the yield verdict is no longer trustworthy); off by default, and a "
                        "gated run carries the per-channel snr_estimate block on the event")
    r.add_argument("--format", default="text", choices=["json", "text"],
                   help="output format (default text; use json for the machine envelope)")
    r.add_argument("--dump-frames", default=None, metavar="PATH",
                   help="write the per-frame VAD evidence (t_sec, per-channel dBFS, "
                        "active flags, threshold and noise floor for both channels) "
                        "to PATH as JSON, so every reported number is re-derivable "
                        "by hand; requires a single recording (--stereo or --caller/--agent)")
    r.add_argument("--echo-gate", action="store_true",
                   help="hold a yield out of the verdict (mark it not-scorable) when it "
                        "coincides with high cross-channel echo coherence, i.e. the agent "
                        "most likely heard its own audio bleed rather than a real caller; "
                        "off by default, and the additive signals.echo block is always "
                        "reported either way")
    r.add_argument("--no-fail", action="store_true", help=_retire.NO_FAIL_HELP)
    r.set_defaults(func=_cmd_run)

    # --- setup: scaffold the exact recording config for a stack -----------
    s = sub.add_parser(
        "setup",
        help="print the exact dual-channel recording config for a stack",
        description=(
            "Print the copy-paste recording scaffold for your stack: how to turn on "
            "dual-channel / two-track / stereo capture so caller and agent stay on "
            "separate channels, plus the command to score the result."
        ),
        epilog=_exit_codes_epilog("setup"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    s.add_argument("--stack", required=True, choices=list(_capture.SETUP_STACKS),
                   help="voice stack to scaffold")
    s.set_defaults(func=_cmd_setup)

    # --- connect: one-time credential capture for pull/sweep --------------
    cn = sub.add_parser(
        "connect",
        help="store a stack's API key once (file mode 0600, this machine only), "
             "so every later command finds it",
        description=(
            "Capture a voice stack's API credentials ONCE, run a lightweight live "
            "auth check (list one recent call, unless --no-verify), and store them "
            "in ~/.hotato/connections.json with file mode 0600. The credentials "
            "stay on this machine and are sent only to the vendor's own API, never "
            "to Hotato. After connecting, `hotato scan --from STACK` needs no "
            "--api-key. Connectable stacks are the vendor-hosted-recording ones "
            f"({', '.join(_capture.CONNECT_STACKS)}); "
            "LiveKit/Pipecat are capture-in-your-infra (use `hotato "
            "connect --setup livekit`)."
        ),
        epilog=(
            _exit_codes_epilog("connect") + "\n\n"
            "Examples:\n"
            "  hotato connect vapi --api-key YOUR_API_KEY\n"
            "  VAPI_API_KEY=YOUR_API_KEY hotato connect vapi\n"
            "  hotato connect twilio --account-sid AC... --auth-token AUTH_TOKEN\n"
            "  hotato connect synthflow --api-key YOUR_API_KEY --model-id MODEL_ID\n"
            "  hotato connect elevenlabs --api-key YOUR_API_KEY --agent-id AGENT_ID\n"
            "  hotato connect telnyx --api-key YOUR_API_KEY\n"
            "\n"
            "the second form reads the key from the environment instead of a flag."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cn.add_argument("stack", choices=list(_capture.CONNECT_STACKS),
                    help="voice stack to connect")
    _add_cred_args(cn)
    cn.add_argument("--no-verify", action="store_true",
                    help="skip the live auth check; just store the credentials")
    # documented here, run by retire.fold(): `connect --setup STACK` prints the
    # stack's capture setup for every stack in SETUP_STACKS
    cn.add_argument("--setup", metavar="STACK", default=argparse.SUPPRESS,
                    help="instead of connecting, print STACK's capture setup; "
                         "STACK is one of: "
                         + ", ".join(_capture.SETUP_STACKS))
    _add_format_arg(cn)
    cn.set_defaults(func=_cmd_connect)

    # --- sweep: pull recent recordings then analyze them in one flow ------
    sw = sub.add_parser(
        "sweep",
        help="connect once, then pull + analyze every recent real call in one "
             "command",
        description=(
            "The flagship 'connect once, see every turn-taking problem across all "
            "your real calls' flow: pull a stack's recent recordings (see `hotato "
            "pull`), then run the exact same zero-config analyze as `hotato "
            "analyze` over the pulled folder. Writes ONE self-contained, offline "
            "HTML dashboard of the ranked candidate turn-taking moments across "
            "every call, with the hear-the-bug audio player on the top moments. "
            "Dual-channel stacks give separated scoring; mono/mixed stacks require "
            "--allow-mono and cannot be attributed per party (they surface as "
            "skipped in the dashboard). Candidates are MEASURED timing moments you "
            "review and label, never verdicts and never intent. Offline; no "
            "accuracy percentage anywhere. `--demo` runs the same flow over the "
            "two bundled real demo calls with no stack, no credentials and no "
            "network, so the first sweep works before anything is connected."
        ),
        epilog=(
            _exit_codes_epilog("sweep") + "\n\n"
            "Examples:\n"
            "  hotato scan --from vapi --demo\n"
            "  hotato scan --from vapi --since 7d\n"
            "  hotato scan ./calls\n"
            "  hotato scan --from twilio --limit 100 --out calls.html\n"
            "  hotato scan --from retell --call-id c1 --call-id c2\n"
            "\n"
            "--demo uses bundled real calls (zero setup); --stack pulls then "
            "builds the dashboard; with no --stack, sweep uses your only "
            "connected stack.\n\n"
            + _LABEL_NOTE
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sw.add_argument("--stack", default=None, choices=list(_capture.PULL_STACKS),
                    help="stack to sweep (optional if exactly one is connected)")
    sw.add_argument("--since", default=None, metavar="WINDOW",
                    help="only recordings newer than this window, e.g. 7d, 12h, 2w")
    sw.add_argument("--limit", type=int, default=50,
                    help="max recordings to pull before analyzing (default 50)")
    sw.add_argument("--call-id", action="append", metavar="ID",
                    help="sweep explicit recording ids (repeatable); default is "
                         "the vendor's recent-call list")
    sw.add_argument("--allow-mono", action="store_true",
                    help="allow sweeping mono/mixed stacks (degraded; they cannot "
                         "be scored per party and surface as skipped)")
    sw.add_argument("--demo", action="store_true",
                    help="sweep the two bundled real demo calls instead of a "
                         "stack: no credentials, no network, zero setup. Takes "
                         "no stack, credential, or pull flags")
    _add_cred_args(sw)
    sw.add_argument("--dir", default=None, metavar="DIR",
                    help="download directory for the pulled recordings "
                         "(default hotato-sweep-<stack>)")
    sw.add_argument("--caller-channel", type=_channel_arg)
    sw.add_argument("--agent-channel", type=_channel_arg)
    sw.add_argument("--top", type=int, default=25,
                    help="cap the ranked moments shown (0 shows all; default 25)")
    sw.add_argument("--audio-top", type=int, default=8,
                    help="embed the hear-the-bug player for the top N moments "
                         "(default 8)")
    sw.add_argument("--pre", type=float, default=2.0,
                    help="seconds kept BEFORE each moment (default 2.0)")
    sw.add_argument("--post", type=float, default=4.0,
                    help="seconds kept AFTER each moment (default 4.0)")
    sw.add_argument("--min-gap", type=float, default=2.0,
                    help="minimum response gap in seconds to surface (default 2.0)")
    sw.add_argument("--format", default="html", choices=["html", "json"],
                    help="output: 'html' dashboard (default) or 'json' ranked "
                         "candidates + a pull summary")
    sw.add_argument("--out", default=None, metavar="PATH",
                    help="where to write the dashboard (default "
                         "hotato-sweep-<stack>.html)")
    sw.add_argument("--no-open", action="store_true",
                    help="do not launch a browser for the HTML dashboard")
    sw.add_argument("--notify", action="append", default=None, metavar="URL",
                    help="POST a JSON summary (counts, top candidate timing, "
                         "local artifact paths -- no audio, no credentials, no "
                         "transcript) to this webhook URL when the sweep "
                         "finishes; repeatable. Off by default; fails open (a "
                         "down webhook never breaks the sweep). "
                         "See docs/EGRESS.md")
    sw.set_defaults(func=_cmd_sweep)

    # --- report: one self-contained, offline HTML page with per-event timelines
    rp = sub.add_parser(
        "report",
        help="render a shareable, self-contained HTML report with per-event timelines",
        description=(
            "Render ONE self-contained HTML file (inline CSS + inline SVG, zero "
            "external requests, opens offline by double-click). For every event it "
            "draws a to-scale caller/agent activity timeline from the real frame "
            "data: the overlap shaded, the caller-onset and yield markers, the "
            "measured talk-over seconds, expected-vs-actual, a PASS/FAIL chip, and "
            "the exact ScoreConfig thresholds used. Every number is a real "
            "measurement; there is no accuracy percentage anywhere."
        ),
        epilog=(
            _exit_codes_epilog("report") + "\n\n"
            "Examples:\n"
            "  hotato report --stereo call.wav --out report.html\n"
            "  hotato report --stereo call.wav --embed-audio --out report.html\n"
            "  hotato report --caller a.wav --agent b.wav --expect yield --out r.html\n"
            "  hotato report --stereo call.wav --trace voice_trace.jsonl --out report.html\n"
            "  hotato report --suite barge-in --out selftest.html"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rp.add_argument("--stereo", help="two-channel WAV (caller on one channel, agent on the other)")
    rp.add_argument("--caller", help="mono WAV of the caller channel")
    rp.add_argument("--agent", help="mono WAV of the agent channel")
    rp.add_argument("--aligned", action="store_true", help=_ALIGNED_HELP)
    rp.add_argument("--onset", type=float, default=None, help="caller onset in seconds (else auto-detected)")
    rp.add_argument("--expect", default="yield", choices=["yield", "hold"],
                    help="expected behaviour: 'yield' (stop for the caller) or 'hold' (keep the floor)")
    rp.add_argument("--max-talk-over", type=float, default=None, help="fail if talk-over exceeds this many seconds")
    rp.add_argument("--max-time-to-yield", type=float, default=None, help="fail if the yield is slower than this many seconds")
    rp.add_argument("--suite", nargs="?", const=SUITE_ID, default=None,
                    help=f"render a labelled battery instead of a single file (default suite: {SUITE_ID!r})")
    rp.add_argument("--scenarios", default=None, help="dir of scenario JSON labels (defaults to the bundled battery)")
    rp.add_argument("--audio", default=None, help="dir of scenario audio (defaults to the bundled fixtures)")
    rp.add_argument("--stack", default="generic",
                    choices=["generic", "vapi", "twilio", "livekit", "pipecat", "retell"],
                    help="voice stack the recording came from (labels the fix knob only)")
    rp.add_argument("--caller-channel", type=_channel_arg, default=0)
    rp.add_argument("--agent-channel", type=_channel_arg, default=1)
    rp.add_argument("--embed-audio", action="store_true",
                    help="embed the exact scored audio under each timeline as an "
                         "inline base64 WAV with a native player. The report stays "
                         "ONE self-contained offline file (zero external requests); "
                         "it just grows by roughly the audio size, printed when "
                         "done. Any file over 8 MB is noted and skipped. HTML "
                         "format only.")
    rp.add_argument("--format", default="html", choices=["html", "md"],
                    help="report format: 'html' (self-contained page, default) or "
                         "'md' (same content as Markdown tables). For PDF, print "
                         "the HTML from any browser; the page ships print CSS.")
    rp.add_argument("--base", default=None, metavar="BASE.json",
                    help="a previous envelope JSON (hotato run --suite barge-in --format json > "
                         "base.json) to compare against: renders per-scenario "
                         "talk-over and time-to-yield deltas with clear "
                         "worse/better marks")
    rp.add_argument("--trace", default=None, metavar="voice_trace.jsonl",
                    help="a hotato voice trace (a hotato.voice_trace.v1 "
                         "JSONL) to render as a collapsed 'Trace "
                         "(context, not a score)' section: discrete voice-"
                         "pipeline events (TTS cancel/stop, ASR partials, tool "
                         "calls) shown alongside the timing. Context only, "
                         "never scored; a redacted span shows [redacted].")
    rp.add_argument("--otel", default=None, metavar="FILE",
                    help="an OTel trace file (OTLP JSON), parsed in memory with the same "
                         "redaction defaults and attached like --trace. When "
                         "its spans carry Pipecat or LiveKit STT/LLM/TTS "
                         "stages, the report adds the per-stage latency table "
                         "(P50/P95 per stage, n shown; see "
                         "docs/LATENCY-STAGES.md).")
    rp.add_argument("--out", default=None, metavar="PATH",
                    help="where to write the report (default hotato-report.html, "
                         "or hotato-report.md with --format md)")
    rp.add_argument("--no-fail", action="store_true", help=_retire.NO_FAIL_HELP)
    rp.set_defaults(func=_cmd_report)

    # --- export: research-grade CSVs + the envelope --------------------------
    x = sub.add_parser(
        "export",
        help="write research CSVs (events.csv, frames.csv) plus envelope.json",
        description=(
            "Score a recording (or the bundled battery) exactly like `hotato run` "
            "and write three files into a directory: events.csv (one row per "
            "event, every measured signal + verdict), frames.csv (one row per "
            "VAD frame, the evidence behind every number), and envelope.json "
            "(the standard machine envelope). Column meanings are documented in "
            "comment lines at the top of each CSV. Stdlib only, offline. Also "
            "prints mean/median/p90/p95 response gap (dead air before the agent "
            "speaks) pooled across the exported events; --max-response-gap gates "
            "the pooled p95 as a latency SLA (exit 1 when it is exceeded)."
        ),
        epilog=(
            _exit_codes_epilog("export") + "\n\n"
            "Examples:\n"
            "  hotato export --stereo call.wav --out research/\n"
            "  hotato export --suite barge-in --out research/\n"
            "  hotato export --suite barge-in --out research/ --max-response-gap 0.8"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    x.add_argument("--stereo", help="two-channel WAV (caller on one channel, agent on the other)")
    x.add_argument("--caller", help="mono WAV of the caller channel")
    x.add_argument("--agent", help="mono WAV of the agent channel")
    x.add_argument("--aligned", action="store_true", help=_ALIGNED_HELP)
    x.add_argument("--onset", type=float, default=None, help="caller onset in seconds (else auto-detected)")
    x.add_argument("--expect", default="yield", choices=["yield", "hold"],
                   help="expected behaviour: 'yield' (stop for the caller) or 'hold' (keep the floor)")
    x.add_argument("--max-talk-over", type=float, default=None, help="fail if talk-over exceeds this many seconds")
    x.add_argument("--max-time-to-yield", type=float, default=None, help="fail if the yield is slower than this many seconds")
    x.add_argument("--max-response-gap", type=float, default=None,
                   help="latency SLA: fail if the pooled p95 response gap "
                        "(dead air before the agent speaks, across the exported "
                        "events) exceeds this many seconds")
    x.add_argument("--suite", nargs="?", const=SUITE_ID, default=None,
                   help=f"export a labelled battery instead of a single file (default suite: {SUITE_ID!r})")
    x.add_argument("--scenarios", default=None, help="dir of scenario JSON labels (defaults to the bundled battery)")
    x.add_argument("--audio", default=None, help="dir of scenario audio (defaults to the bundled fixtures)")
    x.add_argument("--stack", default="generic",
                   choices=["generic", "vapi", "twilio", "livekit", "pipecat", "retell"],
                   help="voice stack the recording came from (labels the fix knob only)")
    x.add_argument("--caller-channel", type=_channel_arg, default=0)
    x.add_argument("--agent-channel", type=_channel_arg, default=1)
    x.add_argument("--out", required=True, metavar="DIR",
                   help="output directory (created if missing): events.csv, "
                        "frames.csv, envelope.json")
    x.add_argument("--no-fail", action="store_true", help=_retire.NO_FAIL_HELP)
    x.set_defaults(func=_cmd_export)

    # --- demo: the packaged failing battery ---------------------------------
    dm = sub.add_parser(
        "demo",
        help="run the packaged battery of two failing calls and open its report",
        description=(
            "Run the packaged two-scenario battery -- a synthesized talk-over "
            "and a recorded call on a provider's DEFAULT interruption "
            "settings: one where the agent talks straight over an addressed "
            "interruption, one where it false-stops on a backchannel. Both "
            "fail, so you hear what Hotato catches in under a minute: the "
            "[FAIL] verdicts, the fix for each, "
            "the per-event report timelines, and the exact scored audio "
            "embedded under each one. Renders the self-contained HTML report "
            "and opens it best-effort. Exits 0 by default so a demo never "
            "breaks a script; pass --fail to get the real regression exit "
            "code. Offline, zero extra files."
        ),
        epilog=(
            _exit_codes_epilog("demo") + "\n\n" + _LABEL_NOTE + "\n\n"
            "Examples:\n"
            "  hotato demo\n"
            "  hotato demo --no-open --out demo.html\n"
            "  hotato demo --format json\n"
            "  hotato demo --fail\n"
            "\n"
            "plain demo runs, prints, and opens the report; --format json "
            "prints the machine envelope; --fail exits 1 on the regression."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    dm.add_argument("--out", default=None, metavar="PATH",
                    help="where to write the HTML report (default: a temp file)")
    dm.add_argument("--include-audio", action="store_true")
    dm.add_argument("--no-audio", action="store_true")
    dm.add_argument("--no-open", action="store_true",
                    help="do not launch a browser; just write and print the path")
    _add_format_arg(dm, choices=("text", "json"))
    dm.add_argument("--fail", action="store_true",
                    help="exit with the real regression code (1: this battery "
                         "fails by design) instead of the default 0")
    dm.set_defaults(func=_cmd_demo)

    bdg = sub.add_parser(
        "badge",
        help="write a README badge (shields.io endpoint JSON) from a contract "
             "verify, suite run, or test run result, and print its Markdown",
        description=(
            "Write a shields.io endpoint JSON (voice tested after replay; "
            "stored clip in grey or red after a re-score) "
            "into your repository from a result hotato already wrote, and "
            "print the README Markdown that shows it. shields.io reads the "
            "committed file from your repository's raw URL, so nothing is "
            "hosted by hotato and this command makes no network call. The raw "
            "URL comes from the git remote (GitHub; the default branch from "
            "origin/HEAD, else the current branch); any other host needs "
            "--url. The badge needs a public repository. Deterministic: the "
            "same result file gives the same bytes."
        ),
        epilog=(
            _exit_codes_epilog("badge") + "\n\n"
            "Examples:\n"
            "  hotato contract verify contracts/ --format json > contract-verify.json\n"
            "  hotato badge contract-verify.json\n\n"
            "  hotato badge hotato-results/suite-run.json --out docs/hotato-badge.json\n"
            "  hotato badge result.json --url https://example.com/raw/hotato.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bdg.add_argument("result", metavar="RESULT",
                     help="a contract-verify, hotato.suite-run, or "
                          "hotato.test-run JSON file (the Action's suite-result)")
    bdg.add_argument("--out", default=".github/badges/hotato.json",
                     help="where to write the endpoint JSON, inside your "
                          "repository (default: .github/badges/hotato.json)")
    bdg.add_argument("--url", default=None,
                     help="the public raw URL the committed JSON is served "
                          "at; required when the git remote is not GitHub")
    bdg.add_argument("--branch", default=None,
                     help="branch for the derived raw URL (default: the "
                          "remote's default branch, else the current one)")
    bdg.set_defaults(func=_cmd_badge)

    # --- diagnose: Level 0 of the guarded fix ladder (read-only) ------------
    dg = sub.add_parser(
        "diagnose",
        help="explain a finished run: per-failure diagnosis + a battery-level "
             "decision (read-only)",
        description=(
            "Read a hotato envelope JSON (hotato run --suite barge-in --format json > result.json) "
            "and emit one diagnosis per failing event (finding, measured evidence, "
            "likely layer, config_only_safe, plain-language notes) plus a "
            "battery-level decision. Honesty rules are built in: a battery that "
            "misses a real interruption AND false-stops on a backchannel gets "
            "do_not_tune_single_threshold; a slow yield without a passing "
            "opposite-risk fixture stays unknown_root_cause (TTS buffering, "
            "transport, and VAD are indistinguishable from one recording); "
            "not-scorable events are input problems, never agent failures. "
            "Pass --fleet DIR instead of one result to cluster failures across "
            "a whole folder of run/investigate envelopes: each failure is "
            "fingerprinted deterministically (dimension, direction, magnitude "
            "bucket, config hash when present) and recurring defects are ranked "
            "by count with their member runs. Read-only: nothing is fetched "
            "and nothing is changed."
        ),
        epilog=(
            _exit_codes_epilog("diagnose") + "\n"
            "Examples:\n"
            "  hotato run --suite barge-in --format json > result.json\n"
            "  hotato diagnose result.json\n"
            "  hotato diagnose result.json --format json\n"
            "  hotato diagnose --fleet ./runs\n"
            "  hotato diagnose --fleet ./runs --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    dg.add_argument("envelope", metavar="RESULT.json", nargs="?", default=None,
                    help="a hotato envelope JSON from run/capture (omit when "
                         "using --fleet)")
    dg.add_argument("--fleet", metavar="DIR", default=None,
                    help="cluster failures across a folder of run/investigate "
                         "envelope JSON files: fingerprint each failure "
                         "(dimension, direction, magnitude bucket, config hash) "
                         "and rank recurring defects by count (deterministic)")
    dg.add_argument("--format", default="text", choices=["json", "text"],
                    help="output format (default text: the Level 0 advisory)")
    dg.set_defaults(func=_cmd_diagnose)

    # --- plan: Level 2, a guarded fix plan (proposal only, no apply) --------
    pl = sub.add_parser(
        "plan",
        help="combine a diagnosis with the inspected config into a guarded "
             "fix-plan JSON (proposal only; no apply command exists)",
        description=(
            "Diagnose a finished run, optionally inspect the live config, and "
            "write a fix plan (schema hotato.fixplan.v1). A change is proposed "
            "only when the failure maps cleanly to one setting, the step is one "
            "bounded move in an unambiguous direction within documented bounds, "
            "the battery contains a passing opposite-risk fixture, and the "
            "diagnosis is config-only-safe; otherwise the plan downgrades "
            "(refusal when one setting cannot fix both failures, instrumentation "
            "checklist on an ambiguous slow yield, insufficient_coverage when "
            "the verifying fixture is missing). Plans never carry an absolute "
            "magic value: from -> to is one step relative to the inspected "
            "current value, or direction + bounds only when it is unknown. "
            "production_apply is always false; applying anything is a later "
            "phase and is not shipped."
        ),
        epilog=(
            _exit_codes_epilog("plan") + "\n"
            "Examples:\n"
            "  hotato plan result.json\n"
            "  hotato plan result.json --stack vapi --assistant-id ASSISTANT_ID\n"
            "  hotato plan result.json --stack livekit --config agent.py\n"
            "  hotato plan result.json --out my-plan.json --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pl.add_argument("result_json", nargs="?", default=None,
                    metavar="RESULT.json",
                    help="a hotato envelope JSON from run/capture "
                         "(equivalent to --run)")
    pl.add_argument("--run", default=None, metavar="RESULT.json",
                    help="a hotato envelope JSON from run/capture")
    pl.add_argument("--stack", default=None,
                    choices=["generic", "vapi", "retell", "livekit",
                             "pipecat", "twilio"],
                    help="target stack (default: the stack recorded in the "
                         "envelope, else generic: plan from the diagnosis "
                         "alone, using the generic knob families; twilio: the "
                         "transport has no turn-taking knobs, so the plan "
                         "points at channel assignment and the upstream "
                         "voice-agent stack)")
    pl.add_argument("--assistant-id", help="[vapi] assistant id to inspect")
    pl.add_argument("--agent-id", help="[retell] agent id to inspect")
    pl.add_argument("--config", metavar="FILE.py",
                    help="[livekit|pipecat] python config file to parse "
                         "statically for current values")
    pl.add_argument("--api-key",
                    help="[vapi|retell] API key (else env VAPI_API_KEY / "
                         "RETELL_API_KEY); used for one read-only GET")
    pl.add_argument("--out", default="hotato-fixplan.json", metavar="PATH",
                    help="where to write the plan JSON (default "
                         "hotato-fixplan.json)")
    pl.add_argument("--format", default="text", choices=["json", "text"],
                    help="stdout format (default text summary; json prints "
                         "the full plan)")
    pl.set_defaults(func=_cmd_plan)

    # --- explain: root-cause-by-layer, composed from diagnose + plan --------
    ex = sub.add_parser(
        "explain",
        help="root-cause-by-layer analysis of a finished result: likely "
             "layer, fixability, evidence for/against, unknowns, and a safe "
             "next action (read-only; refuses rather than guesses)",
        description=(
            "Read a finished result -- a run envelope (hotato run --suite barge-in --format "
            "json > result.json), a sweep/analyze candidate ref "
            "(hotato-sweep.json#N), or a contract bundle directory "
            "(<id>.hotato) -- and emit a layer-general attribution per "
            "attributable failure: failure_layer, type, confidence, "
            "fixability (safe_to_patch | needs_human | insufficient_evidence "
            "| do_not_patch), opposite_risk, evidence_for, evidence_against, "
            "and explicit unknowns. This adds no new scoring engine: it "
            "reframes hotato diagnose's per-event findings and the same "
            "policy gate hotato plan enforces (a mapped knob, a passing "
            "opposite-risk fixture, config-only-safe). A candidate ref "
            "carries no human label, so it is always REFUSED with the exact "
            "promote command for both labels. When evidence genuinely "
            "cannot support one root cause (echo bleed, an ambiguous slow "
            "yield, a contract whose false stop could be backchannel, "
            "ambient noise, or echo), explain REFUSES with the reason "
            "instead of guessing. Read-only: nothing is fetched, mutated, or "
            "applied."
        ),
        epilog=(
            _exit_codes_epilog("explain") + "\n"
            "Examples:\n"
            "  hotato explain result.json\n"
            "  hotato explain hotato-sweep.json#1\n"
            "  hotato explain contracts/refund-cutoff-001.hotato\n"
            "  hotato explain result.json --format json\n"
            "  hotato explain result.json --html explain.html"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ex.add_argument(
        "source", metavar="RESULT",
        help="a hotato envelope JSON, a FILE#N / FILE#CALL:N candidate ref, "
             "or a contract bundle directory",
    )
    _add_format_arg(ex)
    ex.add_argument("--html", default=None, metavar="PATH",
                    help="also write a self-contained HTML report to PATH")
    ex.set_defaults(func=_cmd_explain)

    # --- contract: the portable failure contract -----------------------------
    ct = sub.add_parser(
        "contract",
        help="turn a bad call moment into a portable, CI-enforced failure "
             "contract (create or verify)",
        description=(
            "Failure-contract tooling: create a self-contained "
            "<id>.hotato bundle from a real call moment (audio, frame "
            "evidence, an input-health report, a shareable card, and a CI "
            "policy) or verify a directory of contracts for CI. Use pin "
            "--inspect, --pack or --unpack for saved bundles. See docs/CONTRACTS.md."
        ),
        epilog=_exit_codes_epilog("contract"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ctsub = ct.add_subparsers(dest="contract_command", required=True,
                              metavar="create|verify")

    cc = ctsub.add_parser(
        "create",
        help="write a <id>.hotato bundle from one call moment, validated by "
             "scoring it immediately",
        description=(
            "Turn ONE moment of a recording you already have into a "
            "portable failure contract: contract.json, the (clipped) "
            "audio, frame-level evidence, an input-health (trust) report, a "
            "shareable SVG card, a CI policy, and the exact replay/CI "
            "commands. As with `hotato pin`, a not-scorable moment is refused with "
            "the reason (exit 2) and no bundle is written. A mono "
            "recording is rejected by default; pass --mono with --diarize "
            "for the opt-in, quality-gated diarized-mono path (never "
            "silently upgraded past indicative-only). Offline; no accuracy "
            "percentage anywhere."
        ),
        epilog=(
            _exit_codes_epilog("contract create") + "\n\n" + _LABEL_NOTE
            + "\n\n"
            "Examples:\n"
            "  hotato scan --from vapi --demo --format json > hotato-sweep.json\n"
            "  # Replace N with a barge-in or talk-over rank.\n"
            "  hotato contract create --from-candidate hotato-sweep.json#N "
            "--expect yield --id refund-cutoff-001 --out contracts\n"
            "  hotato contract create --stereo bad-call.wav --onset 42.18 "
            "--expect yield --id refund-cutoff-001 --out contracts\n"
            "  hotato contract verify contracts/ --junit contracts-junit.xml"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cc.add_argument("--from-candidate", metavar="FILE#N",
                    help="a hotato check --rank state, scan --stereo or analyze JSON candidate ref "
                         "(FILE#N or FILE#CALL:N); resolves the source "
                         "recording and onset as in `hotato pin --promote`")
    cc.add_argument("--stereo", help="two-channel WAV (caller on one channel, "
                                     "agent on the other)")
    cc.add_argument("--caller", help="mono WAV of the caller channel (with --agent)")
    cc.add_argument("--agent", help="mono WAV of the agent channel (with --caller)")
    cc.add_argument("--aligned", action="store_true", help=_ALIGNED_HELP)
    cc.add_argument("--mono", metavar="WAV",
                    help="a SINGLE-channel recording; requires --diarize (the "
                         "opt-in, quality-gated mono-scorability front-end). "
                         "A mono file passed to --stereo is always rejected; "
                         "this is the only supported mono path")
    cc.add_argument("--diarize", action="store_true",
                    help="[with --mono] diarize the mono recording into "
                         "caller/agent tracks before scoring; refuses a "
                         "non-separable file (exit 2), never a raw-mono guess")
    cc.add_argument("--diarizer", default="pyannote",
                    choices=["pyannote", "sortformer", "pyannoteai"],
                    help="[--diarize] backend (default pyannote, local); "
                         "pyannoteai is HOSTED and needs --egress-opt-in")
    cc.add_argument("--caller-speaker", default=None, metavar="LABEL",
                    help="[--diarize] override the proposed caller speaker "
                         "label instead of the floor-dominance heuristic")
    cc.add_argument("--agent-speaker", default=None, metavar="LABEL",
                    help="[--diarize] override the proposed agent speaker label")
    cc.add_argument("--egress-opt-in", action="store_true",
                    help="[--diarizer pyannoteai] allow this one call's audio "
                         "to leave the machine for the hosted backend")
    cc.add_argument("--onset", type=float, default=None,
                    help="the moment (seconds into the SOURCE recording) the "
                         "caller took or attempted the floor; required with "
                         "--stereo/--caller+--agent/--mono, resolved "
                         "automatically with --from-candidate")
    cc.add_argument("--expect", required=True, choices=["yield", "hold"],
                    help="YOUR label for the event: 'yield' (the agent "
                         "should stop for the caller) or 'hold' (the agent "
                         "should keep speaking)")
    cc.add_argument("--id", required=True,
                    help="contract id slug, e.g. refund-cutoff-001")
    cc.add_argument("--out", required=True, metavar="DIR",
                    help="contract root; writes DIR/<id>.hotato/")
    cc.add_argument("--folder", default=None, metavar="DIR",
                    help="[--from-candidate] folder holding the swept/"
                         "analyzed recordings, when the folder recorded in "
                         "the result file does not resolve from here")
    cc.add_argument("--stack", default="generic",
                    choices=["generic", "vapi", "twilio", "livekit",
                             "pipecat", "retell"],
                    help="voice stack the recording came from")
    cc.add_argument("--max-talk-over", type=float, default=None,
                    help="[yield] the contract's policy fails if talk-over "
                         "exceeds this many seconds")
    cc.add_argument("--max-time-to-yield", type=float, default=None,
                    help="[yield] the contract's policy fails if the yield is "
                         "slower than this many seconds")
    cc.add_argument("--rationale", default=None,
                    help="optional free-text note on why you labeled the "
                         "event this way")
    cc.add_argument("--pre", type=float, default=2.0,
                    help="seconds of audio kept BEFORE the onset when clipping "
                         "(default 2.0; --stereo/--caller+--agent/--from-candidate only)")
    cc.add_argument("--post", type=float, default=6.0,
                    help="seconds of audio kept AFTER the onset when clipping "
                         "(default 6.0)")
    cc.add_argument("--no-clip", action="store_true",
                    help="keep the full recording and the original onset "
                         "instead of clipping")
    cc.add_argument("--force", action="store_true",
                    help="overwrite an existing contract with the same id")
    cc.add_argument("--caller-channel", type=_channel_arg, default=0)
    cc.add_argument("--agent-channel", type=_channel_arg, default=1)
    cc.add_argument("--confirm-channels", action="store_true",
                    help="human confirmation that the caller/agent channel "
                         "mapping is correct despite a suspected swap or "
                         "crosstalk/leakage; without it, such a contract's "
                         "verdict is withheld (null did_yield/seconds_to_yield/"
                         "talk_over/passed) and `contract verify` REFUSES it")
    cc.add_argument("--include-identifiers", action="store_true",
                    help="show the source recording's basename / candidate "
                         "ref in the bundle and the card instead of "
                         "redacting them (default: redacted)")
    cc.add_argument("--reviewer", default=None, metavar="NAME",
                    help="the accountable human who reviewed this recording and "
                         "chose --expect; bound into the signed label-record "
                         "and the contract's identity.reviewer. A signed "
                         "'human'/'human-shared' authority is minted only when "
                         "this is given AND a human-review confirmation holds "
                         "(an interactive terminal, or --i-attest-human-review); "
                         "otherwise the label degrades honestly to 'asserted'")
    cc.add_argument("--i-attest-human-review", action="store_true",
                    help="attest that a human actually reviewed this audio "
                         "(required to mint a signed label-record from a "
                         "non-interactive/CI invocation; a reviewer NAME alone "
                         "is only a claim, not proof a human looked)")
    _add_format_arg(cc, choices=("text", "json"))
    cc.set_defaults(func=_cmd_contract_create)

    cv = ctsub.add_parser(
        "verify",
        help="batch-verify a directory of contracts for CI: re-score every "
             "bundle's audio against its recorded policy",
        description=(
            "Re-score every contract's bundled audio against the policy "
            "recorded in its own contract.json (this is what changes after "
            "an engine upgrade, a threshold change, or a re-captured audio "
            "file) and report pass/fail per contract and overall. DIR is a "
            "single <id>.hotato bundle, or a parent directory of them.\n\n"
            "With --replay --agent TARGET, each contract's pinned caller "
            "audio is instead replayed against the agent under test, the new "
            "two-channel call is recorded, and THAT is scored with the same "
            "onset, label and policy: fixing the agent turns the gate green "
            "(docs/REPLAY.md)."
        ),
        epilog=(
            _exit_codes_epilog("contract verify") + "\n\n"
            "Examples:\n"
            "  hotato contract verify contracts/\n"
            "  hotato contract verify contracts/ --format json --junit contracts-junit.xml\n"
            "  hotato contract verify contracts/refund-cutoff-001.hotato --html verify.html\n"
            "  hotato contract verify contracts/ --step-summary \"$GITHUB_STEP_SUMMARY\"\n"
            "  hotato contract verify contracts/ --replay --agent 'cmd:python agent.py --replay'\n"
            "  hotato contract verify contracts/ --replay --agent ws://127.0.0.1:8765/replay"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cv.add_argument("dir", metavar="DIR",
                    help="a contracts directory, or one <id>.hotato bundle")
    cv.add_argument("--html", default=None, metavar="PATH",
                    help="also write a self-contained HTML rollup")
    cv.add_argument("--junit", default=None, metavar="PATH",
                    help="also write a JUnit XML report (one testcase per "
                         "contract) for a CI dashboard")
    cv.add_argument("--format", default="text", choices=["text", "json"],
                    help="stdout format (default text; json prints the full "
                         "batch result)")
    cv.add_argument("--transcript", default=None, metavar="FILE",
                    help="a transcript JSON file (the assertion engine's own "
                         "--transcript shape: a plain array of {role, text, "
                         "start, end} turns, or a {\"segments\": [...]} "
                         "envelope) used as context for every contract's "
                         "embedded `assertions` block, if any; works fully "
                         "without the [transcribe] extra")
    cv.add_argument("--notify", action="append", default=None, metavar="URL",
                    help="POST a JSON run-summary (pass/fail counts and the top "
                         "failing contracts' ids + measured timing -- no audio, "
                         "no credentials, no transcript, no file paths) to this "
                         "webhook URL when verify finishes; repeatable. Off by "
                         "default; fails open (a down webhook never changes the "
                         "verify exit code). See docs/EGRESS.md")
    cv.add_argument("--step-summary", default=None, metavar="FILE",
                    help="append a tight Markdown summary of this verify "
                         "(verdict line, pass/fail counts, top failing "
                         "contracts' measured timing) to FILE, made for "
                         "GitHub's $GITHUB_STEP_SUMMARY; fails open (a render "
                         "or write problem reports on stderr and never "
                         "changes the verify exit code)")
    cv.add_argument("--pr-comment", default=None, metavar="FILE",
                    help="append a tight, share-safe PR-comment block to FILE: "
                         "the verdict line, the single caught moment, the one "
                         "measured number, and an ASCII caller/agent barge-in "
                         "timeline. Made for a sticky pull-request comment "
                         "(posting is a separate, opt-in step); fails open (a "
                         "render or write problem reports on stderr and never "
                         "changes the verify exit code)")
    cv.add_argument("--replay", action="store_true",
                    help="replay each contract's pinned caller channel against "
                         "the agent under test (--agent), record the new "
                         "two-channel call, and score THAT instead of the "
                         "frozen recording (docs/REPLAY.md)")
    cv.add_argument("--agent", default=None, metavar="TARGET",
                    help="the agent to replay against: cmd:<command line> (a "
                         "local process speaking hotato.replay.v1 on "
                         "stdin/stdout), livekit:ws://host:port (a LiveKit "
                         "Agents room; hotato[livekit]), pipecat:ws://host:port "
                         "(a Pipecat bot on a WebSocket transport; "
                         "hotato[pipecat]) or ws://host:port/path (a "
                         "hotato.replay.v1 bridge), vapi:<assistantId> (an "
                         "assistant hosted on Vapi: one paid call per "
                         "contract, needs --replay-allow-remote and "
                         "VAPI_API_KEY) or elevenlabs:<agentId> (an agent "
                         "hosted on ElevenLabs Agents: one billed "
                         "conversation per contract, needs "
                         "--replay-allow-remote and ELEVENLABS_API_KEY). "
                         "Requires --replay")
    cv.add_argument("--replay-out", default=None, metavar="DIR",
                    help="where the new recordings are written, one "
                         "<id>.wav per contract (default hotato-replay/)")
    cv.add_argument("--replay-seed", default=None, type=int, metavar="N",
                    help="seed handed to the agent (default: derived from "
                         "the contract id, so every run uses the same one)")
    cv.add_argument("--replay-pace", default=None, choices=["lockstep", "realtime"],
                    help="lockstep (default): exchange frames as fast as the "
                         "agent answers; realtime: send each caller frame on "
                         "the wall clock")
    cv.add_argument("--replay-frame-ms", default=None, type=int,
                    choices=[10, 20, 40, 60],
                    help="caller/agent frame length in ms (default 20)")
    cv.add_argument("--replay-timeout", default=None, type=float, metavar="SEC",
                    help="seconds to wait for the agent's answer to one frame "
                         "(default 10; a cmd: agent gets 60 for its first answer, "
                         "which includes starting up)")
    cv.add_argument("--replay-allow-remote", action="store_true",
                    help="allow a non-loopback wss:// replay target or a vapi: or "
                         "elevenlabs: target (sends the pinned caller audio off this "
                         "machine)")
    cv.add_argument("--replay-max-calls", default=None, type=int, metavar="N",
                    help="a vapi: or elevenlabs: target places one billed call per "
                         "contract; refuse a run that would place more than N "
                         "(default 20)")
    cv.set_defaults(func=_cmd_contract_verify)

    ci_ = ctsub.add_parser(
        "inspect",
        help="print one contract's contract.json",
        description="Load and print one <id>.hotato bundle's contract.json.",
        epilog=_exit_codes_epilog("contract inspect"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ci_.add_argument("path", metavar="PATH",
                     help="a <id>.hotato bundle directory, or its contract.json")
    _add_format_arg(ci_, choices=("text", "json"))
    ci_.set_defaults(func=_cmd_contract_inspect)

    cp = ctsub.add_parser(
        "pack",
        help="pack a <id>.hotato bundle directory into one deterministic "
             ".hotato archive with a sha256 manifest",
        description=(
            "Pack a contract bundle directory into a single portable "
            ".hotato file (a zip with a MANIFEST.sha256.json of every "
            "member), so it can be sent, attached, or committed as one "
            "file. `contract unpack` verifies every member's sha256 on the "
            "way back out."
        ),
        epilog=_exit_codes_epilog("contract pack"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cp.add_argument("bundle", metavar="BUNDLE_DIR",
                    help="a <id>.hotato bundle directory")
    cp.add_argument("--out", default=None, metavar="PATH",
                    help="archive path (default: BUNDLE_DIR.pack next to it, "
                         "e.g. refund-cutoff-001.hotato.pack -- never the "
                         "bundle directory's own name)")
    cp.add_argument("--force", action="store_true",
                    help="overwrite an existing archive at --out")
    _add_format_arg(cp, choices=("text", "json"))
    cp.set_defaults(func=_cmd_contract_pack)

    cu = ctsub.add_parser(
        "unpack",
        help="unpack a .hotato archive, verifying every member against its "
             "sha256 manifest",
        description=(
            "Unpack a .hotato archive written by `contract pack` back into "
            "a bundle directory, verifying every member's sha256 against "
            "the packed manifest. Any mismatch (a corrupt or tampered "
            "archive) is refused (exit 2) and nothing partial is left "
            "behind. Treats the archive as hostile input: path traversal, "
            "absolute/backslash/drive-letter paths, symlink or encrypted "
            "members, duplicate names, members not declared in the "
            "manifest, too many members, and a decompressed size (declared "
            "or actual) past --max-bytes are all refused before or during "
            "extraction."
        ),
        epilog=_exit_codes_epilog("contract unpack"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cu.add_argument("archive", metavar="ARCHIVE",
                    help="a .hotato archive written by `contract pack`")
    cu.add_argument("--out", required=True, metavar="DIR",
                    help="directory to unpack the bundle into")
    cu.add_argument("--force", action="store_true",
                    help="overwrite an existing --out directory")
    cu.add_argument("--max-bytes", type=int, default=None, metavar="N",
                    help="cap on total decompressed bytes, enforced against "
                         "the archive's ACTUAL decompressed content (default "
                         "512 MiB, or $HOTATO_CONTRACT_MAX_UNPACK_BYTES; "
                         "raise only for a trusted archive)")
    _add_format_arg(cu, choices=("text", "json"))
    cu.set_defaults(func=_cmd_contract_unpack)

    # --- baseline: tolerance-gated timing drift between two saved runs -------
    bl = sub.add_parser(
        "baseline",
        help="gate a candidate run against a saved baseline run with "
             "per-dimension timing tolerances",
        description=(
            "Operate on saved run envelopes (`hotato run --suite barge-in --format json`). "
            "`check` compares a candidate run to a baseline run per timing "
            "dimension and gates the drift against a committed tolerance "
            "file."
        ),
        epilog=_exit_codes_epilog("baseline"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    blsub = bl.add_subparsers(dest="baseline_command", required=True,
                              metavar="check")
    blc = blsub.add_parser(
        "check",
        help="gate candidate-vs-baseline timing drift against a tolerance "
             "file",
        description=(
            "Compare two saved run envelopes per timing dimension and gate "
            "the drift against a tolerance file (YAML subset or JSON) mapping "
            "a dimension to the increase it may absorb: absolute seconds "
            "(seconds_to_yield: \"+0.05\") or a percent of the baseline "
            "(response_gap_sec: \"+10%\"). Dimensions: seconds_to_yield, "
            "talk_over_sec, response_gap_sec, premature_start_sec; each "
            "side's value is the pooled mean across its scorable events. "
            "Every dimension is lower-is-better timing, so the gate is "
            "one-sided: only an increase beyond the tolerance is drift, and "
            "a dimension with no measurements on a side refuses (exit 2), "
            "never a silent pass."
        ),
        epilog=(
            _exit_codes_epilog("baseline check") + "\n\n"
            "Examples:\n"
            "  hotato run --suite barge-in --format json --no-fail > baseline.json\n"
            "  hotato run --suite barge-in --format json --no-fail > candidate.json\n"
            "  hotato baseline check tolerances.yaml baseline.json candidate.json\n"
            "  hotato baseline check tolerances.yaml base.json cand.json "
            "--format json --junit drift.xml"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    blc.add_argument("tolerances", metavar="TOLERANCES.yaml",
                     help="per-dimension tolerance file, e.g. "
                          "response_gap_sec: \"+10%%\" or "
                          "seconds_to_yield: \"+0.05\"")
    blc.add_argument("baseline", metavar="BASELINE.json",
                     help="the baseline run envelope "
                          "(hotato run --suite barge-in --format json)")
    blc.add_argument("candidate", metavar="CANDIDATE.json",
                     help="the candidate run envelope to gate")
    blc.add_argument("--junit", default=None, metavar="PATH",
                     help="also write a JUnit XML file (one testcase per "
                          "dimension) for CI dashboards")
    _add_format_arg(blc, choices=("text", "json"))
    blc.set_defaults(func=_cmd_baseline_check)

    # --- record: the Failure Record (failure-record.v1) ----------------------
    rec = sub.add_parser(
        "record",
        help="render the share-safe Failure Record for one failing result",
        description=(
            "Project ONE failed, inconclusive, or error result into the "
            "canonical failure-record.v1 artifact and render it as JSON, "
            "Markdown, HTML, and an SVG share card. A projection, never an "
            "evaluation: statuses are copied from the source result, the "
            "five dimensions stay separate (no blended score), the "
            "deterministic gate is reported apart from the model advisory, "
            "and the default output is share-safe (no transcript body, tool "
            "payload, state value, raw audio, credential, or absolute path)."
        ),
        epilog=_exit_codes_epilog("record"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    recsub = rec.add_subparsers(dest="record_command", required=True,
                                metavar="render|verify")
    rcr = recsub.add_parser(
        "render",
        help="render failure-record.json/.md/.html/.svg from a result file",
        description=(
            "Render the four Failure Record formats from one source result: "
            "a conversation test result, a `hotato suite run "
            "--format json` result, or a `hotato contract verify --format "
            "json` envelope, each saved to a file. A suite or contract "
            "source with several failing entries needs a selector appended "
            "to the path: SOURCE#TEST_ID -- or pass --all to render one "
            "record per non-passing unit into content-addressed sha256-<hex>/ "
            "child directories under a deterministic index.json/index.md. A "
            "source whose checks all passed is refused (single mode) or "
            "yields a zero-record index (--all) -- a passing result is never "
            "relabeled as a Failure Record. All files carry the same "
            "content-addressed record_id and are byte-deterministic for the "
            "same source."
        ),
        epilog=(
            _exit_codes_epilog("record render") + "\n\n"
            "Examples:\n"
            "  hotato contract verify contracts "
            "--format json > result.json\n"
            "  hotato record render result.json --out record\n"
            "  hotato record render suite-out/suite-run.json#TEST_ID "
            "--out record\n"
            "  hotato record render suite-out/suite-run.json --all --out records"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rcr.add_argument(
        "source", metavar="SOURCE",
        help="path to the source result JSON; append a number-sign selector "
             "(SOURCE#TEST_ID) to pick one failing entry out of a suite-run "
             "or contract-verify source (mutually exclusive with --all)")
    rcr.add_argument(
        "--out", required=True, metavar="DIR",
        help="directory to write into (created if absent; files are replaced "
             "atomically). Single mode writes failure-record.json/.md/.html/"
             ".svg here; --all writes index.json/index.md plus one "
             "sha256-<hex>/ child directory per record")
    rcr.add_argument(
        "--all", action="store_true",
        help="render one record for EVERY non-passing unit in the source "
             "(cannot be combined with a SOURCE#selector); an all-pass source "
             "writes a zero-record index and no child directory")
    rcr.add_argument(
        "--limit", type=int, default=None, metavar="N",
        help="with --all: cap the number of records rendered (the first N in "
             "source order); the index reports total_failures, rendered, and "
             "truncated=true when the cap drops units")
    rcr.set_defaults(func=_cmd_record_render)

    rcv = recsub.add_parser(
        "verify",
        help="verify one Failure Record: oracle invariants, content address, "
             "privacy, and (optionally) evidence files",
        description=(
            "The public-reader command: re-run the reference oracle over one "
            "failure-record.json -- the closed top-level contract, the "
            "content-addressed record_id, the five separate lanes with no "
            "blended score, the deterministic-gate authority wall, evidence "
            "reference integrity, the safe reproduction contract, reliability "
            "semantics, and the share-safe privacy profile. Structure only: it "
            "opens no socket and mutates no file. Pass --evidence-root DIR to "
            "additionally require and re-hash every evidence locator relative "
            "to the private source tree. Exit 0 for a valid record; exit 2 for "
            "a malformed, tampered, unsafe, or missing-required-evidence "
            "record. The reproduction command regenerates the projection from "
            "the private source result; it does not replay the call."
        ),
        epilog=(
            _exit_codes_epilog("record verify") + "\n\n"
            "Examples:\n"
            "  hotato record verify record/failure-record.json\n"
            "  hotato record verify record/failure-record.json --format json\n"
            "  hotato record verify record/failure-record.json "
            "--evidence-root ."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rcv.add_argument(
        "record", metavar="RECORD",
        help="path to a failure-record.json to verify")
    rcv.add_argument(
        "--evidence-root", default=None, metavar="DIR",
        help="also require and re-hash every evidence locator relative to DIR "
             "(the private source tree); omit to verify structure only, which "
             "succeeds even when the private evidence files are absent")
    _add_format_arg(rcv, choices=("text", "json"))
    rcv.set_defaults(func=_cmd_record_verify)

    # --- compare: the shareable before/after on one fixed moment ------------
    cp = sub.add_parser(
        "compare",
        help="score a before and an after take of the same moment and report "
             "what actually moved",
        description=(
            "Score two recordings of the SAME scenario (the bad take and the "
            "take after your change) with the identical expectation, bounds, "
            "and reference config, and report the movement per measured "
            "signal plus one machine-stable result word: fixed, regressed, "
            "improved, worse, unchanged, still_pass, or not_scorable. Every "
            "mark is computed from real measurements only; an unjudgeable "
            "side renders NOT SCORABLE, never an invented verdict. Offline; "
            "no accuracy percentage anywhere."
        ),
        epilog=(
            _exit_codes_epilog("compare") + "\n\n"
            "Examples:\n"
            "  hotato compare --before bad.wav --after fixed.wav --onset 12.4 --expect yield\n"
            "  hotato compare --before bad.wav --after fixed.wav "
            "--before-onset 12.4 --after-onset 11.9 --expect yield --out report.html\n"
            "  hotato compare --before a.wav --after b.wav --onset 3.1 --expect hold --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cp.add_argument("--before", metavar="WAV",
                    help="two-channel WAV of the BEFORE take")
    cp.add_argument("--after", metavar="WAV",
                    help="two-channel WAV of the AFTER take")
    cp.add_argument("--aligned", action="store_true", help="attest a shared start within each mono pair")
    cp.add_argument("--before-caller", metavar="WAV",
                    help="mono caller WAV of the before take (with --before-agent)")
    cp.add_argument("--before-agent", metavar="WAV",
                    help="mono agent WAV of the before take (with --before-caller)")
    cp.add_argument("--after-caller", metavar="WAV",
                    help="mono caller WAV of the after take (with --after-agent)")
    cp.add_argument("--after-agent", metavar="WAV",
                    help="mono agent WAV of the after take (with --after-caller)")
    cp.add_argument("--onset", type=float, default=None,
                    help="caller onset in seconds, applied to BOTH takes "
                         "(else auto-detected per take)")
    cp.add_argument("--before-onset", type=float, default=None,
                    help="override the onset for the before take (the moment "
                         "often shifts between takes)")
    cp.add_argument("--after-onset", type=float, default=None,
                    help="override the onset for the after take")
    cp.add_argument("--expect", default="yield", choices=["yield", "hold"],
                    help="the shared label: 'yield' (stop for the caller) or "
                         "'hold' (keep the floor)")
    cp.add_argument("--stack", default="generic",
                    choices=["generic", "vapi", "twilio", "livekit",
                             "pipecat", "retell"],
                    help="voice stack the recordings came from (labels the fix knob only)")
    cp.add_argument("--max-talk-over", type=float, default=None,
                    help="fail bound applied identically to both takes")
    cp.add_argument("--max-time-to-yield", type=float, default=None,
                    help="fail bound applied identically to both takes")
    cp.add_argument("--caller-channel", type=_channel_arg, default=0)
    cp.add_argument("--agent-channel", type=_channel_arg, default=1)
    _add_format_arg(cp, choices=("text", "json"))
    cp.add_argument("--out", default=None, metavar="PATH",
                    help="also write the self-contained HTML report: the "
                         "after take with the before take as the base "
                         "comparison")
    cp.add_argument("--fail-on-worse", action="store_true",
                    help="exit 1 when the result is regressed or worse "
                         "(default: exit 0; compare measures, it does not gate)")
    cp.set_defaults(func=_cmd_compare)

    # --- autopsy: the zero-config forensics front door ----------------------
    au = sub.add_parser(
        "check",
        # `check` is the front door: the verb a developer reaches for when they
        # want to know whether the thing they just built is alright. `autopsy`
        # is what the command has always been called and every existing script,
        # doc and habit keeps working, exactly as the pre-1.17 spellings did
        # when the lab surface landed.
        help="drop one call recording (or a folder of them) in, get the "
             "incidents out: barge-in, talk-over, dead air, latency spikes, "
             "plus a self-contained HTML report",
        description=(
            "Check one call recording, or every recording in a folder, with "
            "zero config. A folder prints one verdict line per call and a "
            "one-line summary, and writes the same folder report as hotato "
            "scan DIRECTORY. A two-channel "
            "recording (caller on one channel, agent on the other) runs the "
            "deterministic whole-call scanner: barge-in, talk-over, dead "
            "air, and latency incidents with timestamps and measured "
            "magnitudes, byte-identical on every run. A mono recording is "
            "analyzed best-effort: silence timing (dead air, latency gaps) "
            "with a measured confidence per finding; talk-over and barge-in "
            "attribution comes from a two-channel export. WAV reads "
            "natively (PCM, mu-law, A-law, 24-bit and float included); "
            "FLAC, Ogg, Opus, MP3 and M4A convert through ffmpeg when it "
            "is on PATH. "
            "Writes one self-contained HTML report (waveform + incident "
            "markers + per-incident cards, with a clip of the call audio "
            "for listening) to hotato-output/local/listen-<id>.html, marked "
            "as containing audio and not for sharing. To send a call to "
            "engineering use --handoff: handoff-<id>.html and .json under "
            "hotato-output/, always without audio, file name, local path or "
            "transcript. --include-audio writes a labelled "
            "contains-audio report on purpose. est. cost lines render only "
            "with --cost-config; hotato ships no default dollar figure. "
            "With --trace voice_trace.jsonl (a hotato.voice_trace.v1 file) "
            "the report draws the trace as an "
            "extra row on the same time scale and each incident the spans "
            "fall near gets a trace_evidence sentence: when a TTS cancel was "
            "requested against the caller onset and how long audio took to "
            "stop, or the tool-call and first-token time inside a gap. Only "
            "what the spans show; no cause is named. "
            "With --rank, --top limits the candidates (10 by default, 0 for all); "
            "--trust-only --diarize checks mono separation. "
            "On a whole-call check, --otel exports findings as OTLP spans. "
            "For a local scored report, check WAV --otel FILE --out report.html "
            "reads an OpenTelemetry trace instead. "
            "Scoring runs offline; hotato connects only to services you configure."
        ),
        epilog=(
            _exit_codes_epilog("check") + "\n\n"
            "Examples (--demo needs no recording; it reads the call "
            "bundled in this install):\n"
            "  hotato check call.wav\n"
            "  hotato check call.wav --handoff\n"
            "  hotato check calls/\n"
            "  hotato check call.wav --fail-on critical\n"
            "  hotato check call.mp3\n"
            "  hotato check call.wav --cost-config costs.json\n"
            "  hotato check call.wav --otel\n"
            "  hotato check call.wav --otel trace.json --out report.html\n"
            "  hotato check call.wav --trace voice_trace.jsonl\n"
            "  hotato check call.wav --words call.json\n"
            "  hotato check call.wav --platform vapi\n"
            "  hotato check call.wav --from vapi --call-id CALL_ID\n"
            "  hotato check --demo"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    au.add_argument("recording", nargs="?", default=None, metavar="RECORDING",
                    help="the call recording to analyze (WAV natively; "
                         "FLAC/Ogg/Opus/mp3/m4a through ffmpeg), or a folder of "
                         "recordings. With no RECORDING the quick start is "
                         "printed.")
    au.add_argument("--fail-on", choices=("critical", "warning"),
                    default=None, metavar="LEVEL",
                    help="exit 1 when any incident is at or above LEVEL "
                         "(critical, or warning meaning warning and "
                         "critical). Plain check WAV analyzes without gating; "
                         "the exit code with --out or --handoff comes "
                         "from this flag only.")
    au.add_argument("--demo", action="store_true",
                    help="analyze the stereo call bundled in this "
                         "install, so the command works before you have "
                         "a recording of your own.")
    au.add_argument("--cost-config", default=None, metavar="FILE",
                    help="JSON mapping incident kinds to YOUR per-incident "
                         "figures; only then do est. cost lines render. "
                         'Shape: {"currency": "USD", "per_incident": '
                         '{"dead-air": 3.0, "barge-in": 2.0}}')
    au.add_argument("--otel", action="store_true",
                    help="also export the findings as OpenTelemetry spans over "
                         "OTLP (needs hotato[otel]); endpoint and headers come "
                         "from OTEL_EXPORTER_OTLP_ENDPOINT / _HEADERS. Same as "
                         "HOTATO_OTEL_EXPORT=1. Sends timing findings only, "
                         "never audio. For local input instead, use "
                         "--otel FILE --out report.html on a single WAV. "
                         "See docs/OTEL-EXPORT.md.")
    au.add_argument("--otel-endpoint", default=None, metavar="URL",
                    help="base OTLP/HTTP endpoint for --otel (overrides "
                         "OTEL_EXPORTER_OTLP_ENDPOINT; /v1/traces is appended)")
    au.add_argument("--trace", default=None, metavar="FILE",
                    help="a hotato.voice_trace.v1 JSONL (times on the "
                         "recording's own clock): adds a trace row to the report, a trace "
                         "block to the JSON, and a trace_evidence sentence "
                         "to each incident the spans fall near. An invalid "
                         "file is refused (exit 2).")
    au.add_argument("--words", default=None, metavar="FILE",
                    help="what the caller said, with times in seconds: a Vapi call, a "
                         "Retell call, an ElevenLabs conversation (the JSON each "
                         "platform exports), a hotato call record, or a JSON list of "
                         '{"role", "text", "start", "end"} (end is optional). '
                         "An agent that stopped for a mere \"yes\" or \"mm-hm\" is then "
                         "counted, and one that stopped for other words is not flagged. "
                         "Where the file has no clear words, or does not fit the "
                         "recording, the output says so and sound alone decides. "
                         "See docs/AUTOPSY.md.")
    au.add_argument("--caller-channel", type=_channel_arg, default=0,
                    metavar="left|right",
                    help="which channel of the two-channel recording is the "
                         "caller: left (channel 0, the default), right "
                         "(channel 1) or a channel number. The report "
                         "says which one was "
                         "used and warns when the recording looks swapped.")
    au.add_argument("--agent-channel", type=_channel_arg, default=1,
                    metavar="left|right",
                    help="the agent's channel (default: the one the caller "
                         "is not on)")
    au.add_argument("--handoff", nargs="?", const="", default=None,
                    metavar="PATH",
                    help="write the file you send to engineering: "
                         "handoff-apx-<id>.html and .json, always without "
                         "audio, file name, local path or transcript (to "
                         "hotato-output/, or PATH: a folder, or a .html file "
                         "name). Exit code comes from --fail-on only.")
    au.add_argument("--no-call-id", action="store_true",
                    help="with --handoff: leave the call id out of the file "
                         "(it still holds a recording fingerprint)")
    au.add_argument("--include-audio", action="store_true",
                    help="write a report that contains the call audio, named "
                         "...contains-audio... with a red banner. Not for "
                         "sharing.")
    au.add_argument("--embed-audio", action="store_true",
                    help="deprecated alias of --include-audio")
    au.add_argument("--no-audio", action="store_true",
                    help="leave the audio clips out of the local listening "
                         "view and out of any --out copy (an --out copy has "
                         "none unless --include-audio is set)")
    au.add_argument("--stack", default=None,
                    choices=["generic", "vapi", "twilio", "livekit",
                             "pipecat", "retell"],
                    help="the voice platform the call came from, so the "
                         "report names that platform's own setting for each "
                         "fix (default: the generic setting).")
    au.add_argument("--platform", action="append", default=None,
                    metavar="vapi|retell|livekit|pipecat",
                    help="print one 'first setting to check' line per incident for this "
                         "platform: the setting, the direction, a suggested "
                         "value and why. Repeat it (or comma-separate) for "
                         "several. Default: the --from platform. See "
                         "docs/FIX.md.")
    au.add_argument("--from", dest="from_platform", default=None,
                    choices=["vapi", "retell"],
                    help="the platform the call came from. With --agent-id "
                         "or --call-id and the API key (VAPI_API_KEY, "
                         "RETELL_API_KEY or hotato connect), the agent's "
                         "live config is read (GET only, never written), so "
                         "each fix says from what value to what value.")
    au.add_argument("--agent-id", default=None, metavar="ID",
                    help="with --from: the Vapi assistant id or Retell "
                         "agent id whose config to read (with --fix-plan: "
                         "read this agent's current setting first)")
    au.add_argument("--call-id", default=None, metavar="ID",
                    help="with --from: the call id; its config is read as "
                         "it ran (Vapi call overrides, Retell agent version)")
    _add_format_arg(au, choices=("text", "json", "csv", "md", "html"),
                    help="text or json on stdout. With --out: html (default); "
                         "for one recording only, md (Markdown) or csv "
                         "(research export directory).")
    _add_brief_arg(au, "each incident, the setting to check, the report "
                       "and the pin id")
    au.add_argument("--verbose", action="store_true",
                    help="also print the channel mapping line (caller left, "
                         "agent right) even when the default mapping looks right")
    au.set_defaults(func=_cmd_autopsy)

    # --- pin: one autopsy incident -> the portable contract -----------------
    pn = sub.add_parser(
        "pin",
        help="pin one autopsy incident as a portable failure contract "
             "(apx-<id>#<rank>, or apx-<id> for the top critical)",
        description=(
            "Turn one autopsy incident into a portable .hotato failure "
            "contract through the existing contract machinery. The ref is "
            "the id hotato check prints: apx-<12hex>#<rank> for one "
            "incident, or apx-<12hex> for the call's top critical barge-in or talk-over. "
            "Resolution is offline, from the persisted autopsy envelope "
            "(autopsy-<id>.json under ./hotato-output/, or --from DIR), and "
            "the source recording's CURRENT bytes must still hash to the "
            "pinned id -- a changed file refuses rather than pinning a "
            "different call. BARGE-IN and TALK-OVER incidents pin (default "
            "--expect yield: the caller held the floor; pass --expect hold "
            "when the agent was right to keep talking); a mono-derived "
            "incident refuses because contracts require the two-channel "
            "deterministic path. Every refusal exits 2 with the reason and "
            "leaves no artifact."
        ),
        epilog=(
            _exit_codes_epilog("pin") + "\n\n"
            "Examples (the bare ref pins the top critical barge-in or talk-over; #N pins "
            "one specific incident; prove is the CI gate on the result):\n"
            "  hotato pin apx-6b6440627a76\n"
            "  hotato pin apx-6b6440627a76#1\n"
            "  hotato pin apx-6b6440627a76#1 --expect hold --id mhm-was-fine-001\n"
            "  hotato prove --contracts contracts --replay-agent 'cmd:python replay_agent.py'"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pn.add_argument("ref", metavar="AUTOPSY_REF",
                    help="apx-<12hex>#<rank> for one incident, or apx-<12hex> "
                         "for the call's top critical barge-in or talk-over (the ids "
                         "hotato check prints on its pin: line)")
    pn.add_argument("--from", dest="from_dir", default="hotato-output",
                    metavar="DIR",
                    help="directory holding the autopsy-<id>.json envelopes "
                         "(default hotato-output)")
    pn.add_argument("--out", default="contracts", metavar="DIR",
                    help="directory to create the contract bundle under "
                         "(default contracts)")
    pn.add_argument("--expect", choices=("yield", "hold"), default=None,
                    help="override the expect decision mapped from the "
                         "incident kind (BARGE-IN/TALK-OVER default to "
                         "yield; hold records that the agent was right to "
                         "keep talking)")
    pn.add_argument("--id", dest="contract_id", default=None,
                    help="contract id (default: pin-<hex>-<rank>-<kind>)")
    pn.add_argument("--reviewer", default=None,
                    help="the accountable human reviewer's name, bound into "
                         "the contract identity (default: HOTATO_REVIEWER, "
                         "else \"unsigned\"; the OS login is never used)")
    pn.add_argument("--max-time-to-yield", dest="max_time_to_yield", type=float,
                    default=None, metavar="SEC",
                    help="how late the agent's yield may be before the "
                         "contract fails, in seconds; at most this passes "
                         "(default 1.5, half the scorer's "
                         "3.0 s search window)")
    pn.add_argument("--max-talk-over", dest="max_talk_over", type=float,
                    default=None, metavar="SEC",
                    help="how long the agent may talk over the caller "
                         "before the contract fails, in seconds; at most "
                         "this passes (default 1.5)")
    pn.add_argument("--force", action="store_true",
                    help="overwrite an existing bundle with the same id")
    _add_format_arg(pn, choices=("text", "json"))
    _add_brief_arg(pn, "the contract created and whether it passes now")
    pn.set_defaults(func=_cmd_pin)

    # --- scan: candidate turn-taking moments across a whole call, or the
    # --- folder health report over a directory ------------------------------
    sc = sub.add_parser(
        "scan",
        help="one recording's candidate turn-taking moments (--stereo), or "
             "a folder health report on local or --from STACK recordings",
        description=(
            "hotato scan --stereo WAV walks the caller and agent "
            "VAD activity tracks across the WHOLE recording and lists "
            "candidate turn-taking moments as timing facts: overlap onsets "
            "(the caller became active while the agent was active, with the "
            "overlap length and whether the agent went silent), agent "
            "starts during caller activity, and long response gaps after "
            "the caller finished. Candidates are timing events, not intent: "
            "this tool cannot know whether a caller sound was 'mhm' or "
            "'stop'. You decide the expected behavior and label the moment "
            "with hotato pin. Long files are read in a windowed "
            "pass. hotato scan DIRECTORY runs the autopsy engine over every "
            "recording in the folder (stereo deterministic, mono "
            "best-effort, unreadable files refused with the reason) and "
            "writes the folder health report: the Voice Stability Score, "
            "which is the measured share of calls with no critical incidents "
            "times 100 (no weights, nothing else blended in), "
            "the per-category breakdown with worst measured magnitudes, and "
            "the worst-calls ranking linking to each call's own autopsy "
            "report, plus a machine-readable summary envelope and a "
            "run-over-run trend strip when prior envelopes exist. With "
            "--against PREVIOUS the folder run is also a build-vs-build "
            "gate: calls are matched by file name and each call's critical "
            "incidents are judged worse, better or same against the earlier "
            "run. A matched pair not judged prevents an overall comparison "
            "(exit 2 unless --fail-on-worse exits 1 on a measured regression). "
            "These modes are offline. "
            "hotato scan --from STACK downloads recent recordings (default: "
            "--since 7d --limit 100) and reports on the folder. There is "
            "no accuracy percentage anywhere."
        ),
        epilog=(
            _exit_codes_epilog("scan") + "\n\n"
            "Examples:\n"
            "  hotato scan ./calls\n"
            "  hotato scan ./calls --cost-config costs.json\n"
            "  hotato scan ./build-b-calls --against ./build-a-calls "
            "--fail-on-worse\n"
            "  hotato scan ./calls --against hotato-output/scan-0123456789ab.json "
            "--tolerance 0.25\n"
            "  hotato scan --stereo full-call.wav\n"
            "  hotato scan --stereo full-call.wav --top 5\n"
            "  hotato scan --stereo full-call.wav --format json --out candidates.json\n"
            "  hotato pin --stereo full-call.wav --onset 42.18 "
            "--expect yield --id found-moment-001 --out tests/hotato"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sc.add_argument("directory", nargs="?", default=None, metavar="DIRECTORY",
                    help="a folder of call recordings: the folder health "
                         "report (aggregate autopsy) mode")
    sc.add_argument("--stereo", default=None, metavar="WAV",
                    help="two-channel WAV (caller on one channel, agent on the other)")
    sc.add_argument("--cost-config", default=None, metavar="FILE",
                    help="folder mode only: JSON mapping incident kinds to "
                         "YOUR per-incident figures; only then do est. cost "
                         "totals render")
    sc.add_argument("--against", default=None, metavar="PREVIOUS",
                    help="folder mode only, the build-vs-build gate: an "
                         "earlier scan envelope (hotato-output/scan-<id>.json) "
                         "or the earlier build's folder of recordings. Calls "
                         "are matched by file name; per call and incident "
                         "kind the CRITICAL incidents are worse (count up, "
                         "or worst overlap/gap up by more than --tolerance), "
                         "better, or same. Warning changes are reported and "
                         "never gate. Unmatched calls are listed, never "
                         "failed.")
    sc.add_argument("--fail-on-worse", action="store_true",
                    help="with --against: exit 1 when any call is worse")
    sc.add_argument("--tolerance", type=float, default=None, metavar="SEC",
                    help="with --against: seconds the worst magnitude may "
                         "rise or fall before it counts (default 0.15)")
    sc.add_argument("--caller-channel", type=_channel_arg, default=0,
                    metavar="left|right",
                    help="which channel of each two-channel recording is the "
                         "caller: left (channel 0, the default), right "
                         "(channel 1) or a channel number. The report "
                         "says which one was "
                         "used and warns when a recording looks swapped. "
                         "Applies to --stereo and to every file in a folder.")
    sc.add_argument("--agent-channel", type=_channel_arg, default=1,
                    metavar="left|right",
                    help="the agent's channel (default: the one the caller "
                         "is not on)")
    sc.add_argument("--top", type=int, default=20,
                    help="cap the printed candidates by salience (overlap or "
                         "gap length, longest first); 0 shows all (default 20)")
    sc.add_argument("--min-gap", type=float, default=2.0,
                    help="minimum response gap in seconds to surface as a "
                         "candidate (default 2.0)")
    _add_format_arg(sc, choices=("text", "json"))
    sc.add_argument("--out", default=None, metavar="PATH",
                    help="with --stereo, write every candidate as JSON (--top caps "
                         "only stdout); with --from, copy the HTML health report here")
    sc.set_defaults(func=_cmd_scan)

    # --- <platform> health: pull recent calls + the folder health report ----
    # Three thin entries over ONE implementation (hotato.healthcmd): the
    # existing pull machinery fetches the recordings, the folder aggregate
    # checks every one, and the output leads with the Voice Stability Score.
    _HEALTH_MONO_DESCRIPTION = (
        "ONE command from API key to the health report: list your recent "
        "{label} calls, download each recording straight from {label}'s "
        "own API, check every one, and write the folder health report. "
        "{label} exports one mixed channel, so every call runs the "
        "measured-confidence mono path: silence timing (dead air, latency "
        "gaps) is measured from the mixed channel, and talk-over "
        "attribution comes from a two-channel recording -- the scope line "
        "states this once per run. The report carries the best-effort "
        "mono observations block with its own counts (the Voice Stability "
        "denominator counts dual-channel calls only), the evidence "
        "coverage block, and recurrence-state lines across stored runs. "
        "The analysis runs on this machine; recordings go nowhere else. "
        "Credentials come from --api-key, hotato connect {stack}, or "
        "{env}."
    )
    _HEALTH_DESCRIPTIONS = {
        "vapi": (
            "ONE command from API key to the health report: list your "
            "recent Vapi calls, download each two-channel recording "
            "straight from Vapi's own API, check every one, and write the "
            "folder health report led by the Voice Stability Score -- the "
            "measured share of dual-channel calls with zero critical "
            "incidents, times 100, with the formula printed directly "
            "beneath it and the sample size and policy sha beside it. The "
            "evidence coverage block lists the per-lane measured counts, "
            "and incident kinds recurring across stored runs print "
            "recurrence-state lines (observed / RECURRING / RECURRING, "
            "LOW SAMPLE / ELEVATED). The analysis runs on this machine; "
            "recordings go nowhere else. Credentials come from --api-key, "
            "hotato connect vapi, or VAPI_API_KEY."
        ),
        "retell": (
            "ONE command from API key to the health report: download the "
            "given Retell calls' two-channel recordings straight from "
            "Retell's own API, check every one, and write the folder "
            "health report led by the Voice Stability Score -- the "
            "measured share of dual-channel calls with zero critical "
            "incidents, times 100, with the formula printed directly "
            "beneath it and the sample size and policy sha beside it. "
            "Pass calls with --call-id "
            "(repeatable) or let it list the recent ones. The evidence coverage block lists the per-lane "
            "measured counts, and incident kinds recurring across stored "
            "runs print recurrence-state lines. The analysis runs on this "
            "machine; recordings go nowhere else. Credentials come from "
            "--api-key, hotato connect retell, or RETELL_API_KEY."
        ),
        "bland": _HEALTH_MONO_DESCRIPTION.format(
            label="Bland", stack="bland", env="BLAND_API_KEY"),
        "synthflow": _HEALTH_MONO_DESCRIPTION.format(
            label="Synthflow", stack="synthflow", env="SYNTHFLOW_API_KEY")
            + " The list step needs a model_id (hotato connect synthflow "
              "or SYNTHFLOW_MODEL_ID).",
        "millis": _HEALTH_MONO_DESCRIPTION.format(
            label="Millis", stack="millis", env="MILLIS_API_KEY"),
        "twilio": (
            "ONE command from credentials to the health report: list your "
            "recent Twilio calls, download each dual-channel recording "
            "straight from Twilio's own API, check every one, and write the "
            "folder health report led by the Voice Stability Score -- the "
            "measured share of dual-channel calls with zero critical "
            "incidents, times 100, with the formula printed directly "
            "beneath it and the sample size and policy sha beside it. A "
            "call recorded on one channel runs the measured-confidence mono "
            "path and reports into the mono observations block. The "
            "analysis runs on this machine; recordings go nowhere else. "
            "Credentials come from --account-sid/--auth-token, hotato "
            "connect twilio, or TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN."
        ),
        "telnyx": (
            "ONE command from API key to the health report: list your "
            "recent Telnyx call recordings, download each dual-channel "
            "recording straight from Telnyx's own API, check every one, and "
            "write the folder health report led by the Voice Stability "
            "Score -- the measured share of dual-channel calls with zero "
            "critical incidents, times 100, with the formula printed "
            "directly beneath it and the sample size and policy sha beside "
            "it. A call recorded on one channel runs the "
            "measured-confidence mono path and reports into the mono "
            "observations block. The analysis runs on this machine; "
            "recordings go nowhere else. Credentials come from --api-key, "
            "hotato connect telnyx, or TELNYX_API_KEY."
        ),
        "elevenlabs": _HEALTH_MONO_DESCRIPTION.format(
            label="ElevenLabs", stack="elevenlabs", env="ELEVENLABS_API_KEY")
            + " --agent-id (or ELEVENLABS_AGENT_ID) narrows the list to one "
              "agent.",
        "cartesia": _HEALTH_MONO_DESCRIPTION.format(
            label="Cartesia", stack="cartesia", env="CARTESIA_API_KEY")
            + " The list step needs an agent id (--agent-id, hotato connect "
              "cartesia, or CARTESIA_AGENT_ID); --call-id skips it.",
    }
    _HEALTH_EXAMPLES = {
        "vapi": (
            "Examples:\n"
            "  hotato vapi health\n"
            "  hotato vapi health --last 30d --limit 200\n"
            "  hotato vapi health --dir ./vapi-calls --output health.html"
        ),
        "retell": (
            "Examples:\n"
            "  hotato retell health --call-id CALL_ID\n"
            "  hotato retell health --call-id CALL_1 --call-id CALL_2\n"
            "  hotato retell health --call-id CALL_ID --output health.html"
        ),
        "bland": (
            "Examples:\n"
            "  hotato bland health\n"
            "  hotato bland health --last 30d --limit 200\n"
            "  hotato bland health --dir ./bland-calls --output health.html"
        ),
        "synthflow": (
            "Examples:\n"
            "  hotato synthflow health\n"
            "  hotato synthflow health --last 30d --limit 200\n"
            "  hotato synthflow health --output health.html"
        ),
        "millis": (
            "Examples:\n"
            "  hotato millis health\n"
            "  hotato millis health --last 30d --limit 200\n"
            "  hotato millis health --output health.html"
        ),
        "twilio": (
            "Examples:\n"
            "  hotato twilio health\n"
            "  hotato twilio health --last 30d --limit 200\n"
            "  hotato twilio health --call-id CA0123 --output health.html"
        ),
        "telnyx": (
            "Examples:\n"
            "  hotato telnyx health\n"
            "  hotato telnyx health --last 30d --limit 200\n"
            "  hotato telnyx health --output health.html"
        ),
        "elevenlabs": (
            "Examples:\n"
            "  hotato elevenlabs health\n"
            "  hotato elevenlabs health --agent-id AGENT_ID --last 30d\n"
            "  hotato elevenlabs health --output health.html"
        ),
        "cartesia": (
            "Examples:\n"
            "  hotato cartesia health --agent-id AGENT_ID\n"
            "  hotato cartesia health --call-id CALL_ID\n"
            "  hotato cartesia health --agent-id AGENT_ID --output health.html"
        ),
    }
    for _health_stack, _health_label in _healthcmd_labels().items():
        _health_mono = _health_stack in _capture.MONO_STACKS
        _health_led = ("with the best-effort mono observations block"
                       if _health_mono else "with the Voice Stability Score")
        hp = sub.add_parser(
            _health_stack,
            help=f"{_health_label}: pull recent calls and write the health "
                 f"report {_health_led} "
                 f"(hotato {_health_stack} health)",
            description=(
                f"{_health_label} platform commands. `hotato {_health_stack} "
                "health` pulls recent calls and writes the health report."
            ),
            epilog=_exit_codes_epilog(_health_stack),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        hpsub = hp.add_subparsers(dest="health_command", required=True,
                                  metavar="health")
        hh = hpsub.add_parser(
            "health",
            help="pull recent calls, check every recording, and write the "
                 f"health report {_health_led}",
            description=_HEALTH_DESCRIPTIONS[_health_stack],
            epilog=(
                _exit_codes_epilog(f"{_health_stack} health") + "\n\n"
                + _HEALTH_EXAMPLES[_health_stack]
            ),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        hh.add_argument("--last", default="7d", metavar="WINDOW",
                        help="how far back to pull (e.g. 7d, 12h, 2w; "
                             "default 7d)")
        hh.add_argument("--limit", type=int, default=100, metavar="N",
                        help="maximum calls to pull (default 100)")
        hh.add_argument("--dir", default=None, metavar="PATH",
                        help="download directory for the recordings "
                             f"(default hotato-output/{_health_stack}-calls)")
        hh.add_argument("--output", default=None, metavar="PATH",
                        help="also write the HTML health report to PATH "
                             "(the content-addressed report under "
                             "hotato-output/ is written either way)")
        hh.add_argument("--call-id", action="append", dest="call_id",
                        default=None, metavar="ID",
                        help="check this call id (repeatable; skips the "
                             "list step)"
                             )
        _health_env = _capture.CONNECT_SPECS[_health_stack]["env"]
        if "api_key" in _health_env:
            hh.add_argument("--api-key", default=None,
                            help="vendor API key (else the connection store "
                                 "or " + _health_env["api_key"] + ")")
        else:
            hh.set_defaults(api_key=None)
        if "account_sid" in _health_env:
            hh.add_argument("--account-sid", default=None, metavar="SID",
                            help="Twilio account SID (else the connection "
                                 "store or " + _health_env["account_sid"]
                                 + ")")
            hh.add_argument("--auth-token", default=None, metavar="TOKEN",
                            help="Twilio auth token (else the connection "
                                 "store or " + _health_env["auth_token"]
                                 + ")")
        if "agent_id" in _health_env:
            hh.add_argument("--agent-id", default=None, metavar="ID",
                            help="agent id for the list step (else the "
                                 "connection store or "
                                 + _health_env["agent_id"] + ")")
        _add_format_arg(hh, choices=("text", "json"))
        hh.add_argument("--caller-channel", type=_channel_arg,
                        help="caller side (left/right); default left, and the report says when it was assumed")
        hh.add_argument("--agent-channel", type=_channel_arg)
        hh.set_defaults(func=_cmd_platform_health, stack=_health_stack)

    # --- gauntlet: the bundled turn-taking stress suite + its N/M badge -------
    ga = sub.add_parser(
        "gauntlet",
        help="run the bundled turn-taking stress suite over the packaged "
             "fixtures and report how many cases the deterministic scorer "
             "cleared (hotato gauntlet badge renders the shareable N/M badge)",
        description=(
            "Run a curated, seeded, byte-reproducible battery of standardized "
            "turn-taking stimuli that ship inside the package -- hard barge-in, "
            "a backchannel that is not a floor-take, filler-start and correction "
            "interruptions, telephony-rate barge-in, sustained caller talk-over, "
            "agent-audio-bleed hold, rapid turn-taking, plus seeded synthetic "
            "robustness variants (additive noise and packet dropout). Every case "
            "is scored by the same deterministic timing scorer at a labelled "
            "caller onset; a case clears when the yield/hold verdict agrees with "
            "its ground-truth label. Scores the bundled deterministic stimulus, "
            "so a fixed suite scores identically on every machine. --list shows "
            "the cases; --out writes the derived robustness clips plus a "
            "gauntlet.json result."
        ),
        epilog=(
            _exit_codes_epilog("gauntlet") + "\n\n"
            "Examples:\n"
            "  hotato gauntlet\n"
            "  hotato gauntlet --list\n"
            "  hotato gauntlet --out ./gauntlet-out --format json\n"
            "  hotato gauntlet badge --out gauntlet.svg"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ga.add_argument("--list", dest="list_cases", action="store_true",
                    help="list the bundled gauntlet cases and exit (does not "
                         "score)")
    ga.add_argument("--out", default=None, metavar="DIR",
                    help="write the derived robustness clips and a gauntlet.json "
                         "result into this directory (default: score in a "
                         "throwaway temp dir, persist nothing)")
    _add_format_arg(ga)
    ga.set_defaults(func=_cmd_gauntlet)

    gasub = ga.add_subparsers(dest="gauntlet_command", required=False,
                              metavar="badge")
    gab = gasub.add_parser(
        "badge",
        help="render the deterministic self-contained 'Gauntlet N/M' SVG badge "
             "from a fresh suite run",
        description=(
            "Run the bundled gauntlet and render a deterministic, self-contained "
            "SVG badge whose score is READ from that real run (never invented): "
            "'hotato gauntlet N/M', where N is the cases the deterministic "
            "scorer cleared. No external resource -- inline color only, no font, "
            "image, stylesheet, script, or link -- so it drops straight into a "
            "README or a PR. Writes to --out, or to stdout when --out is "
            "omitted."
        ),
        epilog=_exit_codes_epilog("gauntlet badge"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    gab.add_argument("--out", default=None, metavar="FILE",
                     help="write the badge SVG here (default: stdout)")
    gab.set_defaults(func=_cmd_gauntlet_badge)

    # --- trust: input-health check (is this recording even scorable?) --------
    tr = sub.add_parser(
        "trust",
        help="check whether a recording is scorable before you scan it "
             "(input health only; never a turn-taking verdict)",
        description=(
            "The input-health check, or 'trust doctor': inspect ONE recording "
            "and report whether the audio is good enough to score, so a bad "
            "export is caught before it produces a confident but meaningless "
            "verdict. Reports per-channel activity (caller expected on channel "
            "0, agent on channel 1), a possible channel-swap flag, sample rate, "
            "duration, clipping, leading silence, crosstalk risk, and the three "
            "scorability checks (separated tracks, enough caller activity, "
            "enough agent activity), then recommends 'eligible for scan' or 'NOT "
            "SCORABLE' with the specific reason AND the next step. It NEVER "
            "labels intent and NEVER emits a yield/hold or pass/fail verdict: "
            "that is what `hotato scan` / `hotato run` are for. Offline; no "
            "accuracy percentage anywhere."
        ),
        epilog=(
            _exit_codes_epilog("trust") + "\n\n"
            "Examples:\n"
            "  hotato check call.wav --trust-only\n"
            "  hotato check call.wav --trust-only --format json\n"
            "  hotato check call.wav --trust-only && hotato scan --stereo call.wav"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    tr.add_argument("--stereo", required=True, metavar="WAV",
                    help="two-channel WAV (caller on one channel, agent on the "
                         "other); with --diarize, a single-channel (mono) WAV whose "
                         "separability is reported instead")
    tr.add_argument("--diarize", action="store_true",
                    help="for a MONO file: report whether it is confidently "
                         "SEPARABLE into caller/agent (a high/low/refuse tier) via "
                         "the opt-in [diarize] front-end, so you know before "
                         "scoring whether a diarized-mono verdict would be confident "
                         "or only indicative. Still never a turn-taking verdict.")
    tr.add_argument("--diarizer", default="pyannote",
                    choices=["pyannote", "sortformer", "pyannoteai"],
                    help="diarizer backend for --diarize (default pyannote, local)")
    tr.add_argument("--egress-opt-in", action="store_true",
                    help="permit the HOSTED --diarizer pyannoteai to upload audio "
                         "off this machine")
    tr.add_argument("--caller-channel", type=_channel_arg, default=0)
    tr.add_argument("--agent-channel", type=_channel_arg, default=1)
    tr.add_argument("--format", default="text", choices=["text", "json"],
                    help="output format (default text; json for agents)")
    tr.set_defaults(func=_cmd_trust)

    # --- analyze: zero-config drop-a-folder discovery + hear-the-bug ---------
    an = sub.add_parser(
        "analyze",
        help="drop a FOLDER of dual-channel calls: ranked candidate-moment "
             "dashboard with a hear-the-bug audio playhead (zero config)",
        description=(
            "Zero-config discovery over a whole FOLDER of dual-channel call "
            "recordings. No scenarios, no labels, no onset, no flags required: "
            "just point it at the folder. Every WAV is walked label-free with "
            "the same whole-call scanner as `hotato scan`; the candidate "
            "turn-taking moments are aggregated across all calls and ranked by "
            "the scanner's own salience (overlap seconds, gap seconds, echo "
            "coherence) so the worst moments float to the top. It writes ONE "
            "self-contained, offline HTML dashboard: each top moment shows the "
            "call file, the timestamp, the candidate kind, the measured number, "
            "and a to-scale caller/agent timeline. For the top moments the REAL "
            "audio around the moment is embedded inline (base64, nothing "
            "uploaded) with a PLAYHEAD that sweeps the timeline in sync with "
            "playback, so you press play and HEAR the overlap or gap land where "
            "the chart marks it. Candidates are MEASURED timing moments, never "
            "verdicts and never intent: you decide the expected behavior and "
            "label the ones that matter with `hotato pin`. "
            "Non-dual-channel or unreadable files are reported cleanly as "
            "skipped with their reason, never a crash. Offline; no accuracy "
            "percentage anywhere."
        ),
        epilog=(
            _exit_codes_epilog("analyze") + "\n\n"
            "Examples:\n"
            "  hotato analyze ./recordings\n"
            "  hotato analyze ./recordings --out calls.html --audio-top 12\n"
            "  hotato analyze ./recordings --format json --out calls.json\n"
            "  hotato ./recordings\n"
            "  plain analyze writes the hotato-analyze.html dashboard; --format "
            "json gives ranked candidates for an agent; a bare folder routes "
            "here.\n\n"
            + _LABEL_NOTE
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    an.add_argument("folder", metavar="FOLDER",
                    help="a directory of dual-channel call recordings (WAVs); "
                         "walked recursively, label-free")
    an.add_argument("--caller-channel", type=_channel_arg, default=0)
    an.add_argument("--agent-channel", type=_channel_arg, default=1)
    an.add_argument("--top", type=int, default=25,
                    help="cap the ranked moments shown in the dashboard (and the "
                         "stdout JSON) by salience, longest overlap or gap first; "
                         "0 shows all (default 25)")
    an.add_argument("--audio-top", type=int, default=8,
                    help="embed the hear-the-bug audio player for the top N "
                         "moments (the rest show the timeline only); keeps the "
                         "page a reasonable size (default 8)")
    an.add_argument("--pre", type=float, default=2.0,
                    help="seconds of audio/timeline kept BEFORE each moment (default 2.0)")
    an.add_argument("--post", type=float, default=4.0,
                    help="seconds of audio/timeline kept AFTER each moment (default 4.0)")
    an.add_argument("--min-gap", type=float, default=2.0,
                    help="minimum response gap in seconds to surface as a "
                         "candidate (default 2.0)")
    an.add_argument("--format", default="html", choices=["html", "json"],
                    help="output: 'html' (the self-contained dashboard, default) "
                         "or 'json' (ranked candidates + metadata to stdout)")
    an.add_argument("--out", default=None, metavar="PATH",
                    help="where to write the dashboard (default hotato-analyze.html); "
                         "with --format json, also writes the stdout JSON here (--top 0 for all)")
    an.add_argument("--no-open", action="store_true",
                    help="do not launch a browser for the HTML dashboard; just "
                         "write and print the path")
    an.set_defaults(func=_cmd_analyze)

    # --- prove: compose the evidence lanes into one release proof -----------
    pv = sub.add_parser(
        "prove",
        help="compose the checks you already ran (contracts, suite, "
             "before/after, gauntlet) into one proof, headlined by the claim "
             "its evidence supports: contracts alone reads 'Captured "
             "Evidence', not a release proof. Exit 0 only when every check "
             "passed; a check that cannot back its claim exits non-zero",
        description=(
            "hotato prove composes the checks you already ran -- one lane per "
            "flag -- into ONE portable proof, headlined by the CLAIM SCOPE "
            "the evidence actually supports: "
            "contracts alone re-score the stored clip, so the text opens with "
            "'(FROZEN CLIP): ... it did not test your agent' (add "
            "--replay-agent to test the agent; proof.json marks the lane "
            "mode frozen or replay) and proof.md reads 'Captured Evidence "
            "(FROZEN CLIP)', a suite/gauntlet run as 'Test "
            "Suite', and a before/after lane reaches 'Candidate Revision' "
            "(or 'Deployed Revision') only when you also bind the candidate "
            "identity via --candidate-config-hash and --provider (plus "
            "--deployment-id). It never claims more than the lanes support. "
            "Each flag activates one lane: "
            "--contracts re-scores a directory of hotato contracts through "
            "contract verify's own logic; --suite runs a suite.v1 of "
            "conversation-tests through the suite runner; --before/--after "
            "scores the battery rollup (with its "
            "--min-n refusal); --gauntlet runs the bundled deterministic "
            "stress suite. It adds no new scoring engine: every number here "
            "is one contract verify / suite run / verify / gauntlet already "
            "measures. The verdict is FAIL-CLOSED: overall pass only when "
            "EVERY activated lane passed; any failed or regressed lane is a "
            "fail; a refused or inconclusive lane (with none failed) is "
            "inconclusive and exits non-zero, so CI never reads 'could not "
            "tell' as green. Zero activated lanes is a usage error: a proof "
            "of nothing is refused, not an empty pass. It writes "
            "proof.json (schema hotato.proof.v1) + proof.md; the proof "
            "carries verdicts, counts, relative input names, and sha256 "
            "digests only (no transcript text, no audio bytes, no absolute "
            "paths), plus a content_id computed over the canonical JSON "
            "without the content_id field, so the same inputs under a "
            "pinned SOURCE_DATE_EPOCH regenerate the same address."
        ),
        epilog=(
            _exit_codes_epilog("prove") + "\n\n"
            "Examples:\n"
            "  hotato prove --contracts contracts/ --gauntlet\n"
            "  hotato prove --contracts contracts/ --suite ci.suite.yaml "
            "--agent support-v3\n"
            "  hotato prove --before before/ --after after/ --min-n 5 "
            "--name support-v3-rc2 --format json\n"
            "  hotato prove --contracts contracts/ --out proofs/rc2/"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pv.add_argument("--contracts", default=None, metavar="DIR",
                    help="contracts lane: re-score a directory of hotato "
                         "contracts (or one bundle) against each contract's "
                         "recorded policy, exactly as hotato contract verify "
                         "does")
    pv.add_argument("--replay-agent", default=None, metavar="TARGET",
                    help="contracts lane in replay mode: replay each "
                         "contract's pinned caller audio against TARGET "
                         "(cmd:<command>, livekit:ws://host:port, "
                         "pipecat:ws://host:port, vapi:<assistantId> or "
                         "ws://host:port/path; demo "
                         "runs the bundled stand-in agent that yields) and "
                         "score the new recording, exactly as hotato contract "
                         "verify --replay --agent TARGET does (docs/REPLAY.md)")
    pv.add_argument("--replay-out", default=None, metavar="DIR",
                    help="where replayed recordings are written (default "
                         "hotato-replay/)")
    pv.add_argument("--replay-pace", default=None, choices=["lockstep", "realtime"],
                    help="replay pacing (default lockstep)")
    pv.add_argument("--replay-allow-remote", action="store_true",
                    help="allow a non-loopback wss:// replay target or a vapi: or "
                         "elevenlabs: target")
    pv.add_argument("--replay-max-calls", default=None, type=int, metavar="N",
                    help="a vapi: or elevenlabs: target places one billed call per "
                         "contract (and per variant); refuse a run that would "
                         "place more than N in all (default 20)")
    pv.add_argument("--variants", type=int, default=None, metavar="N",
                    help="also replay N caller-timing variants of each pinned "
                         "call (earlier/later start, shorter/longer turn, a "
                         "mid-turn pause, line noise) against the agent and "
                         "report 'held on K of N variants' (needs --contracts "
                         "and --replay-agent)")
    pv.add_argument("--variants-seed", type=int, default=None, metavar="SEED",
                    help="seed for --variants (default: derived from each "
                         "contract id, so reruns are byte-identical)")
    pv.add_argument("--noise", default=None, metavar="SCENES",
                    type=_noise_scenes_arg,
                    help="with --variants: layer named acoustic scenes on the "
                         "variants, comma separated, used in turn: babble, tv, "
                         "wind, speakerphone_echo (synthesized, seeded)")
    pv.add_argument("--suite", default=None, metavar="SUITE.json",
                    help="suite lane: run a suite.v1 of conversation-tests "
                         "offline through the deterministic suite runner "
                         "(requires --agent)")
    pv.add_argument("--agent", default=None, metavar="NAME",
                    help="agent id the suite lane runs against (required "
                         "with --suite)")
    pv.add_argument("--before", default=None, metavar="RUN.json|DIR",
                    help="before/after lane: the OLD run envelope(s) "
                         "(requires --after)")
    pv.add_argument("--after", default=None, metavar="RUN.json|DIR",
                    help="before/after lane: the NEW run envelope(s) "
                         "(requires --before)")
    pv.add_argument("--min-n", type=int, default=3,
                    help="minimum previously-failing fixtures the "
                         "before/after lane needs to support its claim "
                         "(default 3); below it the lane is inconclusive, "
                         "not a pass")
    pv.add_argument("--gauntlet", action="store_true",
                    help="gauntlet lane: run the bundled deterministic "
                         "turn-taking stress suite")
    pv.add_argument("--candidate-config-hash", dest="candidate_config_hash",
                    default=None, metavar="HASH",
                    help="bind the candidate's config identity (an opaque "
                         "digest, not a path): with --provider it raises a "
                         "before/after proof from Test Suite to Candidate "
                         "Revision; recorded as evidence but never raises the "
                         "scope without the before/after lane")
    pv.add_argument("--provider", default=None, metavar="NAME",
                    help="the candidate's provider/runner name; with "
                         "--candidate-config-hash it grounds the candidate "
                         "identity a before/after proof needs to claim "
                         "Candidate Revision")
    pv.add_argument("--deployment-id", dest="deployment_id",
                    default=None, metavar="ID",
                    help="a deployment identifier: only on top of a bound "
                         "candidate (--candidate-config-hash + --provider) "
                         "does it raise a before/after proof to Deployed "
                         "Revision; alone it is recorded but never elevates")
    pv.add_argument("--name", default=None, metavar="NAME",
                    help="name the proof (letters, digits, dot, underscore, "
                         "hyphen); also the default output directory name "
                         "(default 'proof'; the directory of a --replay-agent "
                         "run is then 'proof-replay')")
    pv.add_argument("--out", default=None, metavar="DIR",
                    help="directory for proof.json + proof.md (default "
                         ".hotato/proofs/<name>/)")
    pv.add_argument("--junit", default=None, metavar="PATH",
                    help="also write a JUnit XML report (one testsuite per "
                         "evidence lane; a refused or inconclusive lane is "
                         "an <error>, never a silent pass) for a CI "
                         "dashboard")
    pv.add_argument("--contracts-result", default=None, metavar="PATH",
                    help="also write the contracts lane's full per-contract "
                         "result (the JSON hotato contract verify --format "
                         "json prints) to PATH")
    pv.add_argument("--contracts-junit", default=None, metavar="PATH",
                    help="also write the contracts lane's per-contract JUnit "
                         "XML (one testcase per contract) to PATH")
    pv.add_argument("--step-summary", default=None, metavar="PATH",
                    help="append the contracts lane's tight Markdown summary "
                         "to PATH (e.g. $GITHUB_STEP_SUMMARY); fail-open")
    pv.add_argument("--pr-comment", default=None, metavar="PATH",
                    help="append the contracts lane's share-safe PR-comment "
                         "block to PATH; fail-open")
    _add_format_arg(pv)
    _add_brief_arg(pv, "the verdict and the counts")
    pv.set_defaults(func=_cmd_prove)

    # --- candidate: compute + verify the candidate-config binding hash ------
    cand = sub.add_parser(
        "candidate",
        help="compute and verify the candidate-config binding hash that raises "
             "a before/after proof to Candidate Revision "
             "(hotato candidate hash/verify)",
        description=(
            "Candidate-identity binding: the hermetic half of the "
            "candidate-bound proof path. `candidate hash` fetches a provider's "
            "live assistant config, strips the volatile identity noise that "
            "changes without a semantic change (id, orgId, createdAt, "
            "updatedAt, isServerUrlSecretSet), and prints a deterministic "
            "sha256 over the remaining semantic fields (model, voice, "
            "firstMessage, transcriber, the start/stopSpeakingPlan interruption "
            "settings, the system prompt, tools). `candidate verify` "
            "re-fetches, recomputes, and REFUSES on drift. The flow: "
            "candidate hash (before the change) -> drive the before/after "
            "calls -> candidate verify --expect <hash> (after) -> hotato prove "
            "--before ... --after ... --candidate-config-hash <hash> --provider "
            "vapi. The hash is a MEASURED binding of the candidate's "
            "configuration, not an authentication of the runner: "
            "evidence_authority stays 'measured' and the proof never claims "
            "runner_authenticated."
        ),
        epilog=_exit_codes_epilog("candidate"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    candsub = cand.add_subparsers(dest="candidate_command", required=True,
                                  metavar="hash|verify")

    ch = candsub.add_parser(
        "hash",
        help="compute the candidate config hash from a live provider config "
             "(or a local --config file)",
        description=(
            "Fetch a provider's live assistant config, strip the volatile "
            "identity noise, and print a deterministic config hash to pass to "
            "hotato prove --candidate-config-hash. With --config it hashes a "
            "LOCAL config file instead (no network, no key), so the pure hashing "
            "path is usable without a provider account. --out saves the "
            "canonicalized config (volatile keys stripped) for inspection; it "
            "carries no API key (the key is never in the provider's config "
            "response). The hash is a MEASURED binding of the configuration, not "
            "an authentication of the runner."
        ),
        epilog=(
            _exit_codes_epilog("candidate hash") + "\n\n"
            "Examples:\n"
            "  hotato candidate hash --provider vapi --assistant asst_123\n"
            "  VAPI_API_KEY=... hotato candidate hash --provider vapi "
            "--assistant asst_123 --out candidate-config.json\n"
            "  hotato candidate hash --config candidate-config.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ch.add_argument("--provider", default=None, metavar="NAME",
                    help="the candidate's provider/runner (vapi); with "
                         "--assistant it fetches and hashes the live config")
    ch.add_argument("--assistant", default=None, metavar="ID",
                    help="the assistant id to fetch (with --provider)")
    ch.add_argument("--api-key", dest="api_key", default=None, metavar="KEY",
                    help="the provider API key; falls back to VAPI_API_KEY "
                         "(vapi) in the environment")
    ch.add_argument("--config", default=None, metavar="FILE",
                    help="hash a LOCAL config file instead of fetching (no "
                         "network, no key); mutually exclusive with "
                         "--provider/--assistant")
    ch.add_argument("--base-url", dest="base_url", default=None, metavar="URL",
                    help="override the provider API base URL (default "
                         "https://api.vapi.ai for vapi)")
    ch.add_argument("--out", default=None, metavar="FILE",
                    help="also save the canonicalized config (volatile keys "
                         "stripped) as JSON")
    _add_format_arg(ch)
    ch.set_defaults(func=_cmd_candidate_hash)

    cvf = candsub.add_parser(
        "verify",
        help="re-fetch the live config, recompute its hash, and REFUSE on drift "
             "from --expect",
        description=(
            "The refuse-on-drift gate. Re-fetch the provider's live assistant "
            "config, recompute its hash, and compare it to --expect (the hash "
            "you recorded with `candidate hash` before the change). Exit 0 when "
            "the config is unchanged (the candidate held), exit 1 when it "
            "DRIFTED (the candidate_revision claim over this run is void), exit 2 "
            "on a usage or network error. Run it after the before/after calls: "
            "if it fails, the proof cannot honestly claim candidate_revision."
        ),
        epilog=(
            _exit_codes_epilog("candidate verify") + "\n\n"
            "Examples:\n"
            "  hotato candidate verify --provider vapi --assistant asst_123 "
            "--expect 'sha256:THE_HASH'"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cvf.add_argument("--provider", default=None, metavar="NAME",
                     help="the candidate's provider/runner (vapi)")
    cvf.add_argument("--assistant", default=None, metavar="ID",
                     help="the assistant id to re-fetch")
    cvf.add_argument("--expect", required=True, metavar="HASH",
                     help="the config hash recorded before the change (from "
                          "hotato candidate hash); drift from it is refused")
    cvf.add_argument("--api-key", dest="api_key", default=None, metavar="KEY",
                     help="the provider API key; falls back to VAPI_API_KEY "
                          "(vapi) in the environment")
    cvf.add_argument("--base-url", dest="base_url", default=None, metavar="URL",
                     help="override the provider API base URL (default "
                          "https://api.vapi.ai for vapi)")
    _add_format_arg(cvf)
    cvf.set_defaults(func=_cmd_candidate_verify)

    # --- investigate: one call-id (or local WAV) -> ranked candidates + the -
    # --- exact command to label each one into a signed, CI-ready contract ---
    iv = sub.add_parser(
        "investigate",
        help="pull/open one recording, authenticate its capture origin, run "
             "the K6 trust gate, and rank its candidate moments -- with the "
             "exact command to label each one into a contract",
        description=(
            "One recording in, ranked candidate turn-taking moments out: "
            "opens a local dual-channel WAV, or pulls one live from a "
            "connected stack (--stack/--call-id, reusing the same fetch "
            "`hotato scan --from` uses), authenticates its capture origin (a "
            "previously-frozen fixture clip, a fetch from the stack's own "
            "API for a named call id, or an operator-asserted local file), "
            "runs the input-health / K6 verdict-eligibility gate (`hotato "
            "check WAV --trust-only`, contract mode), and scans it for candidate moments "
            "(`hotato scan`). Discovery only: no intent is inferred and no "
            "verdict or label is ever fabricated here -- a suspected channel "
            "swap or crosstalk REFUSES the verdict path (advisory candidates "
            "are still shown) until you confirm the mapping or fix it. State "
            "persists to .hotato/investigate-state.json (also a valid "
            "FILE#N candidate ref for `hotato pin --promote` / `hotato "
            "contract create --from-candidate`)."
        ),
        epilog=(
            _exit_codes_epilog("investigate") + "\n\n" + _LABEL_NOTE + "\n\n"
            "Examples:\n"
            "  hotato check --rank --demo\n"
            "  hotato check --rank call.wav\n"
            "  hotato check --rank --stack vapi --call-id abc123\n"
            "  hotato check --rank --transcript chat.json   (score a text "
            "transcript, no audio)\n"
            "  hotato pin --promote .hotato/investigate-state.json#N "
            "--expect yield"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    iv.add_argument("source", nargs="?", default=None, metavar="SOURCE",
                    help="a local dual-channel WAV path (omit when using "
                         "--demo or --stack/--call-id)")
    iv.add_argument("--demo", action="store_true",
                    help="score the stereo demo call bundled with hotato "
                         "instead of a SOURCE -- a no-recording on-ramp that "
                         "runs the same scorer on a packaged sample (works "
                         "from any directory after install)")
    iv.add_argument("--stack", default=None, choices=list(_capture.PULL_STACKS),
                    help="pull the recording from this connected stack "
                         "instead of a local SOURCE")
    iv.add_argument("--call-id", default=None, metavar="ID",
                    help="the call/recording id to pull (with --stack); for "
                         "twilio pass a Recording SID (RE...)")
    iv.add_argument("--transcript", default=None, metavar="FILE",
                    help="score a timestamped, speaker-labeled TRANSCRIPT "
                         "(JSON, no audio) instead of a recording, so a "
                         "text/chat agent is scorable: turn timings are "
                         "text-derived, so acoustic overlap (talk-over, "
                         "premature start) is reported null with a reason. "
                         "Mutually exclusive with a SOURCE / --demo / "
                         "--stack / --call-id")
    iv.add_argument("--caller-role", default=None, metavar="ROLE",
                    help="transcript role to treat as the CALLER (overrides "
                         "the built-in caller aliases, e.g. a custom label)")
    iv.add_argument("--agent-role", default=None, metavar="ROLE",
                    help="transcript role to treat as the AGENT (overrides "
                         "the built-in agent aliases, e.g. a custom label)")
    _add_cred_args(iv)
    iv.add_argument("--allow-mono", action="store_true",
                    help="allow pulling a mono/mixed stack recording "
                         "(degraded; it will not be candidate-eligible for "
                         "separated scoring)")
    iv.add_argument("--caller-channel", type=_channel_arg, default=0)
    iv.add_argument("--agent-channel", type=_channel_arg, default=1)
    iv.add_argument("--min-gap", type=float, default=2.0,
                    help="minimum response gap in seconds to surface as a "
                         "candidate (default 2.0)")
    iv.add_argument("--top", type=int, default=10,
                    help="how many top candidate moments to show and print "
                         "label commands for (default 10; 0 shows all)")
    iv.add_argument("--all", action="store_true",
                    help="show all candidates within --top in the human report "
                         "(default: one highlight; --top 0 removes the cap)")
    iv.add_argument("--state", default=None, metavar="PATH",
                    help="investigate state file (default "
                         ".hotato/investigate-state.json in the current "
                         "directory)")
    iv.add_argument("--confirm-channels", action="store_true",
                    help="human confirmation that the caller/agent channel "
                         "mapping is correct despite a suspected swap or "
                         "crosstalk/leakage; without it the verdict path is "
                         "refused (K6), though candidates are still shown")
    _add_format_arg(iv)
    iv.set_defaults(func=_cmd_investigate)

    # --- describe: the generated capability manifest (machine-drivability) --
    ds = sub.add_parser(
        "describe",
        help="emit a generated capability manifest of the whole CLI (every "
             "subcommand, its args, and its exit codes)",
        description=(
            "Walk this CLI's own argparse structure and emit a generated "
            "CAPABILITY MANIFEST: every subcommand's name, purpose, argument "
            "list (name, type, required, default, help), and documented exit "
            "codes, plus the tool version and the schema URLs (envelope v1/v2, "
            "error). One call for an agent to learn the whole CLI instead of "
            "scraping --help across every subcommand. Generated straight from "
            "the parser, so it can never drift from the real flags. Pure and "
            "deterministic: same input, same output, every time."
        ),
        epilog=_exit_codes_epilog("describe"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ds.add_argument("--format", default="text", choices=["json", "text"],
                    help="output format (default text: a readable summary; "
                         "json for the machine manifest)")
    ds.set_defaults(func=_cmd_describe)

    from . import initcmd as _initcmd
    from . import initwire as _initwire

    it = sub.add_parser(
        "init",
        help="wire talk-over, cut-off and dead-air checks into this repo "
             "(hotato init [--stack S] [--ci github] [--no-agents-md]), "
             "scaffold a hotato integration, a whole-repo starter kit, a "
             "CI gate config (hotato init starter | ci), "
             "auto-detect the stack and scaffold in one command "
             "(hotato init --auto), or register hotato with the project's "
             "coding agents (hotato init --agents)",
        description=(
            "Scaffolding for adding hotato to a voice-agent repository. "
            "Bare, or with --stack / --ci / --dry-run, it wires the "
            "turn-taking checks into the repo at --out (default .): "
            "hotato.checks.json (the recordings to check and the talk-over, "
            "cut-off and dead-air limits), tests/test_hotato_turn_taking.py "
            "(a pytest test on the hotato pytest plugin that checks the "
            "stack's captured recordings, or the sample call bundled with "
            "hotato until one exists, offline), with --ci github a "
            "workflow running that test and the hotato GitHub Action on "
            "pinned contracts, and an AGENTS.md section (and the same in "
            "CLAUDE.md when it exists), fenced by begin/end markers so a "
            "re-run replaces only that section, telling coding agents how to "
            "run the checks and pin a failing call (--no-agents-md skips "
            "it). The stack is detected read-only from pyproject.toml, "
            "requirements.txt or package.json when --stack is omitted. A "
            "file that exists is never overwritten: it is reported as "
            "skipped. Idempotent; --dry-run prints the file plan and writes "
            "nothing. Other modes: a "
            "a whole-repo starter kit -- CI gate, hotato.yaml, "
            "contracts/, reports/ (see hotato init starter --help), one "
            "canonical turn-taking gate config for GitLab CI, Jenkins, "
            "Azure Pipelines, or CircleCI (see hotato init ci --help), or, "
            "two more no-subcommand modes. With --auto, hotato "
            "READ-ONLY inspects the project's declared dependencies "
            "(pyproject.toml, requirements.txt, package.json) for a known "
            "voice-agent framework and any committed call recordings, then "
            "scaffolds the starter kit pre-tuned to what it found (it never "
            "imports or runs project code, and refuses cleanly with the "
            "manual path when it detects neither). With --agents on its own, hotato "
            "writes a one-line registration into the agent config surfaces "
            "already present in the current directory: an AGENTS.md section, "
            "a Claude Code skill (or CLAUDE.md section) and a Cursor rule. "
            "Idempotent and additive: delimited "
            "blocks are refreshed in place, every byte outside them is "
            "preserved, and a second run changes nothing."
        ),
        epilog=(
            _exit_codes_epilog("init") + "\n\n"
            "Zero-config onboarding:\n"
            "  # wire the checks into this repo (stack detected), CI, agents\n"
            "  hotato init --ci github --agents\n"
            "  # the same for a named stack; print the file plan only\n"
            "  hotato init --stack livekit --ci github --agents --dry-run\n"
            "  # detect the stack and scaffold the tuned kit\n"
            "  hotato init --auto\n"
            "  # scaffold into the current repo (the default location)\n"
            "  hotato init --auto --out .\n"
            "  # register hotato with the project's agents\n"
            "  hotato init --agents"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    it.add_argument(
        "--auto", action="store_true",
        help="auto-detect the voice-agent framework from the project's "
             "declared dependencies (read-only) and scaffold the starter kit "
             "tuned for it; runs on its own, without a subcommand",
    )
    it.add_argument(
        "--agents", action="store_true",
        help="on its own: register hotato with the agent config surfaces "
             "in the current directory (AGENTS.md, Claude Code skill, Cursor "
             "rule); with --stack / --ci / --dry-run it changes nothing (the "
             "AGENTS.md section is written by default)",
    )
    it.add_argument(
        "--no-agents-md", action="store_true",
        help="leave AGENTS.md and CLAUDE.md alone (by default init adds or "
             "refreshes a marked hotato section in AGENTS.md, and in CLAUDE.md "
             "when it exists)",
    )
    it.add_argument(
        "--stack", dest="wire_stack", default=None,
        choices=list(_initwire.STACKS), metavar="STACK",
        help="voice stack whose recordings the checks read: "
             + ", ".join(_initwire.STACKS)
             + " (default: detected from the declared dependencies, else "
             "generic, which checks the bundled sample)",
    )
    it.add_argument(
        "--ci", dest="wire_ci", default=None, choices=list(_initwire.CI_CHOICES),
        help="also write a CI workflow (github: .github/workflows/hotato.yml "
             "using the hotato GitHub Action)",
    )
    it.add_argument(
        "--dry-run", action="store_true",
        help="print the file plan (create / skip / append / replace) and "
             "write nothing",
    )
    it.add_argument(
        "--out", default=".", metavar="DIR",
        help="repo root to wire (bare init, --stack, --ci, --dry-run) or "
             "directory to scaffold the detected starter kit into (--auto); "
             "--agents on its own always registers in the current directory; "
             "default . -- your existing repo root",
    )
    it.add_argument(
        "--force", action="store_true",
        help="[--auto] overwrite existing files in --out (bare init never "
             "overwrites)",
    )
    _add_format_arg(it, choices=("text", "json"))
    it.set_defaults(func=_cmd_init_group)
    itsub = it.add_subparsers(dest="init_command", required=False,
                              metavar="starter|ci")
    ist = itsub.add_parser(
        "starter",
        help="generate a whole-repo starter kit: CI gate, hotato.yaml, "
             "contracts/, reports/",
        description=(
            "Generate a whole-repo starter kit for adding hotato to an "
            "EXISTING voice-agent repository (pass --out .): a GitHub "
            "Actions workflow that verifies contracts/ on "
            "push, pull request, and weekly (a no-op, never a failure, "
            "until you have added a first one); a hotato.yaml config "
            "skeleton tuned for the stack (credential env var names for an "
            "auto-pull stack, or a plain no-credentials-needed note for a "
            "capture-in-your-infra stack); contracts/ and "
            "reports/ directories with README stubs; and .gitignore entries "
            "that exclude local/pulled recordings while keeping pinned "
            "contract audio clips committed. Generated files "
            "are deliberately namespaced (HOTATO.md, not README.md; "
            "hotato-contracts.yml, not hotato.yml) so a first run does not "
            "collide with files a real repo almost always already has. "
            "Offline scaffolding: no network, no credentials needed to "
            "generate. Every stack referenced here ships a real hotato "
            "connector today (see docs/ADAPTER-STATUS.md); vapi/retell/"
            "twilio auto-pull the recording, livekit/pipecat are capture-"
            "in-your-infra."
        ),
        epilog=(
            _exit_codes_epilog("init starter") + "\n\n"
            "Examples:\n"
            "  hotato init starter --stack generic --out .\n"
            "  hotato init starter --stack vapi    --out .\n"
            "  hotato init starter --stack livekit --out ./my-agent-repo\n"
            "  hotato init starter --stack pipecat --out . --force\n\n"
            "Then:\n"
            "  cat HOTATO.md\n"
            "  hotato contract create --stereo call.wav --onset 42.18 "
            "--expect yield --id refund-cutoff-001 --out contracts\n"
            "  hotato prove --contracts contracts\n"
            "  HOTATO.md lists what was added and the next steps; prove "
            "--contracts is the CI gate, run locally."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ist.add_argument("--stack", required=True, choices=list(_initcmd.STARTER_STACKS),
                     help="voice stack this repo runs on")
    ist.add_argument("--out", required=True, metavar="DIR",
                     help="directory to scaffold the starter kit into "
                          "(often . -- your existing repo root)")
    ist.add_argument("--force", action="store_true",
                     help="overwrite existing files in --out")
    _add_format_arg(ist, choices=("text", "json"))
    ist.set_defaults(func=_cmd_init_starter)

    ic = itsub.add_parser(
        "ci",
        help="generate the turn-taking gate config for GitLab CI, Jenkins, "
             "Azure Pipelines, or CircleCI",
        description=(
            "Generate the one canonical CI config the chosen system reads "
            "(.gitlab-ci.yml, Jenkinsfile, azure-pipelines.yml, or "
            ".circleci/config.yml), so the same exit-code gate the shipped "
            "GitHub Action runs lands in any CI: every pipeline run installs "
            "the pinned hotato release (the version that generated the "
            "file), verifies contracts/ with `hotato prove --contracts`, "
            "and publishes the JSON report plus the JUnit file; a "
            "regression exits non-zero and "
            "fails the pipeline. The gate is guarded, so an empty "
            "contracts/ directory is a normal starting state, "
            "never a red pipeline. Offline scaffolding: no network, no "
            "credentials needed to generate."
        ),
        epilog=(
            _exit_codes_epilog("init ci") + "\n\n"
            "Examples (gitlab writes .gitlab-ci.yml, jenkins a Jenkinsfile,\n"
            "azure azure-pipelines.yml, circleci .circleci/config.yml):\n"
            "  hotato init ci --system gitlab\n"
            "  hotato init ci --system jenkins\n"
            "  hotato init ci --system azure\n"
            "  hotato init ci --system circleci\n"
            "  hotato init ci --system gitlab --out ./repo --force\n\n"
            "Then:\n"
            "  hotato contract create --stereo call.wav --onset 42.18 "
            "--expect yield --id refund-cutoff-001 --out contracts\n"
            "  hotato prove --contracts contracts\n"
            "  A contract contains call audio. Commit the config and only "
            "contracts approved for this repo."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ic.add_argument("--system", required=True, choices=list(_initcmd.CI_SYSTEMS),
                    help="CI system to generate the gate config for")
    ic.add_argument("--out", default=".", metavar="DIR",
                    help="directory to write the config into (default . -- "
                         "your existing repo root)")
    ic.add_argument("--force", action="store_true",
                    help="overwrite an existing config file in --out")
    _add_format_arg(ic, choices=("text", "json"))
    ic.set_defaults(func=_cmd_init_ci)

    # --- pr comment: the PR comment the GitHub Action posts ------------------
    prp = sub.add_parser(
        "pr",
        help="render the pull request comment for a check result "
             "(hotato pr comment)",
        description=(
            "Render one pull request comment from a check result: verdict, "
            "the cases that did not pass, and the evidence paths (see "
            "hotato pr comment --help). The other pr commands are retired."
        ),
        epilog=_exit_codes_epilog("pr"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    prsub = prp.add_subparsers(dest="pr_command", required=True,
                               metavar="comment")
    pcm = prsub.add_parser(
        "comment",
        help="render the one pull-request comment for a CI run: verdict, "
             "the cases that did not pass with their evidence, the "
             "red-to-green comparison with the base branch, and links to "
             "Failure Records and evidence cards (offline; posting is the "
             "Action's comment-pr step)",
        description=(
            "Render the Markdown body of ONE sticky pull-request comment "
            "(also what the root Action writes to the job summary) from a "
            "hotato machine result: a suite run (hotato suite run --format "
            "json), a saved conversation test run, "
            "or a contract verification (hotato contract verify --format "
            "json). The comment carries the overall verdict; a table of every "
            "case that did not pass (status, case, what failed, the measured "
            "evidence, and its files); with --base, a red-to-green "
            "comparison against the base branch's result of the same kind "
            "(fixed, newly failing, still failing, now inconclusive); and the "
            "paths of the Failure Records (--records-index) and SVG evidence "
            "cards (--cards) inside the uploaded results artifact, linked "
            "through --artifact-url or --run-url. The first line is the "
            "hidden marker the poster uses to update one comment in place. "
            "Offline and deterministic: the same files and flags render the "
            "same bytes, and a missing or unusable --base is a line in the "
            "comment, never an error. This command never posts anything."
        ),
        epilog=(
            _exit_codes_epilog("pr comment") + "\n\n"
            "Examples:\n"
            "  hotato pr comment .hotato/results/suite-run.json\n"
            "  hotato pr comment head/contract-verify.json --base "
            "base/contract-verify.json --base-label main --out comment.md\n"
            "  hotato pr comment .hotato/results/test-run.json --cards "
            ".hotato/results/cards --artifact-root .hotato/results\n\n"
            "See docs/retired/PR-COMMENT.md."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pcm.add_argument("result", metavar="RESULT",
                     help="the machine result JSON of this run (suite-run, "
                          "test-run, or contract-verify)")
    pcm.add_argument("--base", default=None, metavar="FILE",
                     help="the base branch's machine result of the same kind, "
                          "for the red-to-green comparison; a missing file is "
                          "reported in the comment, never an error")
    pcm.add_argument("--base-label", default=None, metavar="TEXT",
                     help="how to name the base in the comment, e.g. main")
    pcm.add_argument("--records-index", default=None, metavar="FILE",
                     help="the index.json that hotato record render --all "
                          "wrote, to list each case's Failure Record")
    pcm.add_argument("--cards", default=None, metavar="DIR",
                     help="render one SVG evidence card per "
                          "failing contract or test run into DIR and list it")
    pcm.add_argument("--artifact-root", default=None, metavar="DIR",
                     help="show file paths relative to DIR, the directory "
                          "your workflow uploads as the results artifact")
    pcm.add_argument("--run-url", default=None, metavar="URL",
                     help="the workflow run page, linked as where the results "
                          "artifact is")
    pcm.add_argument("--artifact-url", default=None, metavar="URL",
                     help="a direct link to the uploaded results artifact "
                          "(preferred over --run-url when both are given)")
    pcm.add_argument("--reproduce", default=None, metavar="COMMAND",
                     help="the command that produced RESULT, shown as the "
                          "local reproduce line")
    pcm.add_argument("--max-rows", type=int, default=25, metavar="N",
                     help="cap on the rows of each table (default 25); the "
                          "rest are counted, never dropped silently")
    pcm.add_argument("--out", default=None, metavar="FILE",
                     help="write the comment to FILE instead of stdout")
    _add_format_arg(pcm, choices=("markdown", "json"), default="markdown",
                    help="markdown (default): the comment body; json: the "
                         "body plus the verdict and the card paths")
    pcm.set_defaults(func=_cmd_pr_comment)

    # --- fleet: the local, self-hosted Guardian control plane ----------------
    def _fleet_common(sp):
        """Add --home / --workspace|-w / --format to a fleet LEAF parser."""
        sp.add_argument("--home", default=None, metavar="DIR",
                        help="fleet control-plane home (default ~/.hotato/fleet)")
        sp.add_argument("--workspace", "-w", default="default", metavar="ID",
                        help="workspace id (default 'default')")
        _add_format_arg(sp, choices=("text", "json"))

    def _fleet_parser(parent, name, dotted, help_text):
        """Add a fleet subparser carrying the uniform ``Exit codes:`` epilog
        (templated from the single ``_EXIT_CODES`` source of truth, like every
        other subparser)."""
        return parent.add_parser(
            name, help=help_text,
            epilog=_exit_codes_epilog(dotted),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )

    # Commands packages add by dropping a module into hotato/commands/ (or a
    # hotato.commands entry point): registered after the built-ins, which
    # they may not shadow. See docs/CONTRIBUTING-PACKAGES.md.
    if include_registered:
        _commands.register_into(sub, None if entry_points else _commands.in_package())

    # The lab listing (`hotato lab --help`) renders from the (name, help)
    # pairs the router collected while the commands above registered.
    p._hidden_help = dict(sub.hidden_help)
    _retire.add_fold_flags(p)
    _retire.hide_from_help(p)
    _retire.add_fold_epilogs(p)
    if full_help:
        rank = {name: i for i, name in enumerate(_FIRST_RUN_COMMANDS)}
        sub._choices_actions.sort(key=lambda a: (rank.get(a.dest, len(rank)), a.dest))

    return p


def _route_bare_folder(argv, parser) -> "list | None":
    """Nicety: ``hotato <folder>`` (a bare positional that is an existing
    directory, not a known subcommand or a flag) routes to ``analyze <folder>``.
    Returns the rewritten argv, or None to leave it untouched."""
    if not argv:
        return None
    first = argv[0]
    if first.startswith("-"):
        return None
    subcommands = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subcommands = set(action.choices)
            break
    if first in subcommands:
        return None
    if os.path.isdir(first):
        return ["analyze"] + list(argv)
    return None


def _unknown_command(argv, parser) -> "str | None":
    """The message for a first word that is no command: the closest real one
    and the same short list ``hotato --help`` shows. argparse's own error
    would list every hidden and retired name."""
    if not argv or argv[0].startswith("-"):
        return None
    first = argv[0]
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction) and first in action.choices:
            return None
    secret = looks_like_a_key(first) and not os.path.exists(first)
    lines = ["unknown command (not shown: it looks like a key)." if secret
             else f"unknown command {first!r}."]
    close = difflib.get_close_matches(
        first.lower(), [*_FIRST_RUN_COMMANDS, "connect"], n=1, cutoff=0.6)
    if os.path.isfile(first):
        lines.append(f"To check this recording: hotato check {quote_path(first)}")
    elif close:
        lines.append(f"Did you mean: hotato {close[0]}")
    lines.append("Commands:")
    lines += [f"  {name:<7}{blurb}" for name, blurb in _FIRST_RUN_COMMANDS.items()]
    lines.append("Run hotato --help for more.")
    return "\n".join(lines)


def main(argv=None) -> int:
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw and raw[0] == "--no-attribution":
        # A global flag ahead of the command: strip it before the routers see
        # argv, and switch the HTML footer off for this run only.
        from . import attribution as _attribution

        prior = os.environ.get(_attribution.ENV_VAR)
        os.environ[_attribution.ENV_VAR] = "1"
        try:
            return main(raw[1:])
        finally:
            if prior is None:
                os.environ.pop(_attribution.ENV_VAR, None)
            else:
                os.environ[_attribution.ENV_VAR] = prior
    gone = _retire.removed_notice(raw)
    if gone is not None:
        # a command removed from the package: one line naming what to do instead
        print(gone, file=sys.stderr)
        return 2
    return _dispatch(raw)


def _wants_json(argv) -> bool:
    argv = list(argv)
    return any(
        flag in ("--format=json", "--form=json")
        or (flag in ("--format", "--form") and i + 1 < len(argv) and argv[i + 1] == "json")
        for i, flag in enumerate(argv)
    )


def _parse_args_json_aware(parser, argv):
    """argparse's own usage errors in the one error shape (schema/error.v1.json) when --format json is asked
    for, so an agent parses every failure the same way. Exit code stays 2."""
    if not _wants_json(argv):
        # argparse reports unknown options on the root parser, not the subparser.
        if argv[:1] == ["check"]:
            parser.usage = "hotato check [RECORDING | FOLDER | --demo] [options]\nSee hotato check --help for options."
        return parser.parse_args(argv)
    orig = argparse.ArgumentParser.error

    def _json_error(self, message):
        from .errors import error_object
        print(json.dumps(error_object("usage_error", f"{self.prog}: {message}")))
        sys.exit(2)
    argparse.ArgumentParser.error = _json_error
    try:
        return parser.parse_args(argv)
    finally:
        argparse.ArgumentParser.error = orig


def _dispatch(raw) -> int:
    """Parse and run an argv without the removed-command gate: the internal
    entry for the code paths the public commands fold into (and their tests)."""
    if raw[:1] == ["--help-all"]:
        build_parser(full_help=True).parse_args(["--help"])
    parser = build_parser()
    pin_request = raw[:1] == ["pin"]
    check_request = raw[:1] == ["check"]
    explicit_audio = "--include-audio" in raw
    folded = _retire.fold(parser, raw)
    if folded is not None:
        # the replacement's own spelling, run through the existing code path:
        # no retirement notice, because the user already typed the new form
        raw = folded
    else:
        _path = _retire.resolve_path(parser, raw)
        _retire.emit_notice(_path, raw[len(_path):])
    rerouted = _route_bare_folder(raw, parser)
    parsed_argv = rerouted if rerouted is not None else raw
    unknown = _unknown_command(parsed_argv, parser)
    if unknown is not None:
        if _wants_json(parsed_argv):
            print(json.dumps(_errors.error_object("usage_error", f"hotato: {unknown}")))
        else:
            print(f"error: {_errors.hide_url_keys(unknown)}", file=sys.stderr)
        raise SystemExit(2)  # a usage error, as argparse's own is
    args = _parse_args_json_aware(parser, parsed_argv)
    if folded and folded[0] in ("report", "export"):
        args.check_copy = True
        args.explicit_audio = explicit_audio
    _settle_channels(args, parsed_argv)
    if pin_request and folded and folded[:2] == ["contract", "create"]:
        args.require_eligible = True
    # Bare `hotato` (no subcommand): the first-run screen (logo + the one
    # command to try). See hotato/intro.py.
    if getattr(args, "func", None) is None:
        from . import intro as _intro
        _intro.print_intro()
        return 0
    try:
        # argparse normally lets the last flag win. For platform input that
        # could reverse every call in the batch. Compare normalized indices
        # so e.g. --caller-channel right --caller-channel=1 stays harmless.
        if (args.func in (_cmd_platform_health, _cmd_sweep) or args.command == "ingest"
                or (args.func == _cmd_scan and getattr(args, "from", None))):
            choices = {}
            flags = iter(args.channel_flags)
            for flag, text in zip(flags, flags):
                index = _channel_arg(text)
                if choices.setdefault(flag, index) != index:
                    raise ValueError(f"Conflicting {flag} values. Specify one side, left or right.")
        with _errors.reading(_files_read(args, check_request)):
            code = args.func(args)
        if (code == 1 and folded and folded[0] in ("report", "export")
                and not any(_retire._has(folded, flag) for flag in ("--onset", "--expect"))):
            print("hotato check: exit 1: --out scored the recording against the default "
                  "yield expectation and it failed; use --fail-on critical or --fail-on warning "
                  "to set an explicit incident rule.", file=sys.stderr)
        return code
    except _errors.HANDLED as exc:
        # The SHARED handled-error contract (errors.HANDLED): ValueError, the
        # OSError family (missing / unreadable / directory / already-exists file
        # inputs), and BackendUnavailable.
        # BackendUnavailable = --backend neural requested without the [neural] extra
        # (or without cached weights): a clean, explicit config error, never a silent
        # fallback to the energy reference.
        if getattr(args, "format", "text") == "json":
            # The machine surface gets the SAME structured error object the one
            # MCP tool emits (schema/error.v1.json): ok=false, a stable
            # error_code, and exit_code 2. So an agent parses one shape for the
            # whole call lifecycle (success envelope, or this on failure). The
            # plain "error:" line below stays for --format text.
            print(_errors.safe_json_dumps(_errors.cli_error(exc), indent=2))
            return 2
        print(f"error: {_errors.hide_url_keys(exc)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
