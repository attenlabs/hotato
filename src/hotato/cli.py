"""Zero-install CLI.

    # score one recording (two-channel: caller on one channel, agent on the other)
    uvx hotato run --stereo call.wav --stack livekit --format json

    # run the bundled 8-scenario battery; exits non-zero on any regression (for CI)
    uvx hotato run --suite barge-in --stack pipecat --format json

Everything runs offline; no audio leaves the machine.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile

from . import __version__
from . import capture as _capture
from . import errors as _errors
from . import retire as _retire
from ._engine.score import ScoreConfig
from ._engine.vad import VADParams
from .channels import parse_channel as _channel_arg
from .channels import settle_agent_channel as _settle_channels
from .core import (
    SNR_GATE_DEFAULT_DB,
    SUITE_ID,
    dump_frames_for_input,
    process_exit_code,
    run_single,
    run_suite,
)
from .errors import open_regular as _open_regular


def _atomic_write_text(path: str, text: str) -> None:
    """Write ``text`` to ``path`` atomically: a temp file in the SAME directory,
    then ``os.replace`` (the pattern already proven in connections.py /
    loop.save_state). ``open(path, "w")`` truncates the target the instant it is
    opened, so a crash / full disk / kill mid-write leaves a previously-good
    ``--out`` file truncated in place; writing a temp file first and renaming it
    means the destination is only ever the old bytes or the complete new bytes,
    never a half-written mix."""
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
    "Point --backend neural at your OWN recording: "
    "hotato run --stereo your_call.wav --backend neural"
)


_SELF_TEST_NOTE = (
    "note: --suite is Hotato's SELF-TEST on synthetic fixtures -- it checks the "
    "tool itself, not your agent. To score YOUR agent, bring a real dual-channel "
    "call: hotato capture --stack vapi --call-id CALL_ID  (see: hotato)"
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
        (0, "every scorable event passed"),
        (1, "a scorable event failed (regression)"),
        (2, "usage error or unusable input (bad flags, a corrupt file, a "
            "recording or battery with no scorable events, or a --scenarios "
            "directory with no scenario files); --no-fail always exits 0"),
    ),
    "capture": (
        (0, "captured and scored, every scorable event passed"),
        (1, "a scorable event failed"),
        (2, "usage error, missing credentials, or unusable input (including "
            "a capture with no scorable events)"),
    ),
    "drive": (
        (0, "the live agent met the declared invariant on the fresh call; the "
            "recaptured contract can go green"),
        (1, "the live agent still violates the invariant on the fresh call "
            "(the gate stays red; fix the agent)"),
        (2, "the fresh call produced no scorable moment (unusable fresh "
            "evidence; still red -- re-drive the call), a usage error, a stack "
            "drive does not originate against (vapi/twilio/telnyx only; see "
            "docs/RECAPTURE.md), missing credentials, the missing --yes egress "
            "opt-in, or a missing drive target"),
    ),
    "setup": (
        (0, "the recording scaffold was printed"),
    ),
    "connect": (
        (0, "credentials stored (0600); a live auth check ran when the stack "
            "supports it"),
        (2, "usage error, missing credentials, or a failed auth check (nothing "
            "stored)"),
    ),
    "pull": (
        (0, "listed and fetched recent recordings; per-call fetch failures "
            "inside a partly successful pull are reported as skips, never a "
            "crash; with --score, every scorable event in the pulled set also "
            "passed"),
        (1, "with --score, a scorable event in the pulled set failed"),
        (2, "every listed recording failed to fetch (a vendor outage, not a "
            "completed pull), a usage error, missing credentials, --allow-mono "
            "required, a stack with no list endpoint and no explicit ids, or "
            "--score on a pulled set with no dual-channel recording to score "
            "or in which no recording produced a scorable event"),
    ),
    "sweep": (
        (0, "pulled recent recordings then analyzed them (candidate moments "
            "listed, possibly zero; never a pass/fail and never a verdict)"),
        (2, "every listed recording failed to fetch (a vendor outage, not a "
            "sweep), a usage error, missing credentials, --allow-mono "
            "required, or a stack with no list endpoint and no explicit ids"),
    ),
    "vapi": (
        (2, "no subcommand given (see hotato vapi health --help)"),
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
        (2, "no subcommand given (see hotato retell health --help)"),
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
        (2, "no subcommand given (see hotato bland health --help)"),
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
        (2, "no subcommand given (see hotato synthflow health --help)"),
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
        (2, "no subcommand given (see hotato millis health --help)"),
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
        (2, "no subcommand given (see hotato twilio health --help)"),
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
        (2, "no subcommand given (see hotato telnyx health --help)"),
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
        (2, "no subcommand given (see hotato elevenlabs health --help)"),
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
        (2, "no subcommand given (see hotato cartesia health --help)"),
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
    "serve": (
        (0, "the workspace server ran and shut down cleanly (Ctrl-C)"),
        (2, "usage error: an unusable registry/token, production database "
            "or monitor store, or the port was unavailable"),
    ),
    "console": (
        (0, "the console served and shut down cleanly (Ctrl-C)"),
        (2, "usage error: an unusable production database, registry, or "
            "token, or the port was unavailable"),
    ),
    "report": (
        (0, "report written, every scorable event passed"),
        (1, "a scorable event failed"),
        (2, "usage error or unusable input (including an unreadable or "
            "schema-mismatched --trace file); --no-fail always exits 0"),
    ),
    "team": (
        (0, "aggregated (fewer than 2 runs is stated plainly, never padded "
            "into a trend); --no-fail always exits 0"),
        (1, "--max-response-gap latency SLA breached"),
        (2, "usage error or an unreadable run directory"),
    ),
    "export": (
        (0, "exported, every scorable event passed"),
        (1, "a scorable event failed, or --max-response-gap latency SLA "
            "breached; --no-fail always exits 0"),
        (2, "usage error or unusable input"),
    ),
    "benchmark": (
        (0, "scored (a regression is reported but does not fail by default)"),
        (1, "with --fail-on-regression, a scored event failed its scenario "
            "thresholds"),
        (2, "usage error (missing --stack / --recordings) or unusable "
            "input"),
    ),
    "benchmark compare": (
        (0, "compared (measurements only; never a gate)"),
        (2, "usage error (fewer than two result files) or unreadable "
            "input"),
    ),
    "bench": (
        (2, "no subcommand given (see hotato bench run/verify --help)"),
    ),
    "bench run": (
        (0, "measured; the bench result was written (the bench measures, it "
            "never gates)"),
        (2, "usage error or unusable input (an unknown suite, a battery with "
            "missing or unrendered audio, or an unwritable --out)"),
    ),
    "bench verify": (
        (0, "re-executed the pinned suite; the recomputed result hash matches "
            "the stored one byte for byte"),
        (1, "the result file is internally consistent but re-execution does "
            "not reproduce it (a different scorer version, config, or battery "
            "render)"),
        (2, "refused: a malformed or tampered result file, a suite that is "
            "not runnable from here, or a local battery whose content hash "
            "differs from the pinned one"),
    ),
    "doctor": (
        (0, "every scorable event passed"),
        (1, "a scorable event failed"),
        (2, "usage error or unusable input; --no-fail always exits 0"),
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
    "inspect": (
        (0, "inspected"),
        (2, "missing credentials, bad flags, or an unreadable file"),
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
    "fixture": (
        (2, "no subcommand given (see hotato fixture create/promote --help)"),
    ),
    "fixture create": (
        (0, "fixture written (scored immediately)"),
        (2, "refused: unusable input or a not-scorable moment"),
    ),
    "fixture promote": (
        (0, "fixture written (scored immediately)"),
        (2, "refused: a bad candidate ref, a file that is not a sweep/analyze "
            "result, a source recording that does not resolve, or a "
            "not-scorable candidate"),
    ),
    "regression": (
        (2, "no subcommand given (see hotato regression prepare --help)"),
    ),
    "regression prepare": (
        (0, "regression candidate bundle prepared locally (not uploaded, "
            "committed, or promoted); a human review is still required"),
        (2, "refused: missing/malformed metadata, a digest mismatch, an "
            "unsafe path, unsupported/mixed audio, a remaining redaction "
            "sentinel, an ambiguous channel mapping, a public request for a "
            "private-only artifact, or a source that does not reproduce a "
            "failure; no partial output is left at --out"),
    ),
    "counterexample": (
        (2, "no subcommand given (see hotato counterexample compile/verify/reproduce/inspect/export/predicate)"),
    ),
    "counterexample compile": (
        (0, "the exact deterministic failure was preserved and the atomic private capsule earned one_minimal"),
        (1, "the exact deterministic failure was preserved in an atomic private capsule, but the candidate budget ended before one-minimality was proved"),
        (2, "refused: target is absent/advisory/inconclusive/unsupported, an input escapes the workspace, the output exists, or proof cannot complete safely"),
    ),
    "counterexample verify": (
        (0, "source and final replays, accepted deletion chain, exact failure identity, evaluator provenance, and any claimed one-minimality verified"),
        (1, "the capsule is intact but the target failure or claimed one-minimality no longer reproduces"),
        (2, "refused: malformed, tampered, unsafe, unsupported, or inconclusive capsule"),
    ),
    "counterexample reproduce": (
        (0, "the reduced fixture reproduced the source-selected structured failure branch twice under the current evaluator"),
        (1, "the capsule is intact but the exact target failure is absent under the current evaluator"),
        (2, "refused: malformed, tampered, unsafe, unsupported, or inconclusive capsule"),
    ),
    "counterexample inspect": (
        (0, "the integrity-checked capsule summary was printed without executing it"),
        (2, "refused: malformed, tampered, unsafe, or unreadable capsule"),
    ),
    "counterexample export": (
        (0, "a non-runnable share-safe projection was written atomically after the private capsule verified"),
        (2, "refused: source did not verify, unsupported profile, unsafe path, or existing output"),
    ),
    "counterexample predicate": (
        (0, "the exact target failure is absent under the current evaluator (git-bisect good)"),
        (1, "the exact target failure reproduces under the current evaluator (git-bisect bad)"),
        (125, "the capsule or evaluator state is untestable for this revision (git-bisect skip)"),
    ),
    "contract": (
        (2, "no subcommand given (see hotato contract create/verify/inspect/"
            "pack/unpack --help)"),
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
    "trace": (
        (2, "no subcommand given (see hotato trace ingest/attach/export/"
            "latency --help)"),
    ),
    "trace ingest": (
        (0, "voice_trace.jsonl written"),
        (2, "usage error, an unreadable input file, or a source with no "
            "spans; --out is refused unopened without --force when it "
            "already exists"),
    ),
    "trace attach": (
        (0, "the trace was written into the bundle and evidence/"
            "timeline.html was re-rendered"),
        (2, "usage error, a missing/corrupt bundle, an unreadable or "
            "schema-mismatched trace file, or an already-attached trace "
            "without --force"),
    ),
    "trace export": (
        (0, "the attached trace was written back out as OTel-flavored "
            "bridge JSONL"),
        (2, "usage error, no trace attached to the bundle, or an existing "
            "--out without --force"),
    ),
    "trace latency": (
        (0, "the per-stage latency breakdown was printed (a stage measured "
            "on fewer than 5 turns reads INCONCLUSIVE)"),
        (2, "usage error, an unreadable or malformed OTel source, or a trace "
            "with no recognized STT/LLM/TTS or turn spans"),
    ),
    "observe": (
        (2, "no subcommand given (see hotato observe capture/cost/"
            "percentiles/report --help)"),
    ),
    "observe capture": (
        (0, "the child's spans were captured to a local file sink, ingested "
            "into a voice trace, and summarized"),
        (2, "usage error, an existing --out without --force, or the child "
            "wrote no spans to the local OTel file sink"),
    ),
    "observe cost": (
        (0, "per-model token usage was rolled up (USD estimated from a local "
            "table when --prices was given)"),
        (2, "usage error, an unreadable or schema-mismatched voice trace, or "
            "an unreadable/malformed --prices table"),
    ),
    "observe percentiles": (
        (0, "per-hop and end-to-end latency percentiles were computed over "
            "the trace folder"),
        (2, "usage error, a missing folder, or no readable voice traces in "
            "it"),
    ),
    "observe report": (
        (0, "a self-contained observe.html was written"),
        (2, "usage error, a missing folder, no readable voice traces, an "
            "unreadable --prices table, or an existing --out without --force"),
    ),
    "assert": (
        (2, "no subcommand given (see hotato assert init/run --help)"),
    ),
    "assert init": (
        (0, "a starter assertions.yaml was written"),
        (2, "usage error, an unreadable/mismatched --from-trace file, "
            "nothing could be inferred (no tool_call spans with a "
            "renderable name and no --stereo timing), an unscorable "
            "--stereo recording, or an existing --out without --force"),
    ),
    "assert run": (
        (0, "every assertion's deterministic status was PASS or (under the "
            "default --inconclusive-policy report) INCONCLUSIVE"),
        (1, "at least one assertion's deterministic status was FAIL -- or, "
            "under --inconclusive-policy fail, at least one INCONCLUSIVE "
            "(missing required input) result"),
        (2, "under --inconclusive-policy refuse, at least one INCONCLUSIVE "
            "result withheld the verdict (this refusal takes precedence over "
            "a FAIL); OR a usage error / unusable input: neither --assertions "
            "nor --pack given, a malformed --assertions file (including a bad "
            "inconclusive_policy value), an unknown custom metric or a custom "
            "metric plugin that failed to load, raised, returned a malformed "
            "result or answered differently on the same input, an unknown "
            "--pack name, a duplicate "
            "assertion id across the merged --assertions/--pack sources, an "
            "unreadable --transcript/--trace file, an unscorable --stereo "
            "recording, or --transcribe without --stereo (or combined with "
            "--transcript)"),
    ),
    "assert packs": (
        (0, "listed the bundled assertion packs"),
        (2, "a malformed bundled assertion packs manifest (a packaging defect)"),
    ),
    "assert metrics": (
        (0, "listed the custom metrics found (possibly none)"),
        (2, "a --metrics path does not exist, or a plugin failed to import, "
            "declared a malformed metric, or reused a metric name"),
    ),
    "test": (
        (2, "no subcommand given (see hotato test run --help)"),
    ),
    "test new": (
        (0, "a starter simulated-conversation case was written"),
        (2, "usage error, or the target file already exists"),
    ),
    "test from-call": (
        (0, "a simulated-conversation case was written from the call"),
        (2, "usage error, or an unreadable transcript/report with no caller "
            "turns, or the target file already exists"),
    ),
    "test run": (
        (0, "the deterministic lane passed (or, under --inconclusive-policy "
            "report, at most INCONCLUSIVE) AND every success.required condition "
            "held; in simulated-conversation mode (docs/TESTS.md): every case "
            "passed every repeat, or met --min-pass-rate"),
        (1, "a success.required condition failed, a deterministic assertion "
            "FAILed, a rubric FAIL gated under --gate-judge, or -- under "
            "--inconclusive-policy fail -- an INCONCLUSIVE (missing required "
            "input) result gated; in simulated-conversation mode: a case failed "
            "a repeat"),
        (2, "under --inconclusive-policy refuse an INCONCLUSIVE result withheld "
            "the verdict (takes precedence over a FAIL); under --gate-judge a "
            "judge ERROR with no rubric FAIL withheld the verdict (the judge "
            "could not run, distinct from a scored failure's exit 1); OR a "
            "usage error / unusable input: a malformed conversation-test file, "
            "an unknown custom metric or a custom metric plugin that failed to "
            "load, raised, returned a malformed result or answered differently "
            "on the same input, "
            "an unreadable --transcript/--trace/--state file, an unscorable "
            "--audio recording, or html/md without --out and --audio; in "
            "simulated-conversation mode: bad input, an egress refused "
            "without --egress-opt-in / --judge-egress-opt-in, or no usable "
            "judge LLM"),
    ),
    "suite": (
        (2, "no subcommand given (see hotato suite run --help)"),
    ),
    "suite run": (
        (0, "every test in the suite passed under the suite's inconclusive_policy "
            "(and no run was SIMULATOR_INVALID)"),
        (1, "at least one test FAILed (a success.required condition failed, a "
            "deterministic assertion FAILed, or -- under inconclusive_policy fail "
            "-- an INCONCLUSIVE gated), or a run was SIMULATOR_INVALID (a broken "
            "fixture, never an agent PASS/FAIL)"),
        (2, "under inconclusive_policy refuse a scored INCONCLUSIVE withheld the "
            "verdict (takes precedence over a FAIL); OR a usage error / unusable "
            "input: a malformed suite / conversation-test / scenario file, or an "
            "unresolvable test/scenario ref"),
    ),
    "release": (
        (2, "no subcommand given (see hotato release compare --help)"),
    ),
    "release compare": (
        (0, "the two releases were compared (per-dimension deltas + new-failures "
            "/ fixed-since printed; a side with no runs is an empty state, "
            "never an error and never a blended delta score)"),
        (2, "a usage error or an unreadable registry --registry"),
    ),
    "baseline": (
        (2, "no subcommand given (see hotato baseline check --help)"),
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
        (2, "no subcommand given (see hotato record render/verify --help)"),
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
    "rubric": (
        (2, "no subcommand given (see hotato rubric run/calibrate/packs --help)"),
    ),
    "rubric run": (
        (0, "the rubric lane ran; ADVISORY by default, so verdicts never gate "
            "(a rubric FAIL is reported, exit stays 0)"),
        (1, "only with --gate: at least one rubric result is FAIL"),
        (2, "with --gate, a judge ERROR with no rubric FAIL (the judge could "
            "not run -- backend down, or an empty/unparseable response after "
            "the repair retry -- which is never a pass); OR a usage error / "
            "unusable input: a malformed rubrics file (including an unknown "
            "custom metric, or a plugin that failed to load), neither "
            "--rubrics nor --pack, an unknown --pack, a duplicate rubric id, "
            "an unreadable --transcript/--trace/--knowledge, or a refused "
            "off-box judge (hosted or non-local endpoint without "
            "--judge-egress-opt-in)"),
    ),
    "rubric packs": (
        (0, "the bundled judge rubric packs were listed"),
    ),
    "metrics": (
        (0, "the metric catalog was printed"),
        (2, "usage error: an unknown --family, or a --metrics plugin path "
            "that is missing or failed to load"),
    ),
    "metrics speech-quality": (
        (0, "the speech-quality proxy was measured and printed"),
        (2, "usage error / unusable input: a missing, corrupt or non-WAV "
            "file"),
    ),
    "rubric calibrate": (
        (0, "a reproducible agreement + selective-accuracy artifact was "
            "written; with --review-labels, the per-rubric agreement report "
            "was written (a rubric under 10 labels reads INCONCLUSIVE, still "
            "exit 0)"),
        (2, "a usage error / unusable input: a missing --labeled or "
            "--review-labels directory, a malformed or edited label file, or "
            "a refused off-box judge"),
    ),
    "scenario": (
        (2, "no subcommand given (see hotato scenario "
            "init/generate/validate --help)"),
    ),
    "scenario init": (
        (0, "a starter conversation-test.yaml was written"),
        (2, "usage error, or an existing --out without --force"),
    ),
    "scenario generate": (
        (0, "a scenario.v1 suite was generated from the system prompt, "
            "product docs and/or caller transcripts"),
        (2, "usage error / unusable input: none of --prompt / --doc / "
            "--from-calls given, a missing or unreadable input file, a "
            "--from-calls directory with no transcript, a transcript with no "
            "caller turns, --max below 1, or a prompt/doc naming no "
            "capability the extraction rules recognise"),
    ),
    "generate": (
        (0, "a scenario set was written from the agent's prompt, or a replay "
            "case from a failed call"),
        (2, "usage error / unusable input: neither or both of --from-prompt "
            "and --from-call, an unreadable or empty input, --max out of "
            "range, a call with no caller turn, or an --out that already holds "
            "files without --force"),
    ),
    "import": (
        (0, "the vendor's tests were mapped and written (cases, checks, rubrics) "
            "with import-report.json listing every field that did not map"),
        (2, "usage error / unusable input: an unknown vendor, neither or both "
            "of FILE and --api, an unreadable or malformed export, --api with "
            "no key in the vendor's environment variable, an API error, no "
            "tests found, or an --out that already holds files without --force"),
    ),
    "scenario validate": (
        (0, "every conversation-test / scenario.v1 file validated"),
        (2, "at least one file is malformed, or a usage error (no file/dir, or "
            "a directory with no conversation-test files)"),
    ),
    "conversation": (
        (2, "no subcommand given (see hotato conversation verify --help)"),
    ),
    "conversation verify": (
        (0, "every bound artifact re-hashed to its recorded digest"),
        (2, "REFUSED: a tampered (digest-mismatched) or missing child, a "
            "malformed manifest, or a usage error (no such directory/manifest)"),
    ),
    "simulate": (
        (0, "every produced conversation is labelled origin=simulated and "
            "validated as a faithful rendering of its scenario (and, under "
            "--matrix --conversation-test, every scored aggregate passed); "
            "with --chat, every scripted turn was driven and the transcript "
            "was written"),
        (1, "at least one produced simulation was SIMULATOR_INVALID -- a broken "
            "fixture, never an agent PASS/FAIL -- or, under --matrix "
            "--conversation-test, a scored aggregate FAILed (or an INCONCLUSIVE "
            "gated under inconclusive_policy fail)"),
        (2, "under --matrix --conversation-test with inconclusive_policy refuse, "
            "a scored INCONCLUSIVE withheld the verdict; OR a usage error / "
            "unusable input: a malformed or unreadable scenario / "
            "conversation-test file, a non-local --chat URL without "
            "--egress-opt-in (refused before any request), an unreachable "
            "chat agent, or a reply off the --chat POST contract; or, with "
            "--audio, no --out, an engine that is not installed (piper binary "
            "or voice files, the kokoro or augment extra), or a missing "
            "--noise-dir for file noise"),
    ),
    "compare": (
        (0, "compared (measures, does not gate by default)"),
        (1, "with --fail-on-worse, the result is regressed or worse"),
        (2, "usage error, unusable input, or a not-scorable side"),
    ),
    "autopsy": (
        (0, "the recording was analyzed (incidents listed, possibly zero, and "
            "the report written), or the no-argument quick start was printed"),
        (1, "with --fail-on LEVEL, an incident at or above that level "
            "(critical, or warning) was found"),
        (2, "usage error or unusable input (an unreadable file, a bad "
            "--cost-config, a FLAC/Ogg/Opus/mp3/m4a with no ffmpeg on PATH, or a "
            "two-channel recording the input-health gate refuses -- "
            "identical channels or a silent channel, the same gate, reason "
            "and next step hotato check --trust-only applies), or, on a FOLDER with "
            "--fail-on, any file that could not be analysed (named on "
            "stderr), even when the others are clean"),
    ),
    "scan": (
        (0, "scanned: one recording's candidate moments were listed (with or "
            "without candidates; the count is reported), or a directory's "
            "folder health report was written (refused files listed with "
            "their reasons, never scored)"),
        (1, "folder mode with --against and --fail-on-worse: at least one "
            "call is worse than in the earlier run"),
        (2, "usage error, unreadable input (--stereo mode), a directory "
            "with no call recordings, or an unusable --against (not a scan "
            "envelope or folder, or no call matches by file name)"),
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
    "ingest": (
        (0, "ran (candidates reported, possibly zero; never a pass/fail)"),
        (2, "parse / fetch / IO error, or not-scorable input"),
    ),
    "analyze": (
        (0, "ran (candidate moments listed across the folder, possibly zero; "
            "never a pass/fail and never a verdict)"),
        (2, "usage error (not a folder) or an IO error reading the folder"),
    ),
    "patch": (
        (0, "patch produced (a config merge-patch/curl or source edit for a "
            "config-fixable plan, or the vendor-neutral engagement-control "
            "pointer for the both-axes case -- both are valid outputs; hotato "
            "never applies the change)"),
        (2, "the input is not a hotato fix plan, or is unreadable"),
    ),
    "verify": (
        (0, "verified: the before/after rollup was produced (a low-n claim is "
            "refused but still exits 0; the per-fixture facts hold)"),
        (1, "a gate you opted into failed: with --fail-on-regression a fixture "
            "regressed or got worse, or with --policy a guardrail was violated "
            "or a target.improve criterion was not met"),
        (2, "usage error, unreadable input, an invalid --policy file, or no "
            "fixtures pair between the two sides"),
    ),
    "apply": (
        (0, "the staging clone was rendered (a dry run by default: prints the "
            "clone it WOULD create and the patch it WOULD apply, creating "
            "nothing and touching no network; with --yes and credentials it "
            "created a NEW staging assistant and applied the patch to that "
            "clone -- the source is never mutated)"),
        (2, "usage error: no --clone (production apply is not supported), no "
            "--name, no opposite-risk battery (both a yield and a hold "
            "fixture), a stack with no assistant to clone, a patch that "
            "produced no config change, or unreadable input"),
        (3, "principled refusal: the plan is the both-axes threshold funnel, so "
            "no single-threshold patch is applied by design (the exact "
            "engagement-control recommendation is printed). The refusal is the "
            "feature; this distinct code lets a script tell it apart from a "
            "usage error"),
    ),
    "fix": (
        (2, "no subcommand given (see hotato fix trial --help)"),
    ),
    "fix trial": (
        (0, "IMPROVED: the verify claim is supported, at least one "
            "previously-failing fixture now passes, and nothing regressed "
            "(no fixture, no contract, no --policy criterion)"),
        (1, "fail-closed: REGRESSED (a fixture, a contract, or --policy "
            "regressed) or INCONCLUSIVE (too few previously-failing "
            "fixtures, or none now pass) -- inconclusive is not a pass and "
            "exits the same non-zero code as a regression"),
        (2, "usage error or unusable input: the same gates hotato apply "
            "enforces (no --name, no opposite-risk battery, a stack with no "
            "clone target, a patch with no concrete change) or hotato "
            "verify/contract verify already enforce (no fixtures pair, an "
            "invalid --policy, a --contracts dir with no contracts, "
            "unreadable input)"),
        (3, "principled refusal: the patch is the both-axes threshold "
            "funnel, so no trial is run and no single-threshold patch is "
            "endorsed by design (the exact engagement-control "
            "recommendation is printed). The refusal is the feature; this "
            "distinct code, shared with hotato apply, lets a script tell it "
            "apart from a usage error"),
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
        (2, "no subcommand given (see hotato candidate hash/verify --help)"),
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
    "loop": (
        (0, "advanced the loop and persisted state (or re-reported where it "
            "left off)"),
        (2, "usage error: no folder on the first run, an unreadable state file, "
            "or a path that is not a folder"),
    ),
    "investigate": (
        (0, "the recording is candidate-eligible: trust + scan ran and "
            "candidates (if any) were persisted; a real yield/hold VERDICT "
            "may still be refused (K6) -- see verdict_status"),
        (2, "usage error (neither SOURCE nor --stack/--call-id, both given, "
            "a bad channel/--min-gap flag, a missing credential, or an "
            "unreadable state file), or the recording is NOT SCORABLE at all"),
    ),
    "investigate label": (
        (0, "a signed, CI-ready contract was written from this candidate"),
        (2, "usage error (a bad --expect, a bad candidate ref, an unresolved "
            "source recording, or an existing contract without --force), or "
            "the candidate turned out not scorable"),
    ),
    "describe": (
        (0, "manifest printed"),
    ),
    "card": (
        (0, "the SVG card was rendered (written to --out, or to stdout)"),
        (2, "usage error, unreadable input, a bad candidate ref, or an input "
            "that is not a fix plan / verify result / contract / test-run "
            "result / sweep candidate"),
    ),
    "badge": (
        (0, "the badge JSON was written and the README snippet printed (a "
            "failing result still exits 0: the badge shows it red)"),
        (2, "usage error, an unreadable or unrecognised result file, or no "
            "raw URL (not a GitHub remote; pass --url)"),
    ),
    "start": (
        (0, "the guided first run completed (--demo, or --stereo on your own "
            "recording)"),
        (2, "usage error: no mode given, or --dir is not a directory"),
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
    "init webhook": (
        (0, "scaffolded the webhook worker project to --out"),
        (2, "usage error (unknown --stack / --target), or a destination file "
            "already exists without --force"),
    ),
    "init starter": (
        (0, "scaffolded the starter kit (CI gate, hotato.yaml, fixtures/, "
            "contracts/, reports/) to --out"),
        (2, "usage error (unknown --stack), or a destination file already "
            "exists without --force"),
    ),
    "init ci": (
        (0, "wrote the turn-taking gate config for --system to --out"),
        (2, "usage error (unknown --system), or the destination file already "
            "exists without --force"),
    ),
    "issue": (
        (2, "no subcommand given (see hotato issue create --help)"),
    ),
    "issue create": (
        (0, "rendered the issue (a dry run by default: prints the body and the "
            "exact gh command, creating nothing; with --yes it created the "
            "issue through gh)"),
        (2, "usage error: no --repo, a file that is not a sweep/analyze "
            "result, no candidate moments to file, or gh failed or was not "
            "found"),
    ),
    "pr": (
        (2, "no subcommand given (see hotato pr create --help or hotato pr "
            "comment --help)"),
    ),
    "pr comment": (
        (0, "rendered the pull-request comment Markdown (to --out, or to "
            "stdout); the verdict it reports never changes this exit code"),
        (2, "usage error: an unreadable RESULT, or one that is not a suite "
            "run, test run, or contract verification result"),
    ),
    "pr create": (
        (0, "rendered the pull request (a dry run by default: prints the body "
            "and the exact git and gh commands, changing nothing; with --yes it "
            "cut a feature branch, committed the fixtures, pushed, and opened "
            "the PR through gh)"),
        (2, "usage error: no --repo, no --fixtures, no --title, a fixtures "
            "directory with no scenarios to add, or git/gh failed or was not "
            "found"),
    ),
    "fleet": (
        (2, "no subcommand given (see hotato fleet --help)"),
    ),
    "fleet init": (
        (0, "the workspace was created/ensured under --home"),
        (2, "usage error or an unwritable --home"),
    ),
    "fleet agent": (
        (2, "no subcommand given (see hotato fleet agent add/list --help)"),
    ),
    "fleet agent add": (
        (0, "the agent was registered in the workspace"),
        (2, "usage error or an unwritable --home"),
    ),
    "fleet agent list": (
        (0, "listed the registered agents (possibly none)"),
        (2, "usage error or an unreadable --home"),
    ),
    "fleet ingest": (
        (0, "the recording was registered (or deduped on a replayed pull)"),
        (2, "usage error, unreadable audio, or an unwritable --home"),
    ),
    "fleet discover": (
        (0, "scanned the recording (candidate moments listed, possibly zero; "
            "never a verdict and never an auto-label)"),
        (2, "not-scorable input (the trust recommendation is printed), a "
            "usage error, or unreadable audio"),
    ),
    "fleet review": (
        (0, "listed candidates awaiting a human label (possibly none)"),
        (2, "usage error or an unreadable --home"),
    ),
    "fleet label": (
        (0, "recorded the human label on the candidate"),
        (2, "usage error, an invalid decision, or an unreadable --home"),
    ),
    "fleet status": (
        (0, "printed the workspace counts and job-queue stats"),
        (2, "usage error or an unreadable --home"),
    ),
    "fleet benchmark": (
        (0, "the private per-agent benchmark was produced"),
        (2, "usage error or an unwritable --home"),
    ),
    "fleet experiment": (
        (2, "no subcommand given (see hotato fleet experiment run --help)"),
    ),
    "fleet experiment create": (
        (0, "the trial manifest was precommitted from the battery (its fixture "
            "universe is now pinned before any capture)"),
        (2, "usage error or unreadable battery/policy input"),
    ),
    "fleet experiment propose": (
        (0, "a bounded variant set was generated and persisted"),
        (2, "usage error or no catalogue entry for the stack/intent"),
    ),
    "fleet experiment approve": (
        (0, "the human approval was recorded (no deployment is performed)"),
        (1, "approval rejected: the trial's verdict is refused or its evidence "
            "tier is 0/none (no green paired proof to deploy)"),
        (2, "usage error or unknown trial"),
    ),
    "fleet run": (
        (0, "recordings were ingested + discovered and candidates reclustered"),
        (2, "usage error or unreadable recording input"),
    ),
    "fleet contract": (
        (2, "no subcommand given (see hotato fleet contract create --help)"),
    ),
    "fleet contract create": (
        (0, "a failure contract was minted from the candidate and registered"),
        (2, "usage error, unknown candidate, or a not-scorable recording"),
    ),
    "fleet retention": (
        (0, "a retention/consent policy was attached to the recording"),
        (2, "usage error or unknown recording"),
    ),
    "fleet delete": (
        (0, "the recording audio was deleted and a receipt recorded"),
        (1, "deletion was blocked by a legal hold"),
        (2, "usage error or unknown recording"),
    ),
    "fleet redact": (
        (0, "a derived redacted copy was written and registered"),
        (2, "usage error or unknown recording"),
    ),
    "synth": (
        (0, "synthetic-derived perturbations were written as a separate axis"),
        (2, "usage error or unreadable source audio"),
    ),
    "battery": (
        (2, "no subcommand given (see hotato battery robustness --help)"),
    ),
    "battery robustness": (
        (0, "the degradation ladder rendered and scored; the stability table "
            "was emitted (movement is reported, never gated)"),
        (2, "usage error, unreadable source audio, or a baseline recording "
            "that is not scorable"),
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
    "fleet experiment run": (
        (0, "the before/after battery improved under the pinned manifest "
            "(recommendation recorded; never auto-deployed)"),
        (1, "inconclusive or refused: no green paired proof, so nothing is "
            "recommended for deployment"),
        (2, "usage error or unreadable battery/before/after/policy input"),
    ),
    "fleet canary": (
        (2, "recommendation-only: live canary routing is not enabled in this "
            "release"),
    ),
    "fleet canary start": (
        (2, "recommendation-only: live canary routing is not enabled in this "
            "release"),
    ),
    "fleet canary rollback": (
        (2, "recommendation-only: live canary routing is not enabled in this "
            "release"),
    ),
    "fleet export": (
        (0, "wrote (or printed) the status + agents/trials manifest"),
        (2, "usage error or an unwritable --out"),
    ),
    "fleet trend": (
        (0, "wrote the self-contained trend dashboard (possibly zero agents "
            "or zero history: empty states, never a crash)"),
        (2, "usage error or an unwritable --out"),
    ),
    "telephony": (
        (2, "no subcommand given (see hotato telephony --help)"),
    ),
    "telephony capabilities": (
        (0, "reported the selected lifecycle controller's declared capabilities"),
        (2, "usage error or an unavailable provider configuration"),
    ),
    "telephony create": (
        (0, "the provider accepted the call; with --wait, it reached a successful terminal state"),
        (1, "with --wait, the call reached a failed terminal state"),
        (2, "usage, credential, provider, export, or timeout error"),
    ),
    "telephony status": (
        (0, "the call is pending or in a successful terminal state"),
        (1, "the call is in a failed terminal state"),
        (2, "usage, credential, provider, or lookup error"),
    ),
    "telephony cancel": (
        (0, "the selected lifecycle controller accepted cancellation"),
        (2, "usage, credential, provider, or capability error"),
    ),
    "telephony export": (
        (0, "wrote a redacted lifecycle receipt; no media-delivery claim is implied"),
        (2, "usage, credential, provider, lookup, or output error"),
    ),
    "caller": (
        (2, "no subcommand given (see hotato caller run/verify --help)"),
    ),
    "caller run": (
        (0, "the verified caller package passed its declared completion criteria"),
        (1, "the verified caller package failed its declared completion criteria"),
        (2, "the plan, transport, model, speech engine, or package verification was unusable"),
    ),
    "caller verify": (
        (0, "the caller package reproduced and every bound artifact matched"),
        (2, "the package was malformed, incomplete, or failed independent verification"),
    ),
    "load": (
        (2, "no workload family given (see hotato load telephony/caller --help)"),
    ),
    "load telephony": (
        (2, "no subcommand given (see hotato load telephony run/verify --help)"),
    ),
    "load telephony run": (
        (0, "the independently verified workload passed every declared SLO"),
        (1, "the independently verified workload failed at least one declared SLO"),
        (2, "execution was inconclusive, refused, errored, or failed package verification"),
    ),
    "load telephony verify": (
        (0, "the workload package reproduced and every bound artifact matched"),
        (2, "the package was malformed, incomplete, or failed independent verification"),
    ),
    "load caller": (
        (2, "no subcommand given (see hotato load caller run/verify --help)"),
    ),
    "load caller run": (
        (0, "the independently verified caller workload passed every declared SLO"),
        (1, "the independently verified caller workload failed at least one declared SLO"),
        (2, "execution was inconclusive, refused, errored, or failed package verification"),
    ),
    "load caller verify": (
        (0, "the caller-load package reproduced and every bound artifact matched"),
        (2, "the package was malformed, incomplete, or failed independent verification"),
    ),
    "monitor": (
        (2, "no subcommand given (see hotato monitor --help)"),
    ),
    "monitor run": (
        (0, "ran the requested cycle(s) (--once), or was stopped by the operator"),
        (2, "usage error: a bad rules file, interval or window, a rule naming a "
            "channel with no destination, missing credentials or --sessions "
            "folder, a mono-only stack without --allow-mono, or an unusable "
            "store"),
    ),
    "monitor test-alert": (
        (0, "every test alert was delivered to every channel the rules name"),
        (1, "at least one test alert was not delivered"),
        (2, "the rules file was unusable or a rule names a channel with no destination"),
    ),
    "monitor pin": (
        (0, "pinned: the monitored call's incident became a portable .hotato "
            "contract bundle"),
        (2, "refused with the reason and no artifact: an unknown call, or any "
            "refusal hotato pin makes (mono recording, no critical incident, "
            "changed source)"),
    ),
    "monitor promote": (
        (0, "every cluster of failing calls is pinned (now or by an earlier "
            "run), or --dry-run listed what would be pinned, or there was "
            "nothing to promote"),
        (1, "at least one cluster could not be pinned: every call in it was "
            "refused (the reasons are listed)"),
        (2, "usage error: not a monitor store, a malformed --since window, or "
            "an unreadable promote index"),
    ),
    "monitor trends": (
        (0, "printed the per-day trends and drift status"),
        (2, "usage error: not a monitor store, or a malformed --days / --end"),
    ),
    "monitor alerts": (
        (0, "printed the stored alert transitions"),
        (2, "usage error: not a monitor store, or a malformed --limit / --state"),
    ),
    "production": (
        (2, "no subcommand given (see hotato production --help)"),
    ),
    "production serve": (
        (0, "the loopback evidence gateway ran and shut down cleanly"),
        (2, "usage, authentication, database, policy, or gateway error"),
    ),
    "production ingest": (
        (0, "the validated event or OTLP batch committed to the local evidence store"),
        (2, "the input, authority, database, or event contract was unusable"),
    ),
    "production status": (
        (0, "returned the persisted session manifest"),
        (2, "the session was unknown or the database was unusable"),
    ),
    "production finalize": (
        (0, "finalized every eligible quiescent session without collapsing missing evidence"),
        (2, "the evidence-lane, timing, or database configuration was unusable"),
    ),
    "production maintain": (
        (0, "completed one bounded finalization, alert, and retention pass"),
        (2, "the policy or database was unusable"),
    ),
    "production alerts": (
        (0, "evaluated the fixed alert rules and persisted any transitions"),
        (2, "the rules or database were unusable"),
    ),
    "production export-regression": (
        (0, "wrote an offline-verifiable regression candidate"),
        (2, "the session, evidence, database, or output path was unusable"),
    ),
    "production verify-regression": (
        (0, "the regression candidate reproduced and every bound artifact matched"),
        (2, "the candidate was malformed, incomplete, or failed independent verification"),
    ),
    "production audit": (
        (0, "the complete audit chain and local head/count checkpoint verified"),
        (2, "the chain, checkpoint, or database failed verification"),
    ),
    "production delete": (
        (0, "deleted the selected session payloads and wrote a deletion receipt"),
        (2, "the session was unknown or the database operation failed"),
    ),
}

# `check` and `autopsy` are one command under two spellings, so the exit-code
# table, the help epilog and `hotato describe` report them identically.
_EXIT_CODES["check"] = _EXIT_CODES["autopsy"]
# the test subcommands that took over a retired command carry its exit codes
for _new, _old in (("test packs", "assert packs"), ("test verify", "conversation verify"),
                   ("test validate", "scenario validate"), ("test generate", "scenario generate"),
                   ("test calibrate", "rubric calibrate")):
    _EXIT_CODES[_new] = _EXIT_CODES[_old]
from .cloud_cli import EXIT_CODES as _CLOUD_EXIT_CODES  # noqa: E402

_EXIT_CODES.update(_CLOUD_EXIT_CODES)
from .localui import EXIT_CODES as _UI_EXIT_CODES  # noqa: E402

_EXIT_CODES.update(_UI_EXIT_CODES)
# hotato ui is the stdlib workspace viewer: it exits as `serve` does
_EXIT_CODES["ui"] = _EXIT_CODES["serve"]

from .optimize.cli import EXIT_CODES as _OPTIMIZE_EXIT_CODES  # noqa: E402

_EXIT_CODES.update(_OPTIMIZE_EXIT_CODES)
from .leaderboard.__main__ import EXIT_CODES as _LEADERBOARD_EXIT_CODES  # noqa: E402

_EXIT_CODES.update(_LEADERBOARD_EXIT_CODES)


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


def _emit(env: dict, fmt: str) -> None:
    if fmt == "json":
        print(_errors.safe_json_dumps(env, indent=2))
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
            continue
        mark = "PASS" if v["passed"] else "FAIL"
        tty = v["seconds_to_yield"]
        tty_s = "n/a" if tty is None else f"{tty:.2f}s"
        tov = v["talk_over_sec"]
        tov_s = "n/a" if tov is None else f"{tov:.2f}s"
        print(
            f"  [{mark}] {e['event_id']}: did_yield={v['did_yield']} "
            f"seconds_to_yield={tty_s} talk_over={tov_s}"
        )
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
        print("  note: no single sensitivity threshold satisfies this battery; "
              "see funnel pointer in --format json.")
    if env.get("transcript"):
        _print_transcript_panel(env["transcript"])
    # The envelope exit_code is schema-frozen to 0|1 and reflects scorable
    # failures only. When the process-level code differs (a run -- single or
    # battery -- whose every event is not scorable maps to the CLI's exit-2
    # unusable-input convention), printing the envelope code would mislead;
    # print the code the process actually returns instead. Runs with at least
    # one scorable event keep the exact `exit_code=` line.
    pec = process_exit_code(env)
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
        env = run_suite(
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
            mono=getattr(args, "mono", None),
            caller_channel=args.caller_channel,
            agent_channel=args.agent_channel,
            channel_map_confirmed=getattr(args, "confirm_channels", False),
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
    _emit(env, args.format)
    if args.no_fail:
        return 0
    return process_exit_code(env)


def _cmd_capture(args) -> int:
    return _capture.run_capture(
        args.stack,
        demo=args.demo,
        stereo=args.stereo,
        caller=args.caller,
        agent=args.agent,
        onset=args.onset,
        expect=args.expect,
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
        call_id=args.call_id,
        api_key=args.api_key,
        recording_sid=args.recording_sid,
        account_sid=args.account_sid,
        auth_token=args.auth_token,
        allow_mono=args.allow_mono,
        out=args.out,
        fmt=args.format,
    )


def _cmd_setup(args) -> int:
    return _capture.run_setup(args.stack)


def _cmd_drive(args) -> int:
    from . import drivecmd as _drivecmd

    result = _drivecmd.run_drive(
        args.input,
        stack=args.stack,
        expect=args.expect,
        max_talk_over_sec=args.max_talk_over,
        max_time_to_yield_sec=args.max_time_to_yield,
        scenario_path=args.scenario,
        assistant=args.assistant,
        api_key=args.api_key,
        account_sid=args.account_sid,
        auth_token=args.auth_token,
        to_number=args.to_number,
        from_number=args.from_number,
        phone_number_id=args.phone_number_id,
        customer_number=args.customer_number,
        base_url=args.base_url,
        poll_interval=args.poll_interval,
        max_wait=args.max_wait,
        out_path=args.out,
        yes=args.yes,
        contracts_out_dir=args.contracts_out,
        connection_id=args.connection_id,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(_drivecmd.drive_result_json(result), indent=2))
    else:
        print(_drivecmd.render_drive_text(result))
    return result["exit_code"]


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


def _cmd_pull(args) -> int:
    return _capture.run_pull(
        args.stack,
        ids=args.call_id or None,
        since=args.since,
        limit=args.limit,
        out=args.out,
        allow_mono=args.allow_mono,
        score=args.score,
        api_key=args.api_key,
        account_sid=args.account_sid,
        auth_token=args.auth_token,
        model_id=args.model_id,
        agent_id=args.agent_id,
        base_url=args.base_url,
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
        env = _report.write_report(
            out,
            fmt=args.format,
            embed_audio=args.embed_audio,
            base=base,
            base_label=base_label,
            trace=trace,
            stereo=args.stereo,
            caller=args.caller,
            agent=args.agent,
            caller_channel=args.caller_channel,
            agent_channel=args.agent_channel,
            onset_sec=args.onset,
            expect=args.expect,
            stack=args.stack,
            max_talk_over_sec=args.max_talk_over,
            max_time_to_yield_sec=args.max_time_to_yield,
        )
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
    if args.no_fail:
        return 0
    return process_exit_code(env)


def _emit_team_text(agg: dict, dirpath: str) -> None:
    pr = agg["pass_rate"]
    latest = agg["pass_rate_over_time"][-1]
    print(f"hotato team: {agg['runs']} runs from {dirpath} "
          f"(ordered by {agg['ordered_by']})")
    print(f"  events: {agg['events_total']} total")
    if pr["latest"] is not None:
        print(f"  pass rate: latest {latest['passed']} of {latest['events']} "
              f"({pr['latest']:.2f}), mean {pr['mean']:.2f}")
        print(f"  trend: {pr['first']:.2f} to {pr['latest']:.2f} "
              f"({pr['direction']}) across {agg['runs']} runs")
    for name, key in (("talk-over", "talk_over_sec"),
                      ("time to yield", "seconds_to_yield")):
        d = agg[key]
        if d:
            print(f"  {name}: mean {d['mean']:.2f}s median {d['median']:.2f}s "
                  f"p90 {d['p90']:.2f}s (n={d['n']})")
        else:
            print(f"  {name}: no measurements")
    d = agg["response_gap_sec"]
    if d:
        print(f"  response gap: mean {d['mean']:.2f}s median {d['median']:.2f}s "
              f"p90 {d['p90']:.2f}s p95 {d['p95']:.2f}s (n={d['n']})")
    else:
        print("  response gap: no measurements")
    lp = agg["latency_percentiles"]
    print("  fleet percentiles (nearest-rank, pooled across all runs; "
          "null measurements excluded, never counted as 0):")
    for name, key in (("response gap", "response_gap_sec"),
                      ("time to yield", "seconds_to_yield"),
                      ("talk-over", "talk_over_sec")):
        p = lp[key]
        if p["n"]:
            print(f"    {name}: p50 {p['p50']:.2f}s p90 {p['p90']:.2f}s "
                  f"p99 {p['p99']:.2f}s (n={p['n']}, "
                  f"{p['excluded_null']} null excluded)")
        else:
            print(f"    {name}: no measurements "
                  f"({p['excluded_null']} null excluded)")
    sla = agg["latency_sla"]
    if sla["bound_sec"] is not None:
        observed = (f'{sla["observed_p95_sec"]:.2f}s'
                    if sla["observed_p95_sec"] is not None else "no measurements")
        verdict = "pass" if sla["passed"] else "fail"
        print(f"  latency SLA: p95 response gap {observed} vs bound "
              f"{sla['bound_sec']:.2f}s ({verdict})")
    mc = agg["most_common_failure_class"]
    if mc:
        print(f"  most common failure class: {mc['fix_class']} "
              f"({mc['count']} of {mc['of_failures']} failures)")
    else:
        print("  most common failure class: no failures")
    if agg["skipped"]:
        skipped = ", ".join(s["file"] for s in agg["skipped"])
        print(f"  skipped (not run envelopes): {skipped}")


def _cmd_team(args) -> int:
    from . import aggregate as _aggregate

    loaded = _aggregate.load_run_dir(args.dir, order=args.order)
    runs = loaded["runs"]
    skipped = loaded["skipped"]
    if len(runs) < 2:
        # Not enough runs to show a trend, exit 0 (we never pad one). This path
        # must STILL honor --format json (an agent piping this into json.load
        # would otherwise crash on a plain sentence) and STILL surface WHY each
        # file was rejected (load_run_dir already recorded file+reason), so the
        # user can see why 0 of N files were recognized as run envelopes.
        msg = (
            f"team mode needs at least 2 run envelopes to aggregate; found "
            f"{len(runs)} in {args.dir}. Save runs with: "
            "hotato run --suite barge-in --format json > runs/001.json"
        )
        if args.format == "json":
            print(_errors.safe_json_dumps({
                "tool": "hotato",
                "kind": "team",
                "runs_found": len(runs),
                "message": msg,
                "skipped": skipped,
            }, indent=2))
        else:
            print(msg)
            if skipped:
                print(f"  {len(skipped)} file(s) not recognized as run "
                      "envelopes:")
                for s in skipped:
                    print(f"    {s['file']}: {s['why']}")
        return 0
    agg = _aggregate.aggregate_runs(runs, order=args.order,
                                    skipped=loaded["skipped"],
                                    max_response_gap_sec=args.max_response_gap)
    if args.out:
        _atomic_write_json(args.out, agg)
        print(f"wrote aggregate envelope to {args.out}", file=sys.stderr)
    if args.html:
        _atomic_write_text(args.html, _aggregate.build_team_page_html(agg))
        print(f"wrote self-contained HTML team page to {args.html}",
              file=sys.stderr)
    if args.format == "json":
        print(_errors.safe_json_dumps(agg, indent=2))
    else:
        _emit_team_text(agg, args.dir)
    if args.no_fail:
        return 0
    return agg["exit_code"]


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
    res = _export.run_export(
        out_dir=args.out,
        stereo=args.stereo,
        caller=args.caller,
        agent=args.agent,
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
        verdict = "pass" if sla["passed"] else "fail"
        print(f"latency SLA: p95 response gap {observed} vs bound "
              f"{sla['bound_sec']:.2f}s ({verdict})", file=sys.stderr)
    if args.no_fail:
        return 0
    if sla["passed"] is False:
        return 1
    return process_exit_code(res["env"])


def _cmd_benchmark(args) -> int:
    from . import stackbench as _stackbench

    if not args.stack or not args.recordings:
        raise ValueError(
            "hotato benchmark scores YOUR captured recordings against a fixed "
            "scenario set: provide --stack and --recordings DIR (one dual-channel "
            "recording per scenario, named <scenario-id>.wav). To compare saved "
            "results: hotato benchmark compare A.json B.json"
        )
    result = _stackbench.run_stackbench(
        stack=args.stack,
        recordings_dir=args.recordings,
        scenarios_dir=args.scenarios,
        suffix=args.suffix,
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
    )
    sc = result["scenarios"]
    print(
        f"scored {sc['captured']} of {sc['total']} scenarios from "
        f"{args.recordings} (stack={result['stack']})",
        file=sys.stderr,
    )
    if sc["not_captured"]:
        # Stated plainly; these were never scored and never count as failures.
        print(
            "not captured (no matching recording; not scored, not failed): "
            + ", ".join(sc["not_captured"]),
            file=sys.stderr,
        )
    if args.out:
        _atomic_write_json(args.out, result)
        print(f"wrote stack benchmark result to {args.out}", file=sys.stderr)
    else:
        print(_errors.safe_json_dumps(result, indent=2))
    if args.fail_on_regression and result["summary"]["regression"]:
        return 1
    return 0


def _cmd_benchmark_compare(args) -> int:
    from . import stackbench as _stackbench

    if len(args.results) < 2:
        raise ValueError(
            "compare needs at least two benchmark result files: "
            "hotato benchmark compare A.json B.json"
        )
    loaded = [(p, _stackbench.load_result(p)) for p in args.results]
    cmp_env = _stackbench.compare_results(loaded)
    if args.format == "json":
        text = _errors.safe_json_dumps(cmp_env, indent=2)
    else:
        text = _stackbench.render_comparison_md(cmp_env)
    if args.out:
        _atomic_write_text(args.out, text if text.endswith("\n") else text + "\n")
        print(
            f"wrote comparison ({len(cmp_env['compared'])} shared scenarios, "
            f"{len(cmp_env['skipped'])} skipped) to {args.out}",
            file=sys.stderr,
        )
    else:
        print(text)
    return 0


def _cmd_bench_run(args) -> int:
    from . import bench as _bench

    result = _bench.run_bench(args.suite, suites_dir=args.suites_dir)
    if args.out:
        _atomic_write_json(args.out, result)
        print(f"wrote bench result to {args.out}", file=sys.stderr)
    else:
        print(_errors.safe_json_dumps(result, indent=2))
    print(_bench.render_run_summary(result), file=sys.stderr)
    return 0


def _cmd_bench_verify(args) -> int:
    from . import bench as _bench

    result = _bench.load_result(args.result)
    verdict = _bench.verify_bench(result, suites_dir=args.suites_dir)
    print(_bench.render_verify_text(verdict))
    return 0 if verdict["verified"] else 1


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


def _cmd_doctor(args) -> int:
    from . import report as _report

    # The 5-minute path in one command: score a recording if given, else run the
    # bundled self-test; render the HTML report; open it best-effort. A pure
    # convenience wrapper over the existing scorer + report -- nothing new claimed.
    has_recording = bool(args.stereo or (args.caller and args.agent))
    # cwd, not the system temp dir: a snap-confined default browser cannot read
    # a file:// URL under /tmp, so a temp-dir report opens to "file not found".
    out = args.out or "hotato-report.html"

    if has_recording:
        # A real recording gets its audio embedded: the report is the shareable
        # artifact, and hearing the exact scored call next to its timeline is
        # the point. The self-test below stays unembedded (synthetic fixtures,
        # smaller page).
        html_str, env = _report.build_report_html(
            stereo=args.stereo,
            caller=args.caller,
            agent=args.agent,
            caller_channel=args.caller_channel,
            agent_channel=args.agent_channel,
            onset_sec=args.onset,
            expect=args.expect,
            stack=args.stack,
            embed_audio=True,
        )
    else:
        # No recording (or explicit --demo): fall back to the bundled self-test.
        html_str, env = _report.build_report_html(suite=SUITE_ID, stack=args.stack)
        print(_SELF_TEST_NOTE, file=sys.stderr)

    _atomic_write_text(out, html_str)

    fmt = getattr(args, "format", "text")
    if fmt == "json":
        # Mirrors `demo --format json`: stdout stays the pure machine
        # envelope, every human-readable line (including the report path)
        # goes to stderr, so an agent parsing stdout never has to skip lines.
        _emit(env, "json")
        print(f"report: {out}", file=sys.stderr)
    else:
        _emit(env, "text")
        print(f"\nreport: {out}")

    if args.no_open:
        msg = (f"open it in your browser to see the per-event timelines: "
               f"{os.path.abspath(out)}")
        print(msg, file=sys.stderr if fmt == "json" else sys.stdout)
    else:
        # Same routing as --no-open: in json mode the headless fallback hint
        # goes to stderr, so stdout stays exactly one JSON document.
        _try_open(out, hint_file=sys.stderr if fmt == "json" else None)

    if args.no_fail:
        return 0
    return process_exit_code(env)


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
            "hotato diagnose needs a RESULT.json envelope (hotato run --format "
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


def _cmd_inspect(args) -> int:
    from . import inspectcfg as _inspectcfg

    result = _inspectcfg.run_inspect(
        stack=args.stack,
        assistant_id=args.assistant_id,
        agent_id=args.agent_id,
        config=args.config,
        api_key=args.api_key,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_inspectcfg.render_text(result))
    return 0


def _cmd_plan(args) -> int:
    from . import diagnose as _diagnose
    from . import fixplan as _fixplan
    from . import inspectcfg as _inspectcfg

    # The result JSON arrives either as the positional argument
    # (hotato plan result.json) or as --run result.json; exactly one.
    if args.result_json and args.run and args.result_json != args.run:
        raise ValueError(
            "two different result files were given (positional "
            f"{args.result_json!r} and --run {args.run!r}); pass one"
        )
    run_path = args.run or args.result_json
    if not run_path:
        raise ValueError(
            "provide the finished run to plan from: hotato plan result.json "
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


def _cmd_patch(args) -> int:
    from . import patch as _patch

    # A fix plan JSON (hotato.fixplan.v1), not a run envelope. A missing file
    # (FileNotFoundError), malformed JSON (ValueError), or a non-plan document
    # (ValueError from build_patch) all surface as the clean exit-2 usage error.
    with _open_regular(args.fixplan, "r", encoding="utf-8") as fh:
        plan = json.load(fh)
    result = _patch.build_patch(plan, source=args.fixplan)
    if args.out:
        _atomic_write_json(args.out, result)
        print(f"wrote patch artifact to {args.out}", file=sys.stderr)
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_patch.render_text(result))
    return 0


def _cmd_apply(args) -> int:
    from . import apply as _apply

    # Load the patch artifact (a hotato patch JSON). A missing file
    # (FileNotFoundError), malformed JSON (ValueError), or a non-patch document
    # (ValueError from build_apply) all surface as the clean exit-2 usage error.
    with _open_regular(args.patch_json, "r", encoding="utf-8") as fh:
        patch = json.load(fh)
    # Best-effort read of the referenced plan (offline; the patch is
    # self-describing, so a moved/absent plan is not an error).
    plan = _apply.load_referenced_plan(patch, args.patch_json)

    result = _apply.build_apply(
        patch,
        name=args.name,
        clone=args.clone,
        battery_dir=args.battery,
        patch_source=args.patch_json,
        plan=plan,
    )

    # REFUSAL-FIRST: the both-axes threshold funnel. Print the exact canon
    # refusal and exit with the documented, distinct refusal code (the refusal
    # is the feature). No network, no clone, nothing created.
    if result.get("refused"):
        if args.format == "json":
            print(_errors.safe_json_dumps(result, indent=2))
        else:
            print(_apply.render_refusal_text(result))
        return _apply.REFUSAL_EXIT_CODE

    if not args.yes:
        # DEFAULT = dry run: print exactly the clone it WOULD create and the
        # patch it WOULD apply, creating nothing. No network on this path.
        if args.format == "json":
            print(_errors.safe_json_dumps(result, indent=2))
        else:
            print(_apply.render_text(result))
        return 0

    # --yes: the one place this reaches the network. create_clone is the ONLY
    # networked function; it reads the source (GET), applies the patch to a
    # COPY, and creates a NEW staging assistant (POST), never mutating the
    # source. Credentials resolve flag > connections.json > env.
    creds = _capture.resolve_creds(args.stack or result["stack"],
                                   {"api_key": args.api_key})
    clone = result["clone"]
    outcome = _apply.create_clone(
        stack=result["stack"],
        source_id=clone["based_on_source_id"],
        name=clone["name"],
        merge_patch=clone["merge_patch"],
        api_key=creds["api_key"],
    )
    result["created"] = True
    result["dry_run"] = False
    result["applies_change"] = True
    result["clone_id"] = outcome["clone_id"]
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_apply.render_text(result))
    return 0


def _cmd_verify(args) -> int:
    from . import verify as _verify

    result = _verify.verify_sides(args.before, args.after, min_n=args.min_n)
    # Optional hotato.verify.yaml policy: gate the run on declared success
    # criteria (target.improve) AND hard guardrails (max_new_false_yields /
    # max_not_scorable / require_hold|yield_fixture). Loaded and evaluated here,
    # then attached so the text/JSON/HTML surfaces all render the same result.
    policy_result = None
    if getattr(args, "policy", None):
        policy = _verify.load_policy(args.policy)
        policy_result = _verify.evaluate_policy(result, policy)
        result["policy"] = policy_result
    if args.out:
        # Dispatch on the requested file's extension: a .html/.htm path writes the
        # self-contained offline proof page, anything else keeps the long-standing
        # behaviour of writing the full proof JSON.
        if args.out.lower().endswith((".html", ".htm")):
            _atomic_write_text(args.out, _verify.render_html(result))
            print(f"wrote verify report to {args.out}", file=sys.stderr)
        else:
            _atomic_write_json(args.out, result)
            print(f"wrote verify proof to {args.out}", file=sys.stderr)
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_verify.render_text(result))
    # Exit non-zero when the run failed a gate the user opted into:
    #  * --policy: any guardrail violated or any target unmet (the anti-bandaid
    #    gate -- you cannot pass by moving one axis while regressing the other);
    #  * --fail-on-regression: any fixture regressed or got worse.
    # Absent both, verify measures and exits 0 (a low-n claim is refused, not
    # failed).
    if policy_result is not None and not policy_result["passed"]:
        return 1
    if args.fail_on_regression and result["regressions"]:
        return 1
    return 0


def _cmd_fix_trial(args) -> int:
    from . import apply as _apply
    from . import fix_trial as _fix_trial
    from . import verify as _verify

    # Load the patch artifact exactly like `hotato apply` does: a missing
    # file, malformed JSON, or a non-patch document all surface as the clean
    # exit-2 usage error via build_apply's own validation.
    with _open_regular(args.patch_json, "r", encoding="utf-8") as fh:
        patch = json.load(fh)
    plan = _apply.load_referenced_plan(patch, args.patch_json)

    policy = _verify.load_policy(args.policy) if args.policy else None

    result = _fix_trial.run_trial(
        patch,
        name=args.name,
        before=args.before,
        after=args.after,
        battery=args.battery,
        contracts=args.contracts,
        policy=policy,
        min_n=args.min_n,
        patch_source=args.patch_json,
        plan=plan,
    )
    if args.html:
        _atomic_write_text(args.html, _fix_trial.render_html(result))
        print(f"wrote {args.html}", file=sys.stderr)
    if args.out:
        _atomic_write_json(args.out, result)
        print(f"wrote fix-trial proof to {args.out}", file=sys.stderr)
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_fix_trial.render_text(result))
    return result["exit_code"]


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
    )
    out_dir = args.out or os.path.join(".hotato", "proofs", proof["name"])
    os.makedirs(out_dir, exist_ok=True)
    json_path = os.path.join(out_dir, "proof.json")
    md_path = os.path.join(out_dir, "proof.md")
    _atomic_write_text(json_path, _prove.serialize(proof))
    _atomic_write_text(md_path, _prove.render_md(proof))
    if args.junit:
        _atomic_write_text(args.junit, _prove.render_junit(proof))
        print(f"wrote {args.junit}", file=sys.stderr)
    _write_prove_contract_outputs(args, sink.get("contracts"))
    if args.format == "json":
        print(_errors.safe_json_dumps(proof, indent=2))
        print(f"wrote {json_path}", file=sys.stderr)
        print(f"wrote {md_path}", file=sys.stderr)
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


def _cmd_loop(args) -> int:
    from . import loop as _loop

    result, code = _loop.run_loop(
        args.folder,
        fixtures_dir=args.fixtures,
        state_path=args.state,
        rediscover=args.rediscover,
        stack=args.stack,
        min_gap=args.min_gap,
        top=args.top,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_loop.render_text(result))
    return code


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
            channel_map_confirmed=args.confirm_channels,
            demo=args.demo,
        )
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_investigate.render_text(result, show_all=args.all))
    return code


def _cmd_investigate_label(args) -> int:
    from . import investigate as _investigate

    result = _investigate.run_investigate_label(
        args.ref,
        expect=args.expect,
        contract_id=args.id,
        out_dir=args.out,
        folder=args.folder,
        stack=args.stack,
        rationale=args.rationale,
        max_talk_over_sec=args.max_talk_over,
        max_time_to_yield_sec=args.max_time_to_yield,
        pre_sec=args.pre,
        post_sec=args.post,
        no_clip=args.no_clip,
        force=args.force,
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
        include_identifiers=args.include_identifiers,
        confirm_channels=args.confirm_channels,
        reviewer=args.reviewer,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(
            _investigate.label_result_json(result), indent=2))
    else:
        print(_investigate.render_label_text(result))
    return 0


# --- the regression loop: scan -> fixture create -> run -> compare ---------

def _cmd_fixture_create(args) -> int:
    from . import fixture as _fixture

    result = _fixture.create_fixture(
        stereo=args.stereo,
        caller=args.caller,
        agent=args.agent,
        fixture_id=args.id,
        title=args.title,
        onset_sec=args.onset,
        expect=args.expect,
        out_dir=args.out,
        stack=args.stack,
        max_talk_over_sec=args.max_talk_over,
        max_time_to_yield_sec=args.max_time_to_yield,
        tags=args.tags,
        category=args.category,
        pre_sec=args.pre,
        post_sec=args.post,
        no_clip=args.no_clip,
        force=args.force,
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
        reviewer_principal=args.reviewer,
        human_review_attested=args.i_attest_human_review,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(_fixture.result_json(result), indent=2))
    else:
        print(_fixture.render_text(result))
    return 0


def _cmd_fixture_promote(args) -> int:
    from . import fixture as _fixture

    result = _fixture.promote_candidate(
        args.ref,
        expect=args.expect,
        fixture_id=args.id,
        out_dir=args.out,
        folder=args.folder,
        title=args.title,
        stack=args.stack,
        max_talk_over_sec=args.max_talk_over,
        max_time_to_yield_sec=args.max_time_to_yield,
        tags=args.tags,
        pre_sec=args.pre,
        post_sec=args.post,
        no_clip=args.no_clip,
        force=args.force,
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(
            _fixture.promote_result_json(result), indent=2))
    else:
        print(_fixture.render_promote_text(result))
    return 0


def _cmd_regression_prepare(args) -> int:
    from . import regression as _regression

    result = _regression.prepare(
        from_arg=args.source,
        rights_path=args.rights,
        redaction_path=args.redaction,
        out_dir=args.out,
        workspace=args.workspace,
        record_path=args.record,
        force=args.force,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(_regression.result_json(result), indent=2))
    else:
        print(_regression.render_text(result))
    # A prepared bundle exits 0; a human review is still required (printed
    # above). Every refusal raises through the shared HANDLED boundary (exit 2).
    return 0


def _counterexample_terminal(value, limit=500) -> str:
    """Render user-controlled labels and paths without terminal controls."""
    out = []
    for char in str(value):
        code = ord(char)
        out.append(char if code >= 32 and code != 127 else f"\\u{code:04x}")
    rendered = "".join(out)
    return rendered if len(rendered) <= limit else rendered[: limit - 1] + "…"


def _counterexample_text(result) -> str:
    kind = result.get("kind")
    if kind == "counterexample-compile":
        r = result["reduction"]
        return (
            f"counterexample compiled: {_counterexample_terminal(result['target']['assertion_id'])}\n"
            f"failure fingerprint: {result['target']['fingerprint']}\n"
            f"minimality: {result['minimality']} under hotato.reducers.v1 and recorded scope freezes\n"
            f"caller turns: {r['initial']['turns']} -> {r['final']['turns']}\n"
            f"trace spans: {r['initial']['trace_spans']} -> {r['final']['trace_spans']}\n"
            f"candidate evaluations: {r['candidate_evaluations']} (budget {r['budget']})\n"
            f"output: {_counterexample_terminal(result['output'])}\n"
            f"reproduce: {_counterexample_terminal(result['reproduce'])}\n"
            f"evaluator bisect: git bisect run {_counterexample_terminal(result['predicate'])}\n"
        )
    if kind == "counterexample-verify":
        return (
            f"counterexample {_counterexample_terminal(result['status'])}: {result['counterexample_id']}\n"
            f"failure fingerprint: {result.get('failure_fingerprint', 'absent')}\n"
            f"minimality: {result.get('minimality', 'unverified')}\n"
            f"source replays: {result.get('source_replays', 0)}\n"
            f"final replays: {result.get('final_replays', 0)}\n"
            f"accepted steps replayed: {result.get('accepted_steps_replayed', 0)}\n"
            f"single-unit checks: {result.get('single_unit_checks', 0)}\n"
        )
    if kind == "counterexample-reproduce":
        return (
            f"counterexample {_counterexample_terminal(result['status'])}: {result['counterexample_id']}\n"
            f"failure fingerprint: {result['failure_fingerprint']}\n"
            f"evaluator matches compiler: {str(result.get('evaluator_match', False)).lower()}\n"
        )
    if kind == "counterexample-export":
        return (
            f"share-safe projection written: {_counterexample_terminal(result['output'])}\n"
            "runnable: false (content-bearing inputs are omitted)\n"
        )
    return _errors.safe_json_dumps(result, indent=2) + "\n"


def _emit_counterexample(args, result) -> None:
    if getattr(args, "format", "text") == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_counterexample_text(result), end="")


def _cmd_counterexample_compile(args) -> int:
    from .counterexample import compile_counterexample

    result = compile_counterexample(
        args.scenario,
        args.test,
        target=args.target,
        out_dir=args.out,
        workspace=args.workspace,
        budget=args.budget,
        seed=args.seed,
    )
    _emit_counterexample(args, result)
    return int(result["exit_code"])


def _cmd_counterexample_verify(args) -> int:
    from .counterexample import verify_counterexample

    result = verify_counterexample(args.path)
    _emit_counterexample(args, result)
    return int(result["exit_code"])


def _cmd_counterexample_reproduce(args) -> int:
    from .counterexample import reproduce_counterexample

    result = reproduce_counterexample(args.path)
    _emit_counterexample(args, result)
    return int(result["exit_code"])


def _cmd_counterexample_inspect(args) -> int:
    from .counterexample import inspect_counterexample

    result = inspect_counterexample(args.path)
    _emit_counterexample(args, result)
    return 0


def _cmd_counterexample_export(args) -> int:
    from .counterexample import export_counterexample

    result = export_counterexample(args.path, out_dir=args.out, profile=args.profile)
    _emit_counterexample(args, result)
    return 0


def _cmd_counterexample_predicate(args) -> int:
    from .counterexample import predicate_counterexample

    return predicate_counterexample(args.path)


# --- fleet: the local Guardian control plane over the evidence kernel ------
#
# `hotato fleet ...` exposes the already-built domain API (hotato.fleet.api.
# FleetAPI) as an umbrella CLI, mirroring the `contract` group: a nested
# subparser (dest="fleet_command") whose leaves each set `func=_cmd_fleet_*`.
# Every leaf carries --home / --workspace|-w / --format via `_fleet_common`, and
# every handler runs its work in try/finally with `api.close()` so the SQLite
# connection is always released. Live routing (clone/canary) is NOT implemented
# here: canary is recommendation-only and exits non-zero.

_FLEET_CANARY_MSG = (
    "not enabled in this release: canary routing requires a connected stack "
    "with credentials and a tested rollback; this build recommends only."
)


def _fleet_open(args):
    """Instantiate a FleetAPI at the resolved home (--home override, else the
    real DEFAULT_HOME ~/.hotato/fleet)."""
    from .fleet.api import FleetAPI
    from .fleet.registry import DEFAULT_HOME

    return FleetAPI(home=args.home or DEFAULT_HOME)


def _fleet_emit(args, payload, text_lines):
    """Shared json/text output idiom (mirrors the contract handlers): --format
    json prints the raw dict/list, text prints the pre-rendered lines."""
    if getattr(args, "format", "text") == "json":
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        for line in text_lines:
            print(line)


def _fleet_load_run_json(directory):
    """A before/after trial arg is a DIRECTORY holding run.json (the suite
    envelope) plus its wavs; load the envelope."""
    with _open_regular(os.path.join(directory, "run.json"), "r", encoding="utf-8") as fh:
        return json.load(fh)


def _cmd_fleet_init(args) -> int:
    api = _fleet_open(args)
    try:
        res = api.init_workspace(args.workspace, name=args.name)
        _fleet_emit(args, res, [
            f"workspace: {res['workspace_id']}",
            f"home:      {res['home']}",
            f"mode:      {res['mode']}",
        ])
        return 0
    finally:
        api.close()


def _cmd_fleet_agent_add(args) -> int:
    api = _fleet_open(args)
    try:
        res = api.agent_add(
            args.workspace, args.agent_id, stack=args.stack,
            connection_id=args.connection, external_ref=args.external_ref,
        )
        _fleet_emit(args, res, [
            f"registered agent {res['agent_id']} (stack {res['stack']}) "
            f"in workspace {res['workspace_id']}",
        ])
        return 0
    finally:
        api.close()


def _cmd_fleet_agent_list(args) -> int:
    api = _fleet_open(args)
    try:
        agents = api.agent_list(args.workspace)
        if args.format == "json":
            print(_errors.safe_json_dumps(agents, indent=2))
        elif not agents:
            print("no agents registered")
        else:
            print(f"{'AGENT_ID':<28} {'STACK':<10} EXTERNAL_REF")
            for a in agents:
                print(f"{a['agent_id']:<28} {(a.get('stack') or ''):<10} "
                      f"{a.get('external_ref') or '-'}")
        return 0
    finally:
        api.close()


def _cmd_fleet_ingest(args) -> int:
    api = _fleet_open(args)
    try:
        res = api.ingest_recording(args.workspace, args.agent, args.call_wav,
                                   call_id=args.call_id)
        lines = [f"call_id:      {res['call_id']}",
                 f"deduped:      {res['deduped']}"]
        if not res.get("deduped"):
            lines.append(f"recording_id: {res['recording_id']}")
        _fleet_emit(args, res, lines)
        return 0
    finally:
        api.close()


def _cmd_fleet_discover(args) -> int:
    api = _fleet_open(args)
    try:
        res = api.discover(args.workspace, args.agent, args.call_wav)
        if not res.get("scorable"):
            if args.format == "json":
                print(_errors.safe_json_dumps(res, indent=2))
            else:
                print("not scorable")
                print(res.get("recommendation") or "recording is not scorable")
            return 2
        lines = [f"scorable: yes ({res.get('input_health')})",
                 f"candidates: {len(res['candidates'])}"]
        for c in res["candidates"]:
            lines.append(f"  {c['candidate_id']}  onset={c.get('onset_sec')}  "
                         f"severity={c.get('severity')}")
        _fleet_emit(args, res, lines)
        return 0
    finally:
        api.close()


def _cmd_fleet_review(args) -> int:
    api = _fleet_open(args)
    try:
        q = api.review_queue(args.workspace, agent_id=args.agent, limit=args.limit)
        if args.format == "json":
            print(_errors.safe_json_dumps(q, indent=2))
        elif not q:
            print("review queue is empty")
        else:
            print(f"{len(q)} candidate(s) awaiting review:")
            for c in q:
                print(f"  {c['candidate_id']}  agent={c.get('agent_id')}  "
                      f"onset={c.get('onset_sec')}  severity={c.get('severity')}  "
                      f"cluster={c.get('cluster')}")
        return 0
    finally:
        api.close()


def _cmd_fleet_label(args) -> int:
    api = _fleet_open(args)
    try:
        res = api.label(args.workspace, args.candidate_id, decision=args.decision,
                        reviewer=args.reviewer, rationale=args.rationale)
        _fleet_emit(args, res, [
            f"labeled {res['candidate_id']} as {res['decision']} -> status "
            f"{res['status']} (label {res['label_id']})",
        ])
        return 0
    finally:
        api.close()


def _cmd_fleet_status(args) -> int:
    api = _fleet_open(args)
    try:
        res = api.status(args.workspace)
        counts = res.get("counts", {})
        jobs = res.get("jobs", {})
        lines = [f"workspace: {res['workspace_id']}  mode: {res['mode']}",
                 f"home:      {res['home']}", "counts:"]
        for k in sorted(counts):
            lines.append(f"  {k:<12} {counts[k]}")
        lines.append("jobs:")
        if jobs:
            for k in sorted(jobs):
                lines.append(f"  {k:<12} {jobs[k]}")
        else:
            lines.append("  (none)")
        _fleet_emit(args, res, lines)
        return 0
    finally:
        api.close()


def _cmd_fleet_benchmark(args) -> int:
    api = _fleet_open(args)
    try:
        res = api.benchmark(args.workspace,
                            min_evidence_tier=getattr(args, "min_tier", None))
        lines = [f"workspace: {res['workspace_id']}  scope: {res['scope']}"]
        if getattr(args, "min_tier", None) is not None:
            lines.append(f"evidence-tier floor: {args.min_tier}")
        lines.append("agents (ranked by paired-or-better trials):")
        for r in res["agents"]:
            lines.append(
                f"  {r['agent_id']:<16} {r['stack']:<8} trials={r['trials']} "
                f"improved={r['improved']} paired+={r['paired_or_better']} "
                f"refused={r['refused']} contracts={r['contracts']}"
                f"(hs {r['high_stakes_contracts']})")
        if not res["agents"]:
            lines.append("  (no agents registered)")
        _fleet_emit(args, res, lines)
        return 0
    finally:
        api.close()


def _cmd_fleet_experiment_create(args) -> int:
    api = _fleet_open(args)
    try:
        with _open_regular(args.battery, "r", encoding="utf-8") as fh:
            battery_env = json.load(fh)
        policy = None
        if args.policy:
            with _open_regular(args.policy, "r", encoding="utf-8") as fh:
                policy = json.load(fh)
        res = api.experiment_create(
            args.workspace, args.agent, trial_id=args.trial_id,
            battery_env=battery_env, policy=policy, min_n=args.min_n)
        lines = [f"trial:          {res['trial_id']}",
                 f"manifest:       {res['manifest_digest']}",
                 f"fixtures:       {len(res['fixtures'])} pinned (before any capture)",
                 f"next:           {res['next']}"]
        _fleet_emit(args, res, lines)
        return 0
    finally:
        api.close()


def _cmd_fleet_experiment_run(args) -> int:
    api = _fleet_open(args)
    try:
        manifest_ref = getattr(args, "manifest", None)
        battery_env = None
        if not manifest_ref:
            if not args.battery:
                raise ValueError(
                    "hotato fleet experiment run needs --battery, or --manifest "
                    "from a prior `hotato fleet experiment create`")
            with _open_regular(args.battery, "r", encoding="utf-8") as fh:
                battery_env = json.load(fh)
        before_env = _fleet_load_run_json(args.before)
        after_env = _fleet_load_run_json(args.after)
        policy = None
        if args.policy:
            with _open_regular(args.policy, "r", encoding="utf-8") as fh:
                policy = json.load(fh)
        res = api.experiment_run(
            args.workspace, args.agent, trial_id=args.trial_id,
            battery_env=battery_env, before_env=before_env, before_dir=args.before,
            after_env=after_env, after_dir=args.after, policy=policy, min_n=args.min_n,
            manifest_ref=manifest_ref,
        )
        lines = [f"trial:          {res['trial_id']}",
                 f"verdict:        {res['verdict']}",
                 f"evidence_tier:  {res['evidence_tier']}",
                 f"recommendation: {res['recommendation']}"]
        if res.get("refusal"):
            lines.append(f"refusal:        {res['refusal'].get('reason')}")
        _fleet_emit(args, res, lines)
        return 0 if res["verdict"] == "improved" else 1
    finally:
        api.close()


def _cmd_fleet_run(args) -> int:
    from . import notify as _notify

    # Validate --notify URLs BEFORE the run (same discipline as sweep's
    # --min-gap / channel validation): a bad scheme is an immediate exit-2
    # usage error, never a surprise after ingest+discover already ran.
    notify_urls = _notify.validate_notify_urls(getattr(args, "notify", None))
    api = _fleet_open(args)
    try:
        res = api.run(args.workspace, args.agent, recordings=list(args.recordings or []),
                      caller_channel=args.caller_channel, agent_channel=args.agent_channel)
        lines = [f"agent:          {res['agent_id']}",
                 f"ingested:       {len(res['ingested'])} recording(s)",
                 f"clusters:       {res['clusters']}",
                 f"top candidates: {len(res['top_candidates'])} (hotato fleet review)"]
        _fleet_emit(args, res, lines)
        if notify_urls:
            payload = _notify.fleet_run_payload(
                workspace_id=args.workspace, agent_id=args.agent, res=res,
                home=api.home)
            _notify.notify_all(notify_urls, payload)
        return 0
    finally:
        api.close()


def _cmd_fleet_contract_create(args) -> int:
    api = _fleet_open(args)
    try:
        res = api.contract_from_candidate(
            args.workspace, args.from_candidate, reviewer=args.reviewer,
            decision=args.decision, contract_id=args.contract_id,
            high_stakes=args.high_stakes,
            max_talk_over_sec=args.max_talk_over_sec,
            max_time_to_yield_sec=args.max_time_to_yield_sec, rationale=args.rationale)
        _fleet_emit(args, res, [f"contract:    {res['contract_id']}",
                                f"decision:    {res['decision']}",
                                f"high_stakes: {res['high_stakes']}",
                                f"dir:         {res['dir']}"])
        return 0
    finally:
        api.close()


def _cmd_fleet_experiment_propose(args) -> int:
    api = _fleet_open(args)
    try:
        cfg = None
        if args.current_config:
            with _open_regular(args.current_config, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
        res = api.experiment_propose(args.workspace, args.agent, intent=args.intent,
                                     current_config=cfg, max_variants=args.max_variants)
        lines = [f"agent:    {res['agent_id']}", f"stack:    {res['stack']}",
                 f"intent:   {res['intent']}", f"variants: {res['count']}"]
        for v in res["variants"]:
            lines.append(f"  - {v['variant_id']} ({v.get('kind')})")
        _fleet_emit(args, res, lines)
        return 0
    finally:
        api.close()


def _cmd_fleet_experiment_approve(args) -> int:
    api = _fleet_open(args)
    try:
        res = api.approve_trial(args.workspace, args.trial_id, approver=args.approver,
                                note=args.note)
        if not res.get("approved"):
            # Approval was REJECTED on the trial's own evidence (refused verdict or
            # tier-0/none floor). A policy block, like a legal hold on delete: report
            # it and exit 1, never a silent exit-0 success.
            _fleet_emit(args, res, [f"trial:    {res['trial_id']}",
                                    "approved: False",
                                    f"rejected: {res.get('reason')}"])
            return 1
        _fleet_emit(args, res, [f"trial:    {res['trial_id']}",
                                f"approved: {res['approved']} by {res['approver']}",
                                f"note:     {res['note']}"])
        return 0
    finally:
        api.close()


def _cmd_fleet_retention(args) -> int:
    api = _fleet_open(args)
    try:
        res = api.set_retention(
            args.workspace, args.recording_id, consent_basis=args.consent_basis,
            allowed_purposes=list(args.purpose or []), retention_days=args.retention_days,
            pii_class=args.pii_class, legal_hold=args.legal_hold)
        _fleet_emit(args, res, [f"recording: {res['recording_id']}",
                                f"policy:    {json.dumps(res['policy'])}"])
        return 0
    finally:
        api.close()


def _cmd_fleet_delete(args) -> int:
    api = _fleet_open(args)
    try:
        res = api.delete_recording(args.workspace, args.recording_id, reason=args.reason,
                                   actor=args.actor)
        if res.get("deleted"):
            _fleet_emit(args, res, [f"recording: {res['recording_id']} DELETED",
                                    f"receipt:   {res['receipt']['receipt_digest']}"])
            return 0
        _fleet_emit(args, res, [f"recording: {res['recording_id']} NOT deleted "
                                "(blocked by legal hold)"])
        return 1
    finally:
        api.close()


def _cmd_fleet_redact(args) -> int:
    api = _fleet_open(args)
    try:
        spans = []
        for sp in (args.span or []):
            a, b = sp.split(":")
            spans.append((float(a), float(b)))
        res = api.redact_recording(args.workspace, args.recording_id, spans, actor=args.actor)
        _fleet_emit(args, res, [f"parent:  {res['parent_recording_id']}",
                                f"derived: {res.get('derived_digest')}",
                                "note:    DERIVED redacted copy; not the original evidence"])
        return 0
    finally:
        api.close()


def _cmd_synth(args) -> int:
    from . import synth as _synth
    res = _synth.synth_battery(args.source, args.out, seed=args.seed)
    payload = {"tool": "hotato", "kind": "synth-battery", "source": args.source,
               "out": args.out, "axis": "synthetic", "count": len(res), "items": res}
    if getattr(args, "format", "text") == "json":
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(f"synth: {len(res)} synthetic-derived clip(s) from {args.source} -> "
              f"{args.out}")
        print("  kept as a SEPARATE 'synthetic' axis; never blended with real-call "
              "evidence.")
    return 0


def _cmd_battery_robustness(args) -> int:
    from . import synth as _synth
    res = _synth.robustness_battery(args.wav, args.out, seed=args.seed,
                                    onset_sec=args.onset, expect=args.expect)
    body = dict(res)
    body["generator_tool"] = body.pop("tool")   # hotato-synth/<version> provenance
    payload = {"tool": "hotato", "kind": "robustness-battery", **body}
    if getattr(args, "format", "text") == "json":
        print(_errors.safe_json_dumps(payload, indent=2))
        return 0

    def _sec(v):
        return "n/a" if v is None else f"{v:.2f}s"

    def _dsec(v):
        return "" if v is None else f" ({v:+.2f}s)"

    print(f"robustness battery: {len(res['stages'])} stage(s) from {args.wav} "
          f"(seed {args.seed}, expect {res['expect']})")
    for row in res["stages"]:
        if not row["scorable"]:
            print(f"  [ ? ] {row['stage']}: not scorable "
                  f"({row.get('not_scorable_reason')})")
            continue
        m, d = row["metrics"], row["delta"] or {}
        if row["recipe"] is None:
            mark, flip = "-", ""
        elif d.get("did_yield_flipped"):
            mark, flip = "!", " (flipped)"
        else:
            mark, flip = "=", ""
        print(f"  [ {mark} ] {row['stage']}: did_yield={m['did_yield']}{flip} "
              f"seconds_to_yield={_sec(m['seconds_to_yield'])}"
              f"{_dsec(d.get('seconds_to_yield_delta'))} "
              f"talk_over={_sec(m['talk_over_sec'])}"
              f"{_dsec(d.get('talk_over_sec_delta'))} "
              f"response_gap={_sec(m['response_gap_sec'])}"
              f"{_dsec(d.get('response_gap_sec_delta'))}")
    s = res["summary"]
    flipped = ", ".join(s["did_yield_flipped_stages"]) or "none"
    print(f"  did_yield flipped at: {flipped}")
    if s["not_scorable_stages"]:
        print(f"  not scorable at: {', '.join(s['not_scorable_stages'])}")
    print(f"  stage clips -> {args.out}; kept as a SEPARATE 'synthetic' axis; "
          "never blended with real-call evidence.")
    return 0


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
        f"hotato gauntlet: {manifest.get('suite', _gauntlet.SUITE_NAME)} -- "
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
    print("run the whole suite with: hotato gauntlet")
    print("render the shareable badge with: hotato gauntlet badge --out gauntlet.svg")
    return 0


def _render_gauntlet_text(result: dict) -> str:
    lines = [
        f"hotato gauntlet: {result['suite']} -- {result['passed']}/"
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
    # the deterministic suite (exit 1), so `hotato gauntlet` gates in CI.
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


def _cmd_fleet_canary(args) -> int:
    # Deliberately does NOT touch a live stack: routing/rollback need connected
    # credentials and a tested rollback path, absent in this release.
    payload = {"enabled": False, "action": args.fleet_canary_command,
               "message": _FLEET_CANARY_MSG}
    if getattr(args, "format", "text") == "json":
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(_FLEET_CANARY_MSG)
    return 2


def _cmd_fleet_export(args) -> int:
    api = _fleet_open(args)
    try:
        status = api.status(args.workspace)
        agents = api.agent_list(args.workspace)
        trials = api.registry._all(
            "SELECT trial_id, agent_id, verdict, evidence_tier FROM trials "
            "WHERE workspace_id=? ORDER BY created_at", (args.workspace,))
        manifest = {"workspace_id": args.workspace, "home": api.home,
                    "status": status, "agents": agents, "trials": trials}
        if args.out:
            os.makedirs(args.out, exist_ok=True)
            path = os.path.join(args.out, "fleet-export.json")
            _atomic_write_json(path, manifest)
            if args.format == "json":
                print(_errors.safe_json_dumps({"out": path, **manifest}, indent=2))
            else:
                print(f"wrote {path}")
        else:
            print(_errors.safe_json_dumps(manifest, indent=2))
        return 0
    finally:
        api.close()


def _cmd_fleet_trend(args) -> int:
    from .fleet import trend as _trend

    api = _fleet_open(args)
    try:
        data = _trend.collect(api.registry, args.workspace)
        html = _trend.build_trend_html(data)
        out = args.out or _trend.DEFAULT_OUT
        _atomic_write_text(out, html)
        agents = data["agents"]
        total_candidates = sum(a["candidates_total"] for a in agents)
        total_trials = sum(a["trials_total"] for a in agents)
        line = (f"wrote {out}: {len(agents)} agent(s), {total_candidates} "
                f"candidate moment(s), {total_trials} experiment trial(s) trended")
        if args.format == "json":
            print(_errors.safe_json_dumps({"out": out, **data}, indent=2))
        else:
            print(line)
        return 0
    finally:
        api.close()


def _cmd_contract_create(args) -> int:
    from . import contract as _contract

    result = _contract.create_contract(
        from_candidate=args.from_candidate,
        stereo=args.stereo,
        caller=args.caller,
        agent=args.agent,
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
        confirm_channels=args.confirm_channels,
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
        "timeout": _replay.DEFAULT_TIMEOUT_SEC,
    }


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
            "pipecat:ws://host:port for a Pipecat bot, or ws://host:port/path "
            "for a hotato.replay.v1 bridge")
    target = _replay.parse_target(
        agent, allow_remote=bool(getattr(args, "replay_allow_remote", False)))
    frame_ms = args.replay_frame_ms if args.replay_frame_ms is not None else _replay.DEFAULT_FRAME_MS
    timeout = args.replay_timeout if args.replay_timeout is not None else _replay.DEFAULT_TIMEOUT_SEC
    if not (timeout > 0):
        raise ValueError("--replay-timeout must be a positive number of seconds")
    if args.replay_seed is not None and args.replay_seed < 0:
        raise ValueError("--replay-seed must be a non-negative integer")
    return {
        "target": target,
        "out_dir": args.replay_out or "hotato-replay",
        "seed": args.replay_seed,
        "frame_ms": frame_ms,
        "pace": args.replay_pace or "lockstep",
        "timeout": float(timeout),
    }


def _cmd_contract_verify(args) -> int:
    from . import contract as _contract
    from . import notify as _notify

    # Validate --notify URLs BEFORE the re-score (same discipline as sweep /
    # fleet run): a bad scheme is an immediate exit-2 usage error, never a
    # surprise emitted after verify already ran.
    notify_urls = _notify.validate_notify_urls(getattr(args, "notify", None))
    replay = _contract_replay_options(args)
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


def _cmd_trace_ingest(args) -> int:
    from . import trace as _trace

    result = _trace.ingest_otel(
        args.otel, out_path=args.out, call_id=args.call_id, stack=args.stack,
        agent_id=args.agent_id, git_sha=args.git_sha,
        config_hash=args.config_hash,
        include_identifiers=args.include_identifiers,
        include_text=args.include_text, force=args.force,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(_trace.ingest_result_json(result), indent=2))
    else:
        print(_trace.render_ingest_text(result))
    return 0


def _cmd_trace_attach(args) -> int:
    from . import trace as _trace

    result = _trace.attach_trace(args.bundle, args.trace, force=args.force)
    if args.format == "json":
        print(_errors.safe_json_dumps(_trace.attach_result_json(result), indent=2))
    else:
        print(_trace.render_attach_text(result))
    return 0


def _cmd_trace_export(args) -> int:
    from . import trace as _trace

    result = _trace.export_trace(
        args.bundle, out_path=args.out, fmt=args.format, force=args.force,
    )
    if args.json:
        print(_errors.safe_json_dumps(_trace.export_result_json(result), indent=2))
    else:
        print(_trace.render_export_text(result))
    return 0


def _cmd_trace_latency(args) -> int:
    from . import latency_stages as _latency
    from . import trace as _trace

    vt = _trace.load_otel_trace(args.otel)
    result = _latency.compute(vt)
    if not result["recognized"]:
        raise ValueError(result["message"])
    fmt = vt["source"]["format"]
    if args.format == "json":
        print(_errors.safe_json_dumps(
            _latency.result_json(result, source=args.otel, fmt=fmt), indent=2))
    else:
        print(_latency.render_text(result, source=args.otel, fmt=fmt))
    return 0


def _cmd_observe_capture(args) -> int:
    from . import observe as _observe

    command = list(args.command or [])
    if command and command[0] == "--":
        command = command[1:]
    result = _observe.capture(command, out_path=args.out, force=args.force)
    if args.format == "json":
        print(_errors.safe_json_dumps(_observe.capture_result_json(result), indent=2))
    else:
        print(_observe.render_capture_text(result))
    return 0


def _cmd_observe_cost(args) -> int:
    from . import observe as _observe
    from . import trace as _trace

    trace = _trace.load_voice_trace_jsonl(args.trace)
    rollup = _observe.cost_rollup(trace, prices=args.prices)
    if args.format == "json":
        print(_errors.safe_json_dumps(_observe.cost_result_json(rollup), indent=2))
    else:
        print(_observe.render_cost_text(rollup))
    return 0


def _cmd_observe_percentiles(args) -> int:
    from . import observe as _observe

    result = _observe.percentiles_over_dir(args.dir)
    if args.html:
        html = _observe.build_report_html({
            "dir": args.dir, "percentiles": result,
            "tokens": _observe.cost_rollup({"spans": []}, prices=None),
            "worst_traces": [],
        })
        with open(args.html, "w", encoding="utf-8") as fh:  # write-mode: FIFO-safe
            fh.write(html)
    if args.format == "json":
        print(_errors.safe_json_dumps(_observe.percentiles_result_json(result), indent=2))
    else:
        print(_observe.render_percentiles_text(result))
        if args.html:
            print(f"  html panel: {args.html}")
    return 0


def _cmd_observe_report(args) -> int:
    from . import observe as _observe

    result = _observe.build_report(
        args.dir, out_path=args.out, prices=args.prices, force=args.force,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(_observe.report_result_json(result), indent=2))
    else:
        print(_observe.render_report_text(result))
    return 0


def _add_metrics_arg(p) -> None:
    """Shared ``--metrics PATH`` flag: where custom metric plugins live."""
    p.add_argument("--metrics", action="append", default=None, metavar="PATH",
                   help="a custom metric plugin file or folder (repeatable). "
                        "./hotato_metrics/ and installed 'hotato.metrics' entry "
                        "points are also searched. Plugin code is loaded only "
                        "when a check references kind: custom (see "
                        "docs/CUSTOM-METRICS.md)")


def _configure_metrics(args) -> None:
    """Arm custom metric discovery for this command: plugin code runs only if a
    document references a custom metric (hotato.metrics.get_metric)."""
    from . import metrics as _metrics

    _metrics.configure_autoload(getattr(args, "metrics", None) or ())


def _cmd_assert_metrics(args) -> int:
    from . import metrics as _metrics

    _configure_metrics(args)
    entries = _metrics.list_entries()
    if args.format == "json":
        payload = {
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "assert-metrics",
            "entry_point_group": _metrics.ENTRY_POINT_GROUP,
            "metrics": entries,
        }
        print(_errors.safe_json_dumps(payload, indent=2))
        return 0
    if not entries:
        print(
            f"0 custom metrics found (searched ./{_metrics.DEFAULT_DIR}/, "
            f"--metrics paths and {_metrics.ENTRY_POINT_GROUP!r} entry points)"
        )
        return 0
    lines = [f"{len(entries)} custom metric(s):"]
    for e in entries:
        needs = ", ".join(e["needs"]) or "nothing declared"
        lines.append(f"  {e['name']}  [{e['lane']}]  v{e['version']}  needs: {needs}  "
                     f"from {e['source']}")
        if e.get("description"):
            lines.append(f"    {e['description']}")
    lines.append(
        "use one: an assertion {id: X, kind: custom, metric: NAME} in --assertions "
        "(deterministic metrics) or a rubric {id: X, kind: custom, metric: NAME} "
        "(judged metrics)"
    )
    print("\n".join(lines))
    return 0


def _cmd_assert_init(args) -> int:
    from . import assert_ as A

    spans = A.load_spans_file(args.from_trace)
    timing = None
    if args.stereo:
        env = run_single(stereo=args.stereo)
        timing = env["events"]
    result = A.build_init_stub(spans, timing=timing, source_trace=args.from_trace)

    if os.path.exists(args.out) and not args.force:
        raise ValueError(
            f"{args.out!r} already exists; pass --force to overwrite it, or "
            "choose a new --out"
        )
    _atomic_write_text(args.out, result["yaml"])

    if args.format == "json":
        payload = {
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "assert-init", "path": args.out,
            "tool_names": result["tool_names"],
            "skipped_tool_names": result["skipped_tool_names"],
            "used_timing": result["used_timing"],
        }
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        lines = [f"wrote a starter assertions file: {args.out}"]
        if result["tool_names"]:
            lines.append(f"  tool_call checks: {', '.join(result['tool_names'])}")
        if len(result["tool_names"]) >= 2:
            lines.append(f"  call-order check: {' -> '.join(result['tool_names'])}")
        if result["skipped_tool_names"]:
            lines.append(
                "  skipped (unsafe characters, add by hand if needed): "
                + ", ".join(result["skipped_tool_names"])
            )
        if result["used_timing"]:
            lines.append("  timing check: verdict.did_yield (from --stereo)")
        next_cmd = f"hotato assert run --assertions {args.out} --trace {args.from_trace}"
        if args.stereo:
            next_cmd += f" --stereo {args.stereo}"
        lines.append(f"next: {next_cmd}")
        print("\n".join(lines))
    return 0


def _cmd_assert_run(args) -> int:
    from . import assert_ as A

    _configure_metrics(args)

    if args.transcribe and args.transcript:
        raise ValueError(
            "pass either --transcript FILE or --transcribe (with --stereo), "
            "not both"
        )
    if args.transcribe and not args.stereo:
        raise ValueError("--transcribe needs --stereo FILE to run ASR over")

    transcript = None
    transcript_path = None
    if args.transcript:
        transcript_path = args.transcript
    elif args.transcribe:
        from .transcribe import transcribe_cached as _transcribe_cached

        transcribe_cache = (
            None if getattr(args, "no_transcribe_store", False)
            else _build_transcribe_cache(args)
        )
        result = _transcribe_cached(
            args.stereo, model=args.transcribe_model, device=args.transcribe_device,
            cache=transcribe_cache,
            no_cache=bool(getattr(args, "no_transcribe_cache", False)),
        )
        t = result.transcript
        transcript = [
            {"role": None, "text": seg.text, "start": seg.start, "end": seg.end}
            for seg in t.segments
        ]
        # assert.v1's envelope has no `transcript` field to attach drift to
        # (unlike core.run_single's envelope); surface it on stderr instead --
        # never silently overwritten, never hidden, mirroring the rubric
        # cache's own drift warning.
        if result.drift:
            print(
                "warning: transcript drift detected (--no-transcribe-cache "
                "re-transcribed fresh, and it differs from the cached "
                f"baseline): cached_sha256={result.drift.get('cached_sha256')} "
                f"fresh_sha256={result.drift.get('fresh_sha256')}\n"
                f"{result.drift.get('diff_summary')}",
                file=sys.stderr,
            )

    timing = None
    if args.stereo:
        env = run_single(stereo=args.stereo)
        timing = env["events"]

    ctx = A.build_context(
        transcript=transcript,
        transcript_path=transcript_path,
        trace_path=args.trace,
        timing=timing,
    )
    packs = list(getattr(args, "pack", None) or [])
    if not args.assertions and not packs:
        raise ValueError(
            "pass --assertions FILE and/or one or more --pack NAME (at least "
            "one assertion source is required)"
        )
    policy = getattr(args, "inconclusive_policy", None)
    if packs:
        # Merge the named packs' assertions into the (optional) --assertions
        # document, then run the same deterministic engine. A duplicate id
        # across the merged sources is refused up front (exit 2).
        from . import assert_packs as AP

        merged = AP.load_and_merge(args.assertions, packs)
        env_out = A.run_assertions(merged, ctx, inconclusive_policy=policy)
    else:
        env_out = A.run_assertions_from_file(
            args.assertions, ctx, inconclusive_policy=policy,
        )
    if args.format == "json":
        print(_errors.safe_json_dumps(env_out, indent=2))
    else:
        print(A.render_run_text(env_out), end="")
    return env_out["exit_code"]


def _cmd_assert_packs(args) -> int:
    from . import assert_packs as AP

    entries = AP.list_entries()
    if args.format == "json":
        payload = {
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "assert-packs",
            "pack_set": AP.PACK_SET_NAME,
            "packs": entries,
        }
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        lines = [f"{len(entries)} assertion pack(s) [{AP.PACK_SET_NAME}]:"]
        for e in entries:
            lines.append(
                f"  {e['name']}  ({len(e['assertion_ids'])} assertion(s), "
                f"kinds: {', '.join(e['kinds'])})"
            )
            if e.get("description"):
                lines.append(f"    {e['description']}")
        lines.append(
            "merge into a run: hotato assert run --pack NAME [--pack NAME ...] "
            "--transcript call.transcript.json"
        )
        print("\n".join(lines))
    return 0


def _load_state_adapter(path: str):
    """The post-call system of record the ``state``/``state_change`` (Authority
    2) kinds query, built from ``--state``. Delegates to
    :func:`hotato.state_adapter.load_state_adapter`, which selects: a local
    mock SANDBOX (a SQLite file by extension, or a bare ``{resource: rows}``
    JSON -- offline, no opt-in), or a REAL adapter when the file is a
    state-config naming ``adapter: mock|http|sql``. A network adapter
    (``http``, or ``sql`` over a ``dsn``) is refused unless the config sets
    ``egress_opt_in: true`` (raised as the usual exit-2 usage error)."""
    from .state_adapter import load_state_adapter

    return load_state_adapter(path)


def _add_judge_args(p, *, sim: bool = False) -> None:
    """Shared judge/cache flags for the model-judge lane (``rubric run``,
    ``rubric calibrate``, and ``test run``). The default judge is a LOCAL Ollama
    model (zero egress); a hosted backend is refused without
    ``--judge-egress-opt-in``."""
    p.add_argument("--judge", default=None, metavar="SPEC",
                   help="the judge in one value: ollama:<model>, "
                        "ollama:<base_url>#<model> or "
                        "openai-compat:<base_url>#<model> (vLLM, llama.cpp "
                        "server, LM Studio, Ollama /v1); or $HOTATO_JUDGE. A "
                        "localhost judge never leaves the machine. Replaces "
                        "--judge-provider/--judge-model/--judge-endpoint")
    p.add_argument("--judge-model", default=None, metavar="ID",
                   help="the pinned judge model id (default: "
                        "qwen3:4b-instruct-2507-q4_K_M for Ollama, or "
                        "$HOTATO_JUDGE_MODEL); never 'latest'")
    p.add_argument("--judge-provider", default=None,
                   choices=["ollama", "openai-compat", "hosted"]
                   + (["openai", "anthropic", "gemini"] if sim else []),
                   help="ollama (default, LOCAL, zero egress), openai-compat "
                        "(any OpenAI-compatible server; localhost needs no "
                        "opt-in) or hosted (off-box, requires --judge-endpoint "
                        "+ --judge-egress-opt-in)")
    p.add_argument("--judge-endpoint", default=None, metavar="URL",
                   help="the judge endpoint (default: http://localhost:11434 "
                        "for Ollama, or $HOTATO_JUDGE_ENDPOINT)")
    p.add_argument("--judge-timeout", default=120.0, type=float, metavar="SECONDS",
                   help="seconds to wait on the judge server per request "
                        "(default 120); past it the verdict is ERROR")
    p.add_argument("--judge-egress-opt-in", action="store_true",
                   help="explicitly allow the judge to reach an OFF-BOX host "
                        "(a hosted judge, or a non-local Ollama or "
                        "openai-compat endpoint); the "
                        "default local judge never leaves the box")
    p.add_argument("--cache-dir", default=None, metavar="DIR",
                   help="the content-addressed verdict cache (default: "
                        "~/.hotato/rubric-cache); a cache hit replays a "
                        "byte-identical verdict")
    p.add_argument("--no-cache", action="store_true",
                   help="re-query the model fresh and DIFF against the cached "
                        "verdict, surfacing drift instead of replaying")
    p.add_argument("--no-store", action="store_true",
                   help="do not read or write the verdict cache at all "
                        "(every run is fresh; no drift baseline is kept)")


def _default_rubric_cache_dir() -> str:
    return os.path.join(os.path.expanduser("~"), ".hotato", "rubric-cache")


def _build_judge(args):
    judge = _build_judge_inner(args)
    parts = _resolve_judge_spec(args)
    if parts is not None and parts.get("source"):
        judge.source = parts["source"]
    return judge


def _build_judge_inner(args):
    """Construct a rubric judge from CLI flags. The DEFAULT is a LOCAL Ollama
    judge (zero egress); a hosted endpoint is off-box egress and is refused
    unless ``--judge-egress-opt-in`` is passed (mirrors ``--diarizer
    pyannoteai --egress-opt-in``). Raises ``ValueError`` (exit 2) on a bad
    combination or a refused egress."""
    from . import rubric as R
    egress = bool(getattr(args, "judge_egress_opt_in", False))
    timeout = getattr(args, "judge_timeout", None)
    timeout = 120.0 if timeout is None else float(timeout)
    if timeout <= 0:
        raise ValueError("--judge-timeout must be > 0 seconds")
    parts = _resolve_judge_spec(args)
    if parts is not None:
        provider, model, endpoint = parts["provider"], parts["model"], parts["endpoint"]
    else:
        endpoint = getattr(args, "judge_endpoint", None)
        model = getattr(args, "judge_model", None)
        provider = getattr(args, "judge_provider", None) or "ollama"
    if provider == "hosted":
        if not endpoint:
            raise ValueError(
                "--judge-provider hosted needs --judge-endpoint URL (an "
                "OpenAI/Anthropic-compatible /chat/completions host)"
            )
        return R.HostedJudge(model=model or "gpt-4o-mini", endpoint=endpoint,
                             egress_opt_in=egress, timeout=timeout)
    if provider == "openai-compat":
        if not endpoint or not model:
            raise ValueError(
                "--judge-provider openai-compat needs --judge-endpoint URL "
                "(up to /v1) and --judge-model ID; or use --judge "
                "openai-compat:<base_url>#<model>"
            )
        return R.OpenAICompatJudge(model, endpoint, timeout=timeout,
                                   egress_opt_in=egress)
    return R.OllamaJudge(model=model, endpoint=endpoint, egress_opt_in=egress,
                         timeout=timeout)


def _resolve_judge_spec(args):
    """The parsed ``--judge`` value, else ``$HOTATO_JUDGE`` when no per-part
    judge flag was given, else None. ``--judge`` together with a per-part flag
    is refused: one way to name the judge per run."""
    from . import rubric as R
    parts_given = [f for f, a in (("--judge-provider", "judge_provider"),
                                  ("--judge-model", "judge_model"),
                                  ("--judge-endpoint", "judge_endpoint"))
                   if getattr(args, a, None)]
    spec = getattr(args, "judge", None)
    if spec:
        if parts_given:
            raise ValueError(
                f"--judge replaces {', '.join(parts_given)}; pass one or the other")
        return R.parse_judge_spec(spec)
    env_spec = (os.environ.get(R.JUDGE_ENV) or "").strip()
    if env_spec and not parts_given:
        parts = R.parse_judge_spec(env_spec)
        parts["source"] = R.JUDGE_ENV
        return parts
    return None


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


def _cmd_rubric_run(args) -> int:
    """``hotato rubric run`` -- REALLY evaluate a rubrics file against a
    transcript (+ optional trace) with a pinned LOCAL model, returning a
    ``rubric.v1`` envelope. ADVISORY by default (exit 0 regardless of verdicts);
    ``--gate`` opts into failing on a rubric FAIL. ``--no-cache`` re-queries and
    surfaces drift vs the cached verdict."""
    from . import assert_ as A
    from . import rubric as R

    _configure_metrics(args)
    rubrics = R.rubrics_for_run(args.rubrics, list(args.pack or []))
    transcript = A.load_transcript_file(args.transcript) if args.transcript else None
    trace = A.load_spans_file(args.trace) if args.trace else None
    knowledge = R.load_knowledge_file(args.knowledge) if args.knowledge else None
    if knowledge is not None and not any(r.get("knowledge") for r in rubrics):
        print("warning: --knowledge was given but no selected rubric declares "
              "'knowledge', so no rubric reads it", file=sys.stderr)
    judge = _build_judge(args)
    cache = None if getattr(args, "no_store", False) else _build_cache(args)
    env = R.evaluate_rubric_lane(
        rubrics, transcript=transcript, trace=trace, judge=judge, cache=cache,
        no_cache=bool(args.no_cache), gate=bool(args.gate), sign=bool(args.sign),
        knowledge=knowledge,
    )
    if args.out:
        _atomic_write_text(args.out, _errors.safe_json_dumps(env, indent=2) + "\n")
    if args.format == "json":
        print(_errors.safe_json_dumps(env, indent=2))
    else:
        print(R.render_run_text(env), end="")
        if args.out:
            print(f"wrote rubric.v1 envelope to {args.out}", file=sys.stderr)
    return env["exit_code"]


def _cmd_rubric_packs(args) -> int:
    """``hotato rubric packs`` -- list the bundled judge rubric packs."""
    from . import rubric as R

    entries = R.rubric_pack_entries()
    if args.format == "json":
        print(_errors.safe_json_dumps({
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "rubric-packs", "pack_set": R.RUBRIC_PACK_SET,
            "packs": entries,
        }, indent=2))
        return 0
    lines = [f"{len(entries)} judge rubric pack(s) [{R.RUBRIC_PACK_SET}]:"]
    for e in entries:
        extra = (f", knowledge source {'/'.join(e['knowledge'])}"
                 if e["knowledge"] else "")
        lines.append(f"  {e['name']}  ({e['family']}{extra})")
        if e.get("description"):
            lines.append(f"    {e['description']}")
    lines.append("run: hotato rubric run --pack NAME [--pack NAME ...] "
                 "--transcript call.json [--knowledge FILE]")
    print("\n".join(lines))
    return 0


def _cmd_metrics(args) -> int:
    """``hotato metrics`` -- the metric catalog (hotato.catalog), as a table or
    JSON. Plugin code runs only when --metrics PATH is given."""
    from . import catalog as C
    from . import metrics as _metrics

    if args.family is not None and args.family not in C.FAMILIES:
        raise ValueError(
            f"--family {args.family!r}: one of {', '.join(C.FAMILIES)}")
    plugins = bool(args.metrics)
    if plugins:
        _metrics.load_plugins(args.metrics)
    entries = C.catalog(include_plugins=plugins)
    if args.family is not None:
        entries = [e for e in entries if e["family"] == args.family]
    if args.format == "json" or args.json:
        print(_errors.safe_json_dumps(C.catalog_json(entries), indent=2))
    else:
        print(C.render_text(entries, family=args.family), end="")
    return 0


def _cmd_metrics_speech_quality(args) -> int:
    """``hotato metrics speech-quality FILE`` -- the per-channel speech-quality
    proxy (clipping, silence, active level, loudness range)."""
    from . import metrics as _metrics

    report = _metrics.speech_quality_report(
        args.recording, caller_channel=args.caller_channel,
        agent_channel=args.agent_channel)
    if args.format == "json" or args.json:
        print(_errors.safe_json_dumps(report, indent=2))
    else:
        print(_metrics.render_speech_quality_text(report), end="")
    return 0


def _cmd_rubric_calibrate(args) -> int:
    """``hotato rubric calibrate`` -- score a HUMAN-labeled corpus and write a
    reproducible agreement + selective-accuracy ARTIFACT (raw counts + method +
    provenance), never a marketing number. Exit 0 on a written artifact."""
    from . import rubric as R

    if getattr(args, "review_labels", None):
        return _rubric_calibrate_review_labels(args)
    items = R.load_labeled_corpus(args.labeled)
    judge = _build_judge(args)
    cache = None if getattr(args, "no_store", False) else _build_cache(args)
    artifact = R.calibrate(items, judge=judge, cache=cache,
                           held_out_pct=args.held_out_pct)
    text = _errors.safe_json_dumps(artifact, indent=2)
    if args.out:
        _atomic_write_text(args.out, text + "\n")
    if args.format == "json" or not args.out:
        print(text)
    else:
        c = artifact["counts"]
        agree = artifact["agreement"]
        sel = artifact["selective_accuracy"]
        print(
            f"calibration: {c['total']} items, {c['held_out']} held out; "
            f"agreement="
            + (f"{agree:.3f}" if agree is not None else "n/a")
            + " (held-out), selective_accuracy="
            + (f"{sel:.3f}" if sel is not None else "n/a")
        )
        print(f"wrote reproducible calibration artifact to {args.out}",
              file=sys.stderr)
    return 0


def _rubric_calibrate_review_labels(args) -> int:
    """``hotato rubric calibrate --review-labels DIR`` -- per-rubric agreement
    between the console review queue's human labels and the automated verdict
    each one reviews: n and a Wilson 95% interval per rubric, never one
    pooled number. No judge runs on this path (the labels already carry both
    sides)."""
    from . import rubric as R

    labels = R.load_review_labels(args.review_labels)
    report = R.review_agreement(labels, source=args.review_labels)
    text = _errors.safe_json_dumps(report, indent=2)
    if args.out:
        _atomic_write_text(args.out, text + "\n")
        print(f"wrote per-rubric agreement report to {args.out}",
              file=sys.stderr)
    if args.format == "json":
        print(text)
    else:
        sys.stdout.write(R.render_review_agreement_text(report))
    return 0


def _write_case_file(case: dict, out_dir: str, as_json: bool) -> str:
    from . import sim_test as ST
    try:
        import yaml  # noqa: F401
        have_yaml = True
    except ImportError:
        have_yaml = False
    use_yaml = have_yaml and not as_json
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, ST._slug(case["name"]) + (".yaml" if use_yaml else ".json"))
    if os.path.exists(path):
        raise ValueError(f"{path} already exists; pick another name or --out")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(ST.dump_case(case, use_yaml))
    return path


def _cmd_test_new(args) -> int:
    from . import sim_test as ST
    path = _write_case_file(ST.starter_case(args.name), args.out, args.json)
    print(f"wrote {path}\nnext: hotato test run {path} --agent chat:URL")
    return 0


def _cmd_test_from_call(args) -> int:
    from . import sim_test as ST
    from .errors import load_json_file
    doc = load_json_file(args.call)
    name = args.name or os.path.splitext(os.path.basename(args.call))[0]
    case = ST.case_from_transcript(doc, name, moment=args.moment, at=args.at)
    path = _write_case_file(case, args.out, args.json)
    print(f"wrote {path}\nreview the persona, goal and criteria, then: "
          f"hotato test run {path} --agent chat:URL")
    return 0


def _cmd_test_run_sim(args) -> int:
    from . import sim_test as ST
    if not 0.0 <= args.min_pass_rate <= 1.0:
        raise ValueError("--min-pass-rate must be between 0 and 1")
    if args.repeat is not None and args.repeat < 1:
        raise ValueError("--repeat must be >= 1")
    from . import rubric as R
    cases = ST.load_cases(args.test_file)
    agent = ST.make_agent(args.agent, egress_opt_in=args.egress_opt_in)
    parts = _resolve_judge_spec(args)
    if parts is not None:
        provider, model, endpoint = parts["provider"], parts["model"], parts["endpoint"]
    else:
        provider, model, endpoint = args.judge_provider, args.judge_model, args.judge_endpoint
    timeout = 120.0 if args.judge_timeout is None else float(args.judge_timeout)
    if timeout <= 0:
        raise ValueError("--judge-timeout must be > 0 seconds")
    llm = ST.make_llm(provider, model, endpoint,
                      egress_opt_in=args.judge_egress_opt_in, timeout=timeout)
    llm.preflight()
    # The judge is its own instance at temperature 0 with the fixed seed; the
    # simulated caller keeps its own temperature for varied conversations.
    judge = ST.make_llm(provider, model, endpoint,
                        egress_opt_in=args.judge_egress_opt_in,
                        temperature=0.0, seed=R.JUDGE_SEED, timeout=timeout)
    result = ST.run_cases(cases, agent, llm, judge, repeat=args.repeat)
    if args.out:
        os.makedirs(args.out, exist_ok=True)
        with open(os.path.join(args.out, "testrun.json"), "w", encoding="utf-8") as fh:
            fh.write(_errors.safe_json_dumps(result, indent=2) + "\n")
        with open(os.path.join(args.out, "report.html"), "w", encoding="utf-8") as fh:
            fh.write(ST.render_html(result))
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(ST.render_text(result), end="")
        if args.out:
            print(f"wrote {os.path.join(args.out, 'testrun.json')} and report.html")
    return ST.exit_code(result, args.min_pass_rate)


def _cmd_test_run(args) -> int:
    from . import sim_test as ST
    if ST.looks_like_case_path(args.test_file):
        return _cmd_test_run_sim(args)
    from . import assert_ as A
    from . import conversation_test as CT
    from . import test_run as TR

    _configure_metrics(args)
    fmt = args.format
    audio = args.audio or []
    if len(audio) > 2:
        raise ValueError(
            "--audio takes ONE dual-channel recording, or TWO mono files "
            "(caller agent)"
        )
    # html/md render the unified TIMING report, which needs a recording to score
    # and a directory to write into; refuse cleanly rather than emit a page with
    # no timeline. json/text need neither.
    if fmt in ("html", "md"):
        if not args.out:
            raise ValueError(
                f"--format {fmt} writes report.{fmt} into --out DIR; pass --out"
            )
        if not audio:
            raise ValueError(
                f"--format {fmt} renders the timing report, which needs --audio "
                "(a recording to score); pass --audio, or use --format json/text"
            )

    doc = CT.load_conversation_test_file(args.test_file)

    # Score the supplied recording for the timing context (and the report's
    # timeline). No audio -> timing stays None -> timing-reading assertions are
    # INCONCLUSIVE (missing input), never guessed.
    timing = None
    stereo = caller = agent = None
    if len(audio) == 1:
        stereo = audio[0]
        timing = run_single(stereo=stereo)["events"]
    elif len(audio) == 2:
        caller, agent = audio
        timing = run_single(caller=caller, agent=agent)["events"]

    state_adapter = _load_state_adapter(args.state) if args.state else None

    ctx = A.build_context(
        transcript_path=args.transcript,
        trace_path=args.trace,
        timing=timing,
        state_adapter=state_adapter,
    )

    # The model-judged rubric lane runs with a LOCAL Ollama judge by default
    # (zero egress). A judge/cache is only built when the test actually has a
    # rubric lane, so a purely-deterministic test never touches a model or the
    # cache dir. When the judge backend is unreachable each rubric result is an
    # honest ERROR (advisory), never a fabricated verdict.
    has_rubric = bool((doc.get("assertions") or {}).get("rubric"))
    judge = _build_judge(args) if has_rubric else None
    cache = (None if getattr(args, "no_store", False)
             else _build_cache(args)) if has_rubric else None
    result = TR.evaluate_conversation_test(
        doc, ctx, agent_id=args.agent, repetitions=args.repetitions,
        judge=judge, cache=cache, no_cache=bool(getattr(args, "no_cache", False)),
        gate_judge=bool(getattr(args, "gate_judge", False)),
    )

    manifest = None
    if args.out:
        import datetime as _dt

        created_at = args.created_at or _dt.datetime.now(
            _dt.timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        # The manifest's single 'audio' slot binds a dual-channel recording; two
        # mono files score but are not partially bound (an incomplete audio child
        # would misrepresent the evidence).
        audio_bind = audio[0] if len(audio) == 1 else None
        manifest = TR.assemble_conversation_artifact(
            args.out,
            conversation_id=doc["id"],
            agent_id=args.agent,
            origin=TR._origin_from_doc(doc),
            created_at=created_at,
            assertions_env=result["assertions"],
            audio_path=audio_bind,
            transcript_path=args.transcript,
            trace_path=args.trace,
            timing=timing,
            state_evidence=ctx.state_evidence,
        )
        result["conversation"] = manifest

    report_path = None
    if fmt in ("html", "md"):
        from . import report as _report
        from . import trace as _trace

        trace_obj = _trace.load_voice_trace_jsonl(args.trace) if args.trace else None
        build = _report.build_report_html if fmt == "html" else _report.build_report_md
        # Thread the REAL reliability aggregate into the report's scorecard only
        # when the test actually repeated (reps > 1); a single run has no
        # repetition data, so the Reliability dimension shows the honest
        # empty-state instead of a one-sample table.
        reliability = (result["reliability"]
                       if result["repetitions"]["runs"] > 1 else None)
        page, _env = build(
            stereo=stereo, caller=caller, agent=agent,
            trace=trace_obj, assertions=result["assertions"],
            conversation=manifest, rubric=result["rubric"],
            reliability=reliability,
        )
        report_path = os.path.join(args.out, f"report.{fmt}")
        _atomic_write_text(report_path, page)

    if fmt == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(TR.render_summary_text(result), end="")
        if args.out:
            print(f"wrote conversation artifact to {args.out}/", file=sys.stderr)
        if report_path:
            print(f"wrote report to {report_path}", file=sys.stderr)
    return result["exit_code"]


def _cmd_suite_run(args) -> int:
    from . import suite_run as SR

    suite_doc, base_dir = SR.load_suite_file(args.suite_file)

    reg = None
    if not getattr(args, "no_registry", False):
        from .fleet.registry import DEFAULT_HOME, Registry
        reg = Registry(args.registry or DEFAULT_HOME)
    try:
        result = SR.run_suite(
            suite_doc, base_dir,
            agent_id=args.agent, release_id=args.release,
            workspace=args.workspace, registry=reg,
            out_dir=args.out, max_workers=args.parallel,
        )
    finally:
        if reg is not None:
            reg.close()

    report_paths = []
    if args.out:
        os.makedirs(args.out, exist_ok=True)
        md_path = os.path.join(args.out, "suite-report.md")
        html_path = os.path.join(args.out, "suite-report.html")
        json_path = os.path.join(args.out, "suite-run.json")
        _atomic_write_text(md_path, SR.render_report_md(result))
        _atomic_write_text(html_path, SR.render_report_html(result))
        _atomic_write_text(json_path, _errors.safe_json_dumps(result, indent=2) + "\n")
        report_paths = [md_path, html_path, json_path]
    if args.junit:
        _atomic_write_text(args.junit, SR.render_report_junit(result))
        print(f"wrote {args.junit}", file=sys.stderr)

    if args.format == "json":
        payload = {"tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
                   **result}
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(SR.render_summary_text(result), end="")
        for pth in report_paths:
            print(f"wrote {pth}", file=sys.stderr)
        if reg is not None:
            print(f"recorded runs into the fleet registry (workspace "
                  f"{result['workspace']}); browse with `hotato ui -w "
                  f"{result['workspace']}`", file=sys.stderr)
    return result["exit_code"]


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
        import shlex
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


def _cmd_release_compare(args) -> int:
    from . import release_compare as RC

    cmp = RC.compare_releases(
        args.release_a, args.release_b,
        registry_home=args.registry, workspace=args.workspace,
    )
    if args.format == "json":
        payload = {"tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
                   **cmp}
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(RC.render_text(cmp), end="")
    # A comparison always succeeds (exit 0) -- it REPORTS movement, it does not
    # gate a release (use `hotato gate` / a required suite for that). A side with
    # no runs is an honest empty state, not an error.
    return 0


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


def _cmd_scenario_init(args) -> int:
    from . import conversation_test as CT

    name = args.name or "example-scenario"
    text = CT.build_scenario_starter(name, agent=args.agent)
    if os.path.exists(args.out) and not args.force:
        raise ValueError(
            f"{args.out!r} already exists; pass --force to overwrite it, or "
            "choose a new --out"
        )
    _atomic_write_text(args.out, text)
    if args.format == "json":
        payload = {
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "scenario-init", "path": args.out, "scenario_id": name,
            "agent": args.agent,
        }
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(f"wrote a starter conversation-test file: {args.out}")
        print(
            f"next: hotato test run {args.out} --agent {args.agent} "
            "--audio call.wav --trace voice_trace.jsonl "
            "--transcript call.transcript.json --out ./conv-artifact"
        )
    return 0


def _read_head(path: str, limit: int = 4096) -> str:
    """The first few KB of a file, or "" if it cannot be read. Used only to see
    which `kind` a malformed file CLAIMS, so an error message can name the
    right defect; never to decide that a file is valid."""
    try:
        with _errors.open_regular(path, "r", encoding="utf-8",
                                  errors="replace") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def _cmd_scenario_generate(args) -> int:
    from . import scenario_gen as _gen

    if not args.prompt and not args.doc and not args.from_calls:
        raise ValueError("give at least one input: --prompt FILE, --doc FILE "
                         "(repeatable) or --from-calls DIR")
    text = None
    if args.prompt:
        with _errors.open_regular(args.prompt, "r", encoding="utf-8") as fh:
            text = fh.read()
    docs = _gen.read_docs(args.doc or [])
    calls = _gen.read_calls_dir(args.from_calls) if args.from_calls else []
    suite = _gen.generate_suite(text, stack=args.stack, max_scenarios=args.max,
                                docs=docs, calls=calls, prompt_name=args.prompt)
    paths = _gen.write_suite(suite, args.out)
    if args.format == "json":
        scenarios = []
        for p, (_, doc) in zip(paths, suite["scenarios"]):
            gf = doc["generated_from"]
            row = {"path": p, "id": doc["id"],
                   "capability": gf.get("capability"),
                   "failure_mode": gf.get("failure_mode"),
                   "seed": doc["seed"]}
            if gf.get("origin") == "replay":
                row.update({"origin": "replay", "source_file": gf["source_file"],
                            "source_line": None, "goal": gf["goal"]})
            else:
                row.update({"source_file": gf.get("capability_source_file"),
                            "source_line": gf.get("capability_source_line")})
            scenarios.append(row)
        payload = {
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "scenario-generate", "out": args.out,
            "prompt_sha256": suite["prompt_sha256"],
            "inputs_sha256": suite["inputs_sha256"],
            "inputs": suite["inputs"],
            "capabilities": suite["capabilities"],
            "capability_sources": suite["capability_sources"],
            "required_data": suite["required_data"],
            "constraints": suite["refusals"],
            "failure_modes": suite["failure_modes"],
            "scenarios": scenarios,
            "calls": suite["calls"],
            "duplicates_dropped": [
                {"file": c["file"], "duplicate_of": c["duplicate_of"],
                 "goal": c["goal"]}
                for c in suite["calls"] if not c["kept"]],
            "note": "deterministic offline generation from a system prompt, "
                    "product docs and/or caller transcripts; a starting point "
                    "to edit, never a complete suite",
        }
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(_gen.render_text_summary(suite, args.out), end="")
    return 0


def _read_text_arg(path: str) -> str:
    """A file's text, or stdin's for ``-``."""
    if path == "-":
        return sys.stdin.read()
    with _errors.open_regular(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _cmd_generate(args) -> int:
    """``hotato generate --from-prompt FILE|-`` / ``--from-call FILE``."""
    from . import prompt2tests as P

    if bool(args.from_prompt) == bool(args.from_call):
        raise ValueError("give exactly one of --from-prompt FILE|- or "
                         "--from-call FILE")
    if args.from_call:
        doc = P.parse_transcript_text(_read_text_arg(args.from_call))
        replay = P.replay_call(doc, name=args.name, source_id=args.call_id)
        paths = P.write_replay(replay, args.out, force=args.force)
        if args.format == "json":
            print(_errors.safe_json_dumps({
                "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
                "kind": "generate-replay", "origin": "replay", "paths": paths,
                "case": replay["case"], "scenario_id": replay["scenario"]["id"],
                "masked": replay["masked"]}, indent=2))
        else:
            masked = ", ".join(f"{k} {v}" for k, v in replay["masked"].items()) or "nothing"
            print(f"wrote {paths[0]} (case) and {paths[1]} (timed scenario.v1, "
                  f"origin=replay)\nmasked: {masked}\nreview the masked turns and "
                  f"criteria, then: hotato test run {paths[0]} --agent chat:URL")
        return 0
    llm = None
    if args.judge_provider:
        from . import sim_test as ST
        llm = ST.make_llm(args.judge_provider, args.judge_model, args.judge_endpoint,
                          egress_opt_in=args.judge_egress_opt_in)
        llm.preflight()
    tools = P.parse_tools(_read_text_arg(args.tools)) if args.tools else []
    knowledge = P.parse_knowledge(_read_text_arg(p) for p in args.knowledge or [])
    suite = P.generate(_read_text_arg(args.from_prompt), tools=tools,
                       knowledge=knowledge, llm=llm, max_cases=args.max)
    paths = P.write_suite(suite, args.out, force=args.force)
    if args.format == "json":
        print(_errors.safe_json_dumps(dict(
            suite, tool=_errors.TOOL, schema_version=_errors.SCHEMA_VERSION,
            paths=paths), indent=2))
    else:
        print(P.render_text_summary(suite, args.out), end="")
    return 0


def _cmd_import(args) -> int:
    """``hotato import <vendor> FILE|--api``."""
    from . import importers as _imp

    report = _imp.run_import(args.vendor, file=args.file, api=args.api,
                             ids=args.ids, out=args.out, force=args.force,
                             base_url=args.base_url)
    if args.format == "json":
        print(_errors.safe_json_dumps(dict(
            report, tool=_errors.TOOL, schema_version=_errors.SCHEMA_VERSION),
            indent=2))
    else:
        print(_imp.render_summary(report), end="")
    return 0


def _cmd_scenario_validate(args) -> int:
    from . import conversation_test as CT
    from . import scenario as _scn

    path = args.path
    if os.path.isdir(path):
        files = sorted(
            os.path.join(path, f)
            for f in os.listdir(path)
            if f.endswith((".yaml", ".yml", ".json"))
        )
        if not files:
            raise ValueError(
                f"{path!r} contains no conversation-test files "
                "(*.yaml / *.yml / *.json)"
            )
    else:
        files = [path]

    results = []
    all_ok = True
    for f in files:
        try:
            # One directory can hold either unit: a conversation-test, or a
            # hotato.scenario.v1 (what `scenario generate` writes). Dispatch on
            # the doc's own `kind` so validating a generated suite does not
            # need a different command -- the two kinds are disjoint, so this
            # can never change the verdict on an existing file.
            doc = CT.load_conversation_test_file(f)
            results.append(
                {"path": f, "ok": True, "kind": CT.KIND, "id": doc["id"],
                 "agent": doc["agent"]}
            )
        except (ValueError, OSError) as exc:
            try:
                doc = _scn.load_scenario_file(f)
            except (ValueError, OSError) as scn_exc:
                all_ok = False
                # Both readings failed. Report the error from the reading that
                # matches the kind the file CLAIMS, so the message names the
                # real defect rather than "expected kind
                # hotato.conversation-test" on a scenario file with one bad
                # turn. A file claiming neither kind reports the primary error.
                claims_scenario = _scn.KIND in _read_head(f)
                results.append({
                    "path": f, "ok": False,
                    "error": str(scn_exc if claims_scenario else exc),
                })
            else:
                results.append({"path": f, "ok": True, "kind": _scn.KIND,
                                "id": doc["id"], "agent": None})

    if args.format == "json":
        print(_errors.safe_json_dumps(
            {"tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
             "kind": "scenario-validate", "ok": all_ok, "results": results},
            indent=2,
        ))
    else:
        for r in results:
            if r["ok"] and r.get("agent"):
                print(f"OK    {r['path']}  (id={r['id']}, agent={r['agent']})")
            elif r["ok"]:
                print(f"OK    {r['path']}  (id={r['id']}, kind={r['kind']})")
            else:
                print(f"BAD   {r['path']}  -- {r['error']}")
        print(f"{sum(1 for r in results if r['ok'])}/{len(results)} valid")
    # exit 2 (unusable input) when any file is malformed -- mirrors the CLI's
    # usage-error convention and `assert`'s up-front validation posture.
    return 0 if all_ok else 2


def _render_conversation_verify_text(v: dict) -> str:
    head = "VERIFIED" if v["ok"] else "REFUSED"
    lines = [f"conversation {v['conversation_id']}: {head}"]
    if v["verified"]:
        lines.append(f"  verified: {', '.join(v['verified'])}")
    for m in v["mismatches"]:
        lines.append(
            f"  MISMATCH {m['artifact']} ({m['path']}): expected "
            f"{m['expected'][:12]}..., got {m['actual'][:12]}..."
        )
    for m in v["missing"]:
        loc = f" ({m['path']})" if m.get("path") else ""
        lines.append(f"  MISSING  {m['artifact']}{loc}: {m.get('reason', '')}")
    for u in v.get("unbound", []):
        lines.append(f"  UNBOUND  {u['artifact']}: {u.get('reason', '')}")
    lines.append(f"  {v['reason']}")
    return "\n".join(lines) + "\n"


def _cmd_conversation_verify(args) -> int:
    from . import conversation as CV

    verdict = CV.verify(args.dir)
    if args.format == "json":
        print(_errors.safe_json_dumps(verdict, indent=2))
    else:
        print(_render_conversation_verify_text(verdict), end="")
    # A digest mismatch / missing child is a REFUSAL (exit 2): a tampered or
    # absent artifact is refused, never silently accepted.
    return 2 if verdict["refused"] else 0


def _resolve_scenario_ref(ref):
    """Resolve a positional simulate reference to a scenario file path. A real
    file on disk is used as-is; otherwise, if ``ref`` is a curated pack scenario
    NAME, it resolves to the packaged scenario file. A path always wins (the pack
    is consulted only when the path does not exist), so a local scenario file is
    never shadowed by a pack name. Any other value is returned unchanged so the
    normal file loader raises its usual not-found / usage error."""
    if not ref or os.path.exists(ref):
        return ref
    from . import simulate_pack as _pack

    if _pack.is_pack_name(ref):
        return _pack.scenario_path(ref)
    return ref


def _cmd_simulate_list(args) -> int:
    """List the curated, seeded simulate packs and exit: the persona pack and
    the versioned red-team probe pack. Each entry is a hotato.scenario.v1 the
    deterministic scripted caller renders into a labelled origin=simulated
    conversation; a fixed (scenario, seed) is byte-identical. A red-team probe
    names the `hotato assert packs` entry that scores the agent's reply. Run one
    with `hotato simulate <name>`."""
    from . import simulate_pack as _pack

    packs = []
    for pid in _pack.pack_names():
        manifest = _pack.load_manifest(pid)
        entries = [dict(e, pack=pid) for e in _pack.list_entries(pid)]
        packs.append({"pack": pid, "version": manifest.get("version"),
                      "count": len(entries), "scenarios": entries})
    every = [e for p in packs for e in p["scenarios"]]
    if args.format == "json":
        payload = {
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "simulate-pack",
            "count": len(every),
            "packs": packs,
            "scenarios": every,
        }
        print(_errors.safe_json_dumps(payload, indent=2))
        return 0
    print(
        "each renders a deterministic origin=simulated caller (never real); a "
        "fixed (scenario, seed) is byte-identical"
    )
    for p in packs:
        width = max((len(e["name"]) for e in p["scenarios"]), default=0)
        print(
            f"hotato simulate pack: {p['pack']} v{p['version']} -- "
            f"{p['count']} curated scenario(s)"
        )
        for e in p["scenarios"]:
            cat = e.get("category", "")
            print(
                f"  {e['name']:<{width}}  [{cat}] seed={e.get('seed')}  "
                f"{e.get('title', '')}"
            )
            tests = e.get("tests")
            if tests:
                print(f"      {tests}")
            if e.get("assert_pack"):
                print(
                    f"      assert pack: {e['assert_pack']} "
                    f"(hotato assert run --pack {e['assert_pack']})"
                )
    print("run one with: hotato simulate <name> --out ./sim")
    return 0


def _cmd_simulate_init(args) -> int:
    """Write a MINIMAL valid scenario.v1 the user can simulate immediately -- the
    onboarding path for a fresh install. It writes a hotato.scenario.v1 doc (the
    schema `simulate` consumes), NOT the conversation-test file `hotato scenario
    init` writes, so `hotato simulate --init X && hotato simulate X` runs end to
    end. The scenario id is derived from the filename stem."""
    from . import scenario as _scn

    path = args.init
    if os.path.exists(path) and not args.force:
        raise ValueError(
            f"{path!r} already exists; pass --force to overwrite it, or choose "
            "a new --init PATH"
        )
    stem = os.path.basename(path)
    for suf in (".json", ".yaml", ".yml"):
        if stem.endswith(suf):
            stem = stem[: -len(suf)]
            break
    if stem.endswith(".scenario"):
        stem = stem[: -len(".scenario")]
    scenario_id = stem or "demo"
    _atomic_write_text(path, _scn.build_starter(scenario_id))
    if args.format == "json":
        payload = {
            "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
            "kind": "simulate-init", "path": path, "scenario_id": scenario_id,
        }
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(f"wrote a minimal simulate scenario ({scenario_id}): {path}")
        print(f"next: hotato simulate {path} --out ./sim")
    return 0


def _cmd_simulate(args) -> int:
    from . import scenario as _scn
    from . import simulate as SIM

    # Onboarding paths, handled before anything loads a file: --list prints the
    # curated pack; --init writes a minimal scenario the user can simulate
    # immediately; --example renders the scenario bundled inside the package (a
    # runnable demo from a bare install).
    if getattr(args, "list_pack", False):
        return _cmd_simulate_list(args)
    if args.init is not None:
        return _cmd_simulate_init(args)
    if args.example:
        if args.scenario or args.matrix:
            raise ValueError(
                "--example renders the scenario bundled with the package; do "
                "not also pass a scenario file or --matrix"
            )
        args.scenario = _scn.example_scenario_path()

    # --chat is the live chat-agent driver: one scripted plan, driven once.
    # Refuse the offline multi-run flags with it rather than silently ignore.
    if args.chat is not None:
        if args.matrix:
            raise ValueError(
                "--chat drives ONE live chat conversation; --matrix is the "
                "offline variation-matrix renderer -- pass one or the other"
            )
        if args.repetitions is not None:
            raise ValueError(
                "--repetitions applies to the offline renderer; --chat "
                "drives the scripted turn plan once"
            )

    if getattr(args, "audio", False):
        if args.chat is not None or args.matrix:
            raise ValueError(
                "--audio renders the offline scripted runs; it does not combine "
                "with --chat or --matrix")
        if not args.out:
            raise ValueError("--audio writes caller.wav into each run folder; "
                             "pass --out DIR")

    # --matrix switches to the parallel scenario-matrix runner. --conversation-test
    # / --parallel are matrix-only; refuse them in single-run mode rather than
    # silently ignore them.
    if args.matrix:
        if args.scenario:
            raise ValueError(
                "pass the scenario to --matrix OR as the positional argument, "
                "not both"
            )
        return _cmd_simulate_matrix(args)
    if args.conversation_test is not None or args.parallel is not None:
        raise ValueError(
            "--conversation-test / --parallel apply to --matrix mode only"
        )
    if not args.scenario:
        raise ValueError(
            "provide a scenario file (positional) or a curated pack scenario "
            "NAME (see `hotato simulate --list`), or --matrix <scenario.yaml> "
            "to run the whole variation matrix"
        )

    # A positional that is not a file on disk but IS a curated pack NAME resolves
    # to the packaged scenario file; a real file always wins (only consulted when
    # the path does not exist), so a local scenario is never shadowed by a name.
    args.scenario = _resolve_scenario_ref(args.scenario)
    doc = _scn.load_scenario_file(args.scenario)
    # --seed folds into the base seed (so derived per-run seeds shift with it);
    # --repetitions overrides the matrix repetition count (or sets it for a
    # matrix-less scenario). Both leave the transcript byte-stable for a fixed
    # (scenario, seed): a SEEDED REPLAY is byte-identical, never "the model is
    # deterministic".
    if args.seed is not None:
        doc = {**doc, "seed": args.seed}
    # --chat: drive the loaded (seed-folded) scripted plan at the live chat
    # agent instead of the offline renderer.
    if args.chat is not None:
        return _cmd_simulate_chat(args, doc)
    if args.repetitions is not None:
        vm = dict(doc.get("variation_matrix") or {})
        vm["repetitions"] = args.repetitions
        doc = {**doc, "variation_matrix": vm}

    runs = SIM.expand(doc)
    # A single run takes the explicit --seed (or the scenario seed) directly, so
    # `simulate s.json --seed 5` uses 5; multi-run expansions keep their
    # deterministic per-variation seeds.
    if len(runs) == 1:
        runs[0]["seed"] = args.seed if args.seed is not None else int(doc.get("seed", 0))

    # A DETERMINISTIC replay's manifest created_at defaults to a reproducible
    # instant (SOURCE_DATE_EPOCH-style, never the wall clock), matching the
    # --matrix path and write_conversation, so the documented
    # `hotato simulate <name> --out DIR` writes a byte-identical bundle every
    # run. --created-at (or $SOURCE_DATE_EPOCH) pins the timestamp explicitly.
    created_at = SIM.deterministic_created_at(args.created_at)

    run_records = []
    verdicts = []
    invalid = 0
    audio_renderer = None
    if getattr(args, "audio", False):
        from . import simulate_audio as _sa
        audio_renderer = _sa.CallerAudioRenderer(
            engine=args.tts, sample_rate=args.audio_rate,
            noise_dir=args.noise_dir, piper_voices=args.piper_voices,
            augment_backend=args.augment_backend)
    try:
        invalid = _simulate_runs(args, runs, created_at, audio_renderer,
                                 run_records, verdicts)
    finally:
        if audio_renderer is not None:
            audio_renderer.close()
    return _finish_simulate(args, doc, run_records, verdicts, invalid)


def _simulate_runs(args, runs, created_at, audio_renderer, run_records,
                   verdicts) -> int:
    """Render, validate and (with --out) write each run; with --audio also
    voice it. Returns the SIMULATOR_INVALID count."""
    from . import simulate as SIM
    single = len(runs) == 1
    invalid = 0
    for i, run in enumerate(runs):
        rendered = SIM.render(run["scenario"], run["seed"])
        verdict = SIM.validate_simulation(run["scenario"], rendered)
        verdicts.append(verdict)
        if not verdict["ok"]:
            invalid += 1
        out_dir = None
        conversation_id = None
        if args.out:
            out_dir = args.out if single else os.path.join(
                args.out, f"{rendered['scenario_id']}-{i:03d}")
            manifest = SIM.write_artifact(
                rendered, out_dir, created_at=created_at,
                agent_id=args.agent, conversation_id=None)
            conversation_id = manifest["conversation_id"]
        record = {
            "index": i,
            "seed": run["seed"],
            "variation": run.get("variation"),
            # EVERY produced conversation is labelled origin=simulated -- never
            # real, and never merged into a real bucket.
            "origin_kind": rendered["origin"]["kind"],
            "content_hash": rendered["content_hash"],
            "conversation_id": conversation_id,
            "out": out_dir,
            "simulation": verdict,
        }
        if audio_renderer is not None and out_dir:
            arec = audio_renderer.render_to_dir(rendered, run["scenario"], out_dir)
            record["audio"] = {
                "wav": os.path.join(out_dir, arec["wav"]),
                "pcm_sha256": arec["pcm_sha256"],
                "voice": arec["voice"]["engine"] + ":" + arec["voice"]["id"],
                "sample_rate": arec["sample_rate"],
                "duration_sec": arec["duration_sec"],
                "effects": arec["effects"],
            }
        run_records.append(record)
    return invalid


def _finish_simulate(args, doc, run_records, verdicts, invalid) -> int:
    from . import simulate as SIM
    reliab = SIM.reliability([v["ok"] for v in verdicts])
    # SIMULATOR_INVALID is a broken FIXTURE (exit 1), never an agent PASS/FAIL.
    exit_code = 1 if invalid else 0

    payload = {
        "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
        "kind": "simulate", "scenario_id": doc["id"],
        "origin_kind": "simulated", "runs": run_records,
        "reliability": reliab, "invalid_count": invalid,
        "all_simulated": all(r["origin_kind"] == "simulated" for r in run_records),
        "exit_code": exit_code,
    }
    if args.format == "json":
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(_render_simulate_text(payload), end="")
        if args.out:
            print(f"wrote {len(run_records)} simulated artifact(s) under "
                  f"{args.out}/", file=sys.stderr)
    return exit_code


def _render_simulate_text(p: dict) -> str:
    lines = [
        f"hotato simulate: {p['scenario_id']} -- {len(p['runs'])} run(s), "
        "origin=simulated (never real)"
    ]
    for r in p["runs"]:
        sim = r["simulation"]
        mark = "ok" if sim["ok"] else sim["status"]
        loc = f"  -> {r['out']}" if r["out"] else ""
        lines.append(
            f"  run {r['index'] + 1}: seed={r['seed']} "
            f"{r['content_hash'][:12]} sim={mark}{loc}"
        )
        if r.get("audio"):
            a = r["audio"]
            fx = ", ".join(a["effects"]) or "no channel effects"
            lines.append(
                f"      audio: {a['wav']} ({a['voice']}, {a['sample_rate']} Hz, "
                f"{a['duration_sec']:.1f} s; {fx}) synthetic")
        if not sim["ok"]:
            lines.append(f"      {sim['reason']}")
    rel = p["reliability"]
    lines.append(
        f"reliability: pass@1={rel['pass_at_1']:.3f} "
        f"pass@k={rel['pass_at_k']:.3f} pass^k={rel['pass_caret_k']:.3f} "
        f"(n={rel['n']})"
    )
    lines.append(f"  {rel['note']}")
    return "\n".join(lines) + "\n"


def _cmd_simulate_chat(args, doc) -> int:
    """``hotato simulate <scenario> --chat URL``: drive the scripted caller
    turn plan at the user's chat agent over HTTP (localhost by default; a
    non-local URL needs --egress-opt-in) and write the timestamped transcript
    ``hotato investigate --transcript`` consumes, with origin=simulated
    provenance. The next step is printed on both surfaces."""
    import shlex

    from . import chat_sim as _chat

    result = _chat.drive_chat(
        doc, int(doc.get("seed", 0)), args.chat,
        egress_opt_in=args.egress_opt_in,
    )
    out_dir = args.out or ".hotato"
    path = _chat.write_transcript(result, out_dir)
    payload = {
        "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
        "kind": _chat.CHAT_KIND, "scenario_id": result["scenario_id"],
        "seed": result["seed"], "chat_url": result["url"],
        "conversation_id": result["conversation_id"],
        # The caller side is the scripted simulator's (origin=simulated,
        # never real); the agent text is the user's own agent's replies.
        "origin_kind": result["origin"]["kind"],
        "turns": result["turns"],
        "transcript_path": path,
        "next": f"hotato investigate --transcript {shlex.quote(path)}",
        "exit_code": 0,
    }
    if args.format == "json":
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(_render_simulate_chat_text(payload), end="")
    return 0


def _render_simulate_chat_text(p: dict) -> str:
    lines = [
        f"hotato simulate --chat: {p['scenario_id']} -- "
        f"{len(p['turns'])} scripted turn(s) driven at {p['chat_url']}, "
        "origin=simulated (never real)"
    ]
    for t in p["turns"]:
        lines.append(
            f"  turn {t['turn_index'] + 1}: reply latency {t['latency_ms']}ms "
            f"(measured)  caller {t['caller_start']:.3f}-{t['caller_end']:.3f}s "
            f"-> agent {t['agent_start']:.3f}-{t['agent_end']:.3f}s"
        )
    lines.append(f"transcript: {p['transcript_path']}")
    lines.append(f"next: {p['next']}")
    return "\n".join(lines) + "\n"


def _cmd_simulate_matrix(args) -> int:
    from . import conversation_test as _ct
    from . import scenario as _scn
    from . import simulate as SIM

    # A curated pack NAME resolves to its packaged scenario file (a real file
    # always wins); so `hotato simulate --matrix <name>` runs a pack scenario's
    # whole variation matrix too.
    args.matrix = _resolve_scenario_ref(args.matrix)
    doc = _scn.load_scenario_file(args.matrix)
    # --seed folds into the base seed (per-run seeds shift with it); --repetitions
    # overrides the matrix repetition count. Both keep the summary byte-stable for
    # a fixed (scenario, seed): same scenario -> same seeds -> byte-identical.
    if args.seed is not None:
        doc = {**doc, "seed": args.seed}
    if args.repetitions is not None:
        vm = dict(doc.get("variation_matrix") or {})
        vm["repetitions"] = args.repetitions
        doc = {**doc, "variation_matrix": vm}

    ct = (_ct.load_conversation_test_file(args.conversation_test)
          if args.conversation_test else None)

    # --created-at (if any) pins the manifest timestamp; omitted, run_matrix uses
    # a reproducible SOURCE_DATE_EPOCH-style default (never the wall clock) so a
    # seeded --matrix run writes byte-identical conversation.json.
    summary = SIM.run_matrix(
        doc, conversation_test=ct, out_dir=args.out, max_workers=args.parallel,
        created_at=args.created_at,
    )

    if args.format == "json":
        payload = {"tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
                   **summary}
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(_render_matrix_text(summary), end="")
        if args.out:
            print(f"wrote {summary['counts']['runs']} simulated artifact(s) "
                  f"under {args.out}/", file=sys.stderr)
    return summary["exit_code"]


def _render_matrix_text(s: dict) -> str:
    c = s["counts"]
    lines = [
        f"hotato simulate --matrix: {s['scenario_id']} -- {c['runs']} run(s) "
        f"across {len(s['variation_cells'])} variation cell(s), "
        "origin=simulated (never real)"
    ]
    if s["scored"]:
        lines.append(
            f"scored against conversation-test {s['conversation_test_id']} "
            f"(inconclusive_policy={s['inconclusive_policy']})"
        )
    else:
        lines.append("no conversation-test scored (simulations only)")
    lines.append(
        f"valid: {c['valid']}  simulator_invalid: {c['simulator_invalid']} "
        "(bucketed separately, never an agent PASS/FAIL)"
    )
    # ATTRIBUTABLE per-variation reliability -- one line per cell, never blended.
    lines.append("per-variation reliability (never blended):")
    for cell in s["variation_cells"]:
        v = cell["cell"]
        rel = cell["reliability"]
        extra = ""
        if v.get("variables"):
            extra += " vars=" + ",".join(
                f"{k}={v['variables'][k]}" for k in sorted(v["variables"]))
        if v.get("path"):
            extra += " path=" + ">".join(v["path"])
        lines.append(
            f"  [{v['locale']} rate={v['speaking_rate']} noise={v['noise']} "
            f"behavior={v['behavior']}{extra}] "
            f"pass@1={rel['pass_at_1']:.3f} pass@k={rel['pass_at_k']:.3f} "
            f"pass^k={rel['pass_caret_k']:.3f} (n={rel['n']})"
        )
    rel = s["reliability"]
    lines.append(
        f"scenario reliability [{s['reliability_basis']}]: "
        f"pass@1={rel['pass_at_1']:.3f} pass@k={rel['pass_at_k']:.3f} "
        f"pass^k={rel['pass_caret_k']:.3f} (n={rel['n']})"
    )
    lines.append(f"  {s['reliability_note']}")
    if s["simulator_invalid"]:
        lines.append("SIMULATOR_INVALID (broken fixtures, never agent PASS/FAIL):")
        for r in s["simulator_invalid"]:
            lines.append(f"  {r['run_id']} seed={r['seed']}: {r['reason']}")
    return "\n".join(lines) + "\n"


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


def _cmd_autopsy(args) -> int:
    from . import autopsy as _autopsy

    if getattr(args, "demo", False) and not args.recording:
        # The stereo call shipped inside the wheel. Resolved through the
        # existing helper rather than a second path of our own: one resolver
        # for the bundled audio, so it cannot drift from `investigate --demo`.
        from . import investigate as _investigate

        args.recording = _investigate.demo_recording_path()
        print(f"check --demo: the call bundled in this install\n"
              f"  {args.recording}", file=sys.stderr)
    if not args.recording:
        # The zero-config greeting, not an error: the usage line plus the one
        # command to try on the bundled rendered example call.
        print(_autopsy.quick_start_text())
        return 0
    if os.path.isdir(args.recording):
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
    result, html_str = _autopsy.run_autopsy(
        args.recording, cost_config=cost_config, trace=trace_vt,
        embed_audio=not getattr(args, "no_audio", False),
        stack=getattr(args, "stack", None),
        caller_channel=args.caller_channel, agent_channel=args.agent_channel,
        channel_explicit=getattr(args, "channel_explicit", False))
    report_dir = os.path.dirname(result["report_path"])
    if report_dir:
        os.makedirs(report_dir, exist_ok=True)
    _atomic_write_text(result["report_path"], html_str)
    # The persisted envelope next to the HTML: content-addressed and
    # deterministic (the measured facts, minus the cost-rendering layer), the
    # offline store `hotato pin apx-...#N` resolves.
    _atomic_write_json(result["envelope_path"], _autopsy.envelope_dict(result))
    out_copy = getattr(args, "out", None)
    if out_copy:
        # `check --demo --out PATH` (the only --out that reaches here: a WAV
        # with --out is folded to the report path first). The canonical copy
        # under hotato-output/ stays, since `hotato pin` resolves from there.
        if os.path.isdir(out_copy) or out_copy.endswith(("/", os.sep)):
            out_copy = os.path.join(out_copy, os.path.basename(result["report_path"]))
        out_dir = os.path.dirname(out_copy)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        _atomic_write_text(out_copy, html_str)
        print(f"check: report also written to {out_copy}", file=sys.stderr)
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_autopsy.render_text(result))
    if otel_export:
        _otel_export_result(result, args)
    return _fail_on_exit(args, result["summary"])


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
        args.recording, cost_config=cost_config)
    prior_runs = _scanfolder.persist_run(result, calls_raw)
    result["prior_runs"] = prior_runs
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        for c in sorted(result["calls"], key=lambda c: c["source"]):
            if c["critical"]:
                verdict = "CRITICAL"
            elif c["warning"]:
                verdict = "WARNING"
            else:
                verdict = "clean"
            n = c["incidents"]
            print(f"  {'[' + verdict + ']':<10} {c['source']}  "
                  f"{c['critical']} critical, {c['warning']} warning "
                  f"({n} incident{'s' if n != 1 else ''})")
        for r in result["refused"]:
            print(f"  {'[refused]':<10} {r['file']}  {r['reason']}")
        counts = result["counts"]
        crit = result["incidents"]["critical"]
        warn = result["incidents"]["warning"]
        clean = sum(1 for c in result["calls"]
                    if not c["critical"] and not c["warning"])
        print(f"hotato check: {counts['scanned']} calls, "
              f"{counts['analyzed']} analyzed, {counts['refused']} refused; "
              f"{clean} clean, {crit} critical and {warn} warning incidents")
        print(f"  report: {result['report_path']}")
    if getattr(args, "fail_on", None) and result["refused"]:
        # A gate that could not analyse a file must not pass: exit 2 (unusable
        # input), naming each file, even when the others are clean.
        for r in result["refused"]:
            print(f"hotato check: --fail-on {args.fail_on}: could not analyse "
                  f"{r['file']} ({r['reason']})", file=sys.stderr)
        return 2
    return _fail_on_exit(args, result["incidents"])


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
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_pincmd.render_text(result))
    return 0


def _monitor_dest(args):
    from . import monitor as _monitor

    return _monitor.Destinations(
        slack_url=args.slack_webhook_url,
        pagerduty_key=args.pagerduty_routing_key,
        webhook_url=args.webhook_url,
        teams_url=args.teams_webhook_url,
        email_to=args.email_to,
        report_url_base=getattr(args, "report_url_base", None))


def _cmd_monitor_run(args) -> int:
    from . import monitor as _monitor

    return _monitor.run_monitor(
        args.stack, every=args.every, once=args.once, rules_path=args.rules,
        store=args.store, api_key=args.api_key, allow_mono=args.allow_mono,
        since=args.since, limit=args.limit, dest=_monitor_dest(args),
        fmt=args.format, sessions=args.sessions,
        account_sid=args.account_sid, auth_token=args.auth_token,
        agent_id=args.agent_id, model_id=args.model_id)


def _cmd_monitor_test_alert(args) -> int:
    from . import monitor as _monitor

    return _monitor.run_test_alert(args.rules, dest=_monitor_dest(args),
                                   fmt=args.format)


def _cmd_monitor_pin(args) -> int:
    from . import monitor as _monitor
    from . import pincmd as _pincmd

    result = _monitor.run_monitor_pin(
        args.call_id, store=args.store, incident=args.incident,
        out_dir=args.out, expect=args.expect, contract_id=args.contract_id,
        reviewer=args.reviewer, force=args.force)
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_pincmd.render_text(result))
    return 0


def _cmd_monitor_promote(args) -> int:
    from . import monitor as _monitor

    result = _monitor.run_monitor_promote(
        store=args.store, out_dir=args.out, call_ids=args.call,
        since=args.since, dry_run=args.dry_run, reviewer=args.reviewer)
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_monitor.render_promote_text(result))
    return 1 if result["counts"]["refused"] else 0


def _cmd_monitor_trends(args) -> int:
    from . import monitor_trends as _trends

    model = _trends.build_monitor_trends(args.store, days=args.days,
                                         end=args.end, agent=args.agent)
    if args.format == "json":
        print(_errors.safe_json_dumps(model, indent=2))
    else:
        print(_trends.render_trends_text(model))
    return 0


def _cmd_monitor_alerts(args) -> int:
    from . import monitor_trends as _trends

    model = _trends.build_monitor_alerts(
        args.store, limit=args.limit, rule=args.rule,
        state=args.state.upper() if args.state else None)
    if args.format == "json":
        print(_errors.safe_json_dumps(model, indent=2))
    else:
        print(_trends.render_alerts_text(model))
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
    previous = None
    if args.against is not None:
        # Resolved before the run's own work so an unusable --against is a
        # clean exit 2 with nothing written.
        previous = _scangate.load_previous(args.against,
                                           min_gap_sec=args.min_gap)
    result, calls_raw = _scanfolder.run_scan_folder(
        args.directory, cost_config=cost_config, min_gap_sec=args.min_gap,
        caller_channel=args.caller_channel, agent_channel=args.agent_channel,
        channel_explicit=getattr(args, "channel_explicit", False))
    gate = None
    if previous is not None:
        gate = _scangate.compare_runs(
            result["calls"], previous[0], previous[1],
            tolerance_sec=tolerance, current_policy_sha=result["policy_sha"])
    # The per-call autopsy artifacts the worst-calls ranking links to (and
    # the envelopes `hotato pin` resolves), the folder report, and the
    # content-addressed summary envelope (its recorded_at provenance stamped
    # once; a re-run of unchanged content leaves the stored file untouched)
    # -- the same persistence the platform health commands reuse.
    prior_runs = _scanfolder.persist_run(result, calls_raw)
    result["prior_runs"] = prior_runs
    if gate is not None:
        result["gate"] = gate
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_scanfolder.render_text(result, prior_runs))
        if gate is not None:
            print(_scangate.render_text(gate))
    if gate is not None and args.fail_on_worse and gate["result"] == "worse":
        return 1
    return 0


def _healthcmd_labels() -> dict:
    from . import healthcmd as _healthcmd

    return dict(_healthcmd.HEALTH_LABELS)


def _cmd_platform_health(args) -> int:
    from . import healthcmd as _healthcmd

    return _healthcmd.run_health(
        args.stack,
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

    if args.directory is not None and args.stereo:
        raise ValueError(
            "pass either a directory (the folder health report) or "
            "--stereo WAV (one recording's candidate moments), not both."
        )
    if args.directory is not None:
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
        min_gap_sec=args.min_gap,
    )
    if args.out:
        # The file gets EVERY candidate; --top caps only the stdout listing.
        _atomic_write_json(args.out, result)
        print(
            f"wrote {result['total_candidates']} candidates to {args.out}",
            file=sys.stderr,
        )
    if args.format == "json":
        capped = dict(result)
        if args.top > 0:
            capped["candidates"] = result["candidates"][:args.top]
        capped["shown"] = len(capped["candidates"])
        print(_errors.safe_json_dumps(capped, indent=2))
    else:
        print(_scan.render_text(result, top=args.top))
    return 0


def _cmd_trust(args) -> int:
    from . import trust as _trust

    report = _trust.trust_report(
        args.stereo,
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
        capped["shown"] = len(capped["candidates"])
        text = _errors.safe_json_dumps(capped, indent=2)
        if args.out:
            _atomic_write_text(args.out, text + "\n")
            print(f"wrote ranked candidates JSON to {args.out}", file=sys.stderr)
        print(text)
        return 0
    # Default: the self-contained HTML dashboard with the hear-the-bug player.
    out = args.out or "hotato-analyze.html"
    html_str = _analyze.build_dashboard_html(
        aggregate, per_file, top=args.top, audio_top=args.audio_top,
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
    if not args.no_open:
        _try_open(out)
    return 0


def _cmd_ingest(args) -> int:
    from . import ingest as _ingest

    return _ingest.run_ingest(
        args.stack,
        event=args.event,
        call_id=args.call_id,
        recording_sid=args.recording_sid,
        caller_channel=args.caller_channel,
        agent_channel=args.agent_channel,
        allow_mono=args.allow_mono,
        out=args.out,
        fmt=args.format,
        top=args.top,
        min_gap=args.min_gap,
        stereo=args.stereo,
        caller=args.caller,
        agent=args.agent,
        keep=args.keep,
    )


def _cmd_init_webhook(args) -> int:
    from . import initcmd as _initcmd

    result = _initcmd.scaffold_webhook(
        args.stack, args.target, args.out, force=args.force,
    )
    if args.format == "json":
        print(_errors.safe_json_dumps(result, indent=2))
    else:
        print(_initcmd.render_text(result), end="")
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
            or getattr(args, "dry_run", False) or not getattr(args, "agents", False))
    if wire:
        from . import initwire as _initwire

        result = _initwire.run_init(
            args.out, stack=args.wire_stack, ci=args.wire_ci,
            agents=args.agents, dry_run=args.dry_run,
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


def _cmd_issue_create(args) -> int:
    from . import issuecmd as _issue

    # An explicit --repo is required for BOTH the dry run (it names the repo in
    # the rendered command) and the create. Missing it is a clean usage error
    # (exit 2), never a guessed target.
    if not args.repo:
        raise ValueError(
            "--repo OWNER/REPO is required: hotato issue create sweep.json "
            "--repo owner/repo"
        )
    # The SAME parser hotato fixture promote uses (a missing file, a non-JSON
    # file, or a foreign JSON is refused with the honest reason). The promote
    # refs read this file by name, so the ref in the issue resolves exactly
    # like a ref on the command line.
    doc = _issue.load_sweep_result(args.sweep_json)
    report_ref = os.path.basename(args.sweep_json)
    env = _issue.build_issue(
        doc, report_ref=report_ref, repo=args.repo, top=args.top,
        labels=args.label or [],
    )

    if not args.yes:
        # DEFAULT = dry run: print the rendered body and the exact command,
        # create nothing. gh is never invoked on this path.
        if args.format == "json":
            payload = dict(env)
            payload["dry_run"] = True
            payload["created"] = False
            print(_errors.safe_json_dumps(payload, indent=2))
        else:
            print(env["body"])
            print()
            print("Dry run: nothing was created. Re-run with --yes to create "
                  "the issue with this exact command:")
            print(f"  {env['gh_command_display']}")
        return 0

    # --yes + --repo: the one place this shells out. A missing gh binary raises
    # FileNotFoundError -> the standard exit-2 structured error; a non-zero gh
    # exit is surfaced as a clean usage error with gh's own message.
    rc, out, err = _issue.create_via_gh(env["gh_command"], env["body"])
    if rc != 0:
        detail = (err or out).strip()
        raise ValueError(
            f"gh issue create failed (exit {rc})"
            + (f": {detail}" if detail else ".")
        )
    url = out.strip()
    if args.format == "json":
        payload = dict(env)
        payload["dry_run"] = False
        payload["created"] = True
        payload["issue_url"] = url
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(env["body"])
        print()
        print(f"created issue: {url}" if url else "created the issue.")
    return 0


def _cmd_pr_create(args) -> int:
    from . import prcmd as _pr

    # An explicit --repo, --fixtures, and --title are required for BOTH the dry
    # run (they name the repo, the files, and the PR title in the rendered
    # commands) and the create. A missing one is a clean usage error (exit 2),
    # never a guessed value.
    if not args.repo:
        raise ValueError(
            "--repo OWNER/REPO is required: hotato pr create --fixtures "
            "tests/hotato --repo owner/repo --title 'Add turn-taking fixtures'"
        )
    if not args.fixtures:
        raise ValueError(
            "--fixtures DIR is required: point it at the fixtures directory "
            "hotato fixture promote wrote (with scenarios/ and audio/), e.g. "
            "--fixtures tests/hotato, or at the <id>.hotato contract bundle "
            "hotato investigate label wrote (or a directory of them)"
        )
    if not args.title:
        raise ValueError(
            "--title is required: a short pull request title, e.g. --title "
            "'Add turn-taking regression fixtures'"
        )
    # Filesystem read only (the scenarios or contract.json off disk); the
    # rendering below is a pure, offline function. --fixtures accepts BOTH
    # artifact shapes hotato produces -- a fixtures directory (scenarios/ +
    # audio/) and a <id>.hotato contract bundle (or a directory of them) --
    # detected by shape, never a flag. A directory that is neither, or a
    # fixture whose audio is missing, is refused with the honest reason.
    bundle_dirs = _pr.contract_bundle_dirs(args.fixtures)
    if bundle_dirs:
        contracts = _pr.load_contracts(bundle_dirs)
        env = _pr.build_contract_pr(
            contracts, contracts_src=args.fixtures, repo=args.repo,
            title=args.title, branch=args.branch, base=args.base,
        )
    else:
        fixtures = _pr.load_fixtures(args.fixtures)
        env = _pr.build_pr(
            fixtures, fixtures_dir=args.fixtures, repo=args.repo,
            title=args.title, branch=args.branch, base=args.base,
        )

    if not args.yes:
        # DEFAULT = dry run: print the rendered body and the exact commands,
        # change nothing. Neither git nor gh is invoked on this path.
        if args.format == "json":
            payload = dict(env)
            payload["dry_run"] = True
            payload["created"] = False
            print(_errors.safe_json_dumps(payload, indent=2))
        else:
            print(env["body"])
            print()
            print("Dry run: nothing was created. Re-run with --yes to cut the "
                  "feature branch, commit the changes, push, and open the PR "
                  "with these exact steps:")
            for disp in env.get("stage_copies_display") or []:
                print(f"  {disp}")
            for disp in env["git_commands_display"]:
                print(f"  {disp}")
            print(f"  {env['gh_command_display']}")
        return 0

    # --yes + --repo: the one place this touches the filesystem and shells
    # out. A contract bundle is first copied byte-identical to its
    # tests/hotato/contracts/ path (untracked files carry across the branch
    # cut, so the copy lands on the new feature branch); the fixtures path has
    # no copies. A missing git/gh binary raises FileNotFoundError -> the
    # standard exit-2 structured error; a non-zero git or gh exit is surfaced
    # as a clean usage error with the command's own message. The change lands
    # on a NEW feature branch (never the default branch directly) and the push
    # is never a force-push.
    _pr.stage_bundle_copies(env.get("stage_copies") or [])
    outcome = _pr.create_via_git_gh(
        env["git_commands"], env["gh_command"], env["body"],
    )
    if not outcome["ok"]:
        detail = (outcome["stderr"] or outcome["stdout"]).strip()
        raise ValueError(
            f"{outcome['failed_command']} failed (exit {outcome['returncode']})"
            + (f": {detail}" if detail else ".")
        )
    url = outcome["pr_url"]
    if args.format == "json":
        payload = dict(env)
        payload["dry_run"] = False
        payload["created"] = True
        payload["pr_url"] = url
        print(_errors.safe_json_dumps(payload, indent=2))
    else:
        print(env["body"])
        print()
        print(f"created pull request: {url}" if url
              else "created the pull request.")
    return 0


_DEMO_HEADER = "hotato demo: bundled calls an agent fails"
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
    out = args.out or "hotato-demo-report.html"

    env = _report.write_report(
        out,
        fmt="html",
        suite=SUITE_ID,
        stack="generic",
        scenarios_dir=scenarios_dir,
        audio_dir=audio_dir,
        embed_audio=True,
    )

    if args.format == "json":
        # stdout stays the pure machine envelope; the report path goes to stderr.
        _emit(env, "json")
        print(f"report: {out}", file=sys.stderr)
    else:
        print(_DEMO_HEADER)
        _emit(env, "text")
        print(_DEMO_NOTE)
        print(f"report: {out}")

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
        # Top-level commands carry their surface classification: the canonical
        # spelling (public commands at the top level, everything else under
        # ``hotato lab``) and, for lab commands, the pre-1.17 top-level
        # spelling that keeps working as a compat alias. Nested subcommands
        # inherit the surface of their top-level parent.
        if name in _PUBLIC_SURFACE:
            out["surface"] = "public"
            out["canonical"] = name
            out["compat_alias"] = None
        elif name in _INTERNAL_COMMANDS:
            out["surface"] = "internal"
            out["canonical"] = name
            out["compat_alias"] = None
        elif name in _retire.retired_top_level():
            # retired: still runs, prints its replacement, leaves the next release
            out["surface"] = "retired"
            out["canonical"] = name
            out["compat_alias"] = None
        else:
            out["surface"] = "lab"
            out["canonical"] = f"lab {name}"
            out["compat_alias"] = name
    row = _retire.lookup(full_name)
    if row is not None and not _retire._has_exempt_child(full_name.split()):
        out["retired"] = {"wave": row.wave, "replacement": row.new, "note": row.why}
    if full_name in _EXIT_CODES:
        out["exit_codes"] = [
            {"code": code, "meaning": meaning}
            for code, meaning in _EXIT_CODES[full_name]
        ]
    if subcommands:
        out["subcommands"] = subcommands
    return out


def build_capability_manifest() -> dict:
    """Generate the CAPABILITY MANIFEST straight from ``build_parser()``'s own
    argparse structure: every subcommand's name, purpose, argument list, and
    documented exit codes, plus the tool version and the two schema URLs. This
    is the ``hotato describe`` payload -- one call for an agent to learn the
    whole CLI instead of scraping --help across every subcommand. Because it
    is generated from the live parser (not hand-maintained), it can never
    drift from the real flags; it is otherwise pure and deterministic."""
    from importlib import resources

    parser = build_parser()
    subs_action = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subs_action = action
            break
    subcommands = [
        _describe_subcommand(name, sub_parser, "")
        for name, sub_parser in (subs_action.choices.items() if subs_action else ())
    ]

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
            "error": _schema_id("error.v1.json"),
            "counterexample": _schema_id("counterexample.v1.json"),
            "counterexample_oracle": _schema_id("counterexample-oracle.v1.json"),
            "reduction_certificate": _schema_id("reduction-certificate.v1.json"),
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

    def _walk(cmds, indent="", lab=False):
        for c in cmds:
            # A lab command renders under its canonical `hotato lab` spelling
            # (nested subcommand names embed the parent's, so the prefix
            # composes), with the still-working top-level spelling beside it.
            lab_here = lab or c.get("surface") == "lab"
            path = f"lab {c['name']}" if lab_here else c["name"]
            lines.append(f"{indent}hotato {path}")
            if c.get("compat_alias"):
                lines.append(f"{indent}  (also invocable as: hotato {c['compat_alias']})")
            if c.get("retired"):
                r = c["retired"]
                use = f"use: hotato {r['replacement']}" if r["replacement"] else f"no replacement: {r['note']}"
                lines.append(f"{indent}  (retired, goes in the next release; {use})")
            if c.get("purpose"):
                lines.append(f"{indent}  {c['purpose']}")
            for a in c["args"]:
                tag = "required" if a["required"] else f"default={a['default']!r}"
                lines.append(f"{indent}    {a['name']} ({a['type']}, {tag}): {a['help']}")
            if c.get("exit_codes"):
                codes = ", ".join(f"{e['code']}={e['meaning']}" for e in c["exit_codes"])
                lines.append(f"{indent}    exit codes: {codes}")
            if c.get("subcommands"):
                _walk(c["subcommands"], indent + "  ", lab_here)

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


def _cmd_card(args) -> int:
    from . import card as _card

    svg = _card.make_card(args.input,
                          include_identifiers=args.include_identifiers)
    if args.out:
        _atomic_write_text(args.out, svg)
        print(f"wrote card to {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(svg)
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


def _cmd_start(args) -> int:
    from . import start as _start

    return _start.run_start(
        demo=args.demo, stereo=args.stereo, out_dir=args.dir, fmt=args.format,
        label=getattr(args, "label", None), onset_sec=getattr(args, "onset", None),
        caller_channel=getattr(args, "caller_channel", 0),
        agent_channel=getattr(args, "agent_channel", 1),
        confirm_channels=getattr(args, "confirm_channels", False),
    )


def _cmd_serve(args) -> int:
    if args.rebuild_scores:
        # One-shot: deterministically regenerate the console sidecar from the
        # evidence database and exit; no server is started.
        if not args.production_db:
            raise ValueError(
                "--rebuild-scores needs --production-db (the evidence database "
                "the sidecar is derived from)"
            )
        from . import console_worker as _console

        result = _console.run_rebuild(args.production_db)
        print("hotato ui --rebuild-scores: regenerated %s" % result["sidecar"])
        print("  scored: %d   not scorable: %d   errors: %d"
              % (result["scored"], result["not_scorable"], result["errors"]))
        return 0

    from . import serve as _serve  # lazy: the workspace server + its stdlib deps

    return _serve.run_serve(
        workspace=args.workspace, host=args.host, port=args.port,
        registry=args.registry, token=args.token, token_file=args.token_file,
        open_browser=not args.no_open, production_db=args.production_db,
        score_production=args.score_production,
        monitor_store=args.monitor_store,
        landing="/local", results_dir=getattr(args, "results", None),
    )


def _cmd_console(args) -> int:
    # console = serve with the production evidence db wired and the score-on-
    # arrival worker on, landing on the live call feed. One command, one
    # process, one browser tab; every serve behavior (bind, auth, audit, JSON
    # mirrors) is identical.
    from . import serve as _serve

    return _serve.run_serve(
        workspace=args.workspace, host=args.host, port=args.port,
        registry=args.registry, token=args.token, token_file=args.token_file,
        open_browser=not args.no_open, production_db=args.production_db,
        score_production=True, landing="/calls",
        monitor_store=args.monitor_store,
    )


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
    ("hotato prove --contracts contracts/", "the gate re-runs the stored evidence"),
)

# The first-run funnel rendered atop `hotato --help`, in lockstep with the
# README's first screenful: find what broke, then pin it.
_START_HERE_STEPS = (
    ("hotato check ./call.wav", "drop one recording in, get the incidents out"),
    ("hotato scan ./calls", "the folder health report over a directory"),
    ("hotato scan --from vapi", "pull recent Vapi calls and write the health report"),
    ("hotato pin apx-<id>", "pin an incident from step 1 as a portable check"),
    ("hotato prove --contracts contracts", "the CI check re-runs the stored evidence"),
)


def _get_started_block() -> str:
    """The START HERE block: the first-run funnel, numbered, one command per step."""
    lines = ["START HERE -- find what broke, then pin it:"]
    for i, (cmd, blurb) in enumerate(_START_HERE_STEPS, 1):
        lines.append(f"  {i}  {cmd.ljust(38)} {blurb}")
    lines.append("")
    lines.append("New here? Run step 1 on one call recording and follow along.")
    return "\n".join(lines)


# --- the public / lab surface split (1.17.0, "The Narrowing") ---------------
#
# ONE registration layer decides every command's visibility. `hotato --help`
# lists ONLY the durable public surface below. Every other command registers
# exactly as before -- same name, same parser object, same flags, same
# behavior -- but WITHOUT a help line: an argparse subparser is listed in the
# parent's help only when ``add_parser`` received a ``help=`` kwarg, so
# dropping it hides the entry while keeping the command fully callable. That
# unlisted registration IS the back-compat alias: a pre-1.17 invocation
# parses through the identical parser and stays byte-identical.
#
# ``hotato lab <cmd>`` is the canonical spelling for every hidden command.
# The ``lab`` prefix is pure dispatch: main() strips the leading ``lab``
# token before parsing (the same argv-rewrite technique
# :func:`_route_bare_folder` and :func:`_route_investigate_label` already
# use), so both spellings run one parser. ``hotato lab --help`` renders the
# lab listing from the help lines this layer collects at registration time,
# and ``hotato describe`` records both spellings per command.
#: Routing names behind a public command (``hotato ui --demo`` reaches
#: ``ui-console``): they run, but are listed nowhere.
_INTERNAL_COMMANDS = frozenset({"ui-console"})

_PUBLIC_SURFACE = frozenset({
    # Start here
    "check", "scan", "pin", "prove", "connect",
    # Continuous use
    "monitor", "ui",
    # Checks
    "contract", "test",
    # Agent-native
    "describe",
})

# The stability statement, stated once and rendered on every surface that
# names the split: the --help epilog tail, `hotato lab --help`, README's
# Go-deeper section, CONTRIBUTING.md, and the describe manifest.
_STABILITY_STATEMENT = (
    "The public commands are durable. hotato lab moves faster, and every\n"
    "command name that worked before 1.17 still runs unchanged."
)


class _SurfaceRouter:
    """The single registration layer for the public/lab split.

    Wraps the top-level subparsers action. A public command registers
    untouched (and so is listed in ``hotato --help``). Any other command has
    its ``help=`` recorded for the ``hotato lab`` listing and then stripped,
    so argparse registers the parser without listing it -- the hidden
    back-compat spelling and the ``hotato lab`` spelling are one parser.
    Everything else (``choices`` for :func:`ops_cli.register`'s collision
    check, the manifest walk) delegates to the wrapped action.
    """

    def __init__(self, action: argparse._SubParsersAction):
        self._action = action
        self.lab_commands = []  # (name, one-line help) in registration order
        self.retired_help = {}  # retired top-level name -> its one-line help (never listed)

    def add_parser(self, name: str, **kwargs) -> argparse.ArgumentParser:
        if name not in _PUBLIC_SURFACE:
            help_line = kwargs.pop("help", None) or ""
            # a retired command is hidden from every listing (the lab one too)
            if name not in _retire.retired_top_level() and name not in _INTERNAL_COMMANDS:
                self.lab_commands.append((name, " ".join(help_line.split())))
            else:
                self.retired_help[name] = " ".join(help_line.split())
        return self._action.add_parser(name, **kwargs)

    def __getattr__(self, attr):
        return getattr(self._action, attr)


def _render_lab_help(parser: argparse.ArgumentParser) -> str:
    """The ``hotato lab --help`` screen: every lab command with its one-line
    description, from the help lines :class:`_SurfaceRouter` collected."""
    import textwrap

    lines = [
        "usage: hotato lab <command> ...",
        "",
        "hotato lab: the deep toolkit behind the public surface -- capture,",
        "simulation, load, benchmarking, the fix ladder, the fleet control",
        "plane, and every other specialist command.",
        "",
    ]
    lines.extend(textwrap.wrap(_STABILITY_STATEMENT, width=76))
    lines.append("")
    lines.append("commands:")
    for name, help_line in sorted(getattr(parser, "_lab_commands", ())):
        if not help_line:
            lines.append(f"  {name}")
            continue
        wrapped = textwrap.wrap(help_line, width=58) or [""]
        lines.append(f"  {name.ljust(19)} {wrapped[0]}")
        lines.extend(f"{' ' * 22}{cont}" for cont in wrapped[1:])
    lines.append("")
    lines.append("Full machine-readable list of every command: "
                 "hotato describe --format json")
    lines.append("Exit codes: 0 pass, 1 regression, 2 refuse.")
    return "\n".join(lines) + "\n"


def _add_serve_args(srv) -> None:
    """The flags of the local workspace server; shared by serve and ui."""
    srv.add_argument("--workspace", "-w", default="default", metavar="ID",
                     help="workspace id to serve (default 'default')")
    srv.add_argument("--host", default="127.0.0.1", metavar="HOST",
                     help="bind address (default 127.0.0.1; a non-loopback host "
                          "exposes the workspace to your network and prints a "
                          "warning)")
    srv.add_argument("--port", type=int, default=8321, metavar="PORT",
                     help="listen port (default 8321)")
    srv.add_argument("--registry", default=None, metavar="PATH",
                     help="registry home directory (default ~/.hotato/fleet)")
    srv.add_argument("--results", default=None, metavar="DIR",
                     help="the folder whose hotato-output/ and contracts/ the "
                          "Your results view shows: what check, scan and pin "
                          "wrote (default: the current directory)")
    srv.add_argument(
        "--production-db",
        default=None,
        metavar="PATH",
        help=(
            "project manifests and alerts from a separate production SQLite "
            "database into /health; opened read-only without payload access"
        ),
    )
    srv.add_argument(
        "--score-production",
        action="store_true",
        help=(
            "with --production-db: run the score-on-arrival worker alongside "
            "the server -- completed sessions are scored one at a time with "
            "the deterministic scorer and recorded (SCORED / NOT_SCORABLE "
            "with reason / ERROR) in a console.sqlite3 sidecar beside the "
            "evidence database"
        ),
    )
    srv.add_argument(
        "--rebuild-scores",
        action="store_true",
        help=(
            "with --production-db: deterministically regenerate the entire "
            "console.sqlite3 sidecar from the evidence database, then exit "
            "(the sidecar is derived data; the same evidence database always "
            "rebuilds to identical content)"
        ),
    )
    srv.add_argument("--token", default=None, metavar="TOKEN",
                     help="bearer token (default: reuse the stored one, else "
                          "generate + store 0600 under the workspace state dir)")
    srv.add_argument("--token-file", default=None, metavar="PATH",
                     help="read the bearer token from PATH instead of --token")
    srv.add_argument("--no-open", action="store_true",
                     help="do not open a browser on start (auto-open is also "
                          "skipped when stdout is not a TTY, in CI, or when "
                          "$HOTATO_NO_BROWSER is set)")
    srv.add_argument("--monitor-store", default=None, metavar="DIR",
                     help="also show a hotato monitor store (the monitor run "
                          "--store directory): per-day trends and drift on "
                          "/monitor, its alert transitions on /alerts")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hotato",
        description=(
            _get_started_block()
            + "\n\n"
            "Regression tests for voice agents. Find the calls where your voice agent broke. Keep them fixed.\n"
            "Hotato is local call forensics and regression guards for AI agents, on your\n"
            "machine, with nothing leaving it. It measures turn timing (who\n"
            "spoke when, and whether the agent stopped for the caller) and say-do\n"
            "(what the agent said it would do against what your trace shows it did).\n"
            "The deterministic checks and the model judge report separately, each\n"
            "with its evidence and no accuracy percentage. MIT."
        ),
        epilog=(
            "Start here (one recording to a CI gate):\n"
            "  check        drop one call recording in, get the incidents out\n"
            "  scan         the folder health report over a directory of recordings\n"
            "  scan --from vapi\n"
            "               pull recent Vapi calls and write the health report\n"
            "               (same shape: retell, bland, synthflow, millis, twilio, ...)\n"
            "  pin          pin one autopsy incident as a portable failure check\n"
            "  prove        the CI check: it passes only if every check you ran passed\n"
            "  connect      store a stack's API key once, on this machine, mode 0600\n\n"
            "Continuous use:\n"
            "  scan --from vapi   run it on a schedule and watch the trend\n"
            "  ui           the local viewer: your calls and incidents in a browser tab\n"
            "  monitor      alert on every new Vapi, Retell, LiveKit or Pipecat call\n\n"
            "Checks:\n"
            "  contract     create, verify, and pack pinned failure checks\n"
            "               (pin's artifacts verify through it)\n"
            "  test         run conversation tests; new, from-call\n\n"
            "Agent-native:\n"
            "  describe     the generated machine-readable manifest of every command\n\n"
            "Commands not listed here are retired or in the lab (hotato lab --help);\n"
            "a retired command still runs and prints its replacement (docs/RETIRED.md).\n"
            + _STABILITY_STATEMENT + "\n"
            "Exit codes: 0 pass, 1 regression, 2 refuse."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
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
        p.add_subparsers(dest="command", required=False, metavar="<command>")
    )

    r = sub.add_parser(
        "run",
        help="score one recording, or run the synthetic self-test battery",
        description=(
            "Score one dual-channel recording's turn-taking, or run the "
            "bundled synthetic self-test battery. Offline; no audio leaves "
            "the machine. There is no accuracy percentage anywhere: results "
            "are reproducible timing measurements with every threshold "
            "exposed and every frame inspectable (see --dump-frames)."
        ),
        epilog=(
            _exit_codes_epilog("run") + "\n\n"
            "Offline: runs locally; no audio leaves the machine. There is no "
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
    r.add_argument("--no-fail", action="store_true", help="always exit 0 (do not fail CI on a regression)")
    r.set_defaults(func=_cmd_run)

    # --- capture: score YOUR OWN call from a specific stack ----------------
    c = sub.add_parser(
        "capture",
        help="score a real call from your stack (the out-of-box aha)",
        description=(
            "Capture a real dual-channel call from your voice stack and score its "
            "turn-taking. Vapi, Retell, and Twilio pull the recording for you (API "
            "key only, no SDK); LiveKit/Pipecat capture in your own infra (see `hotato connect --setup STACK`), "
            "then pass the file here. Everything is scored OFFLINE; the only network "
            "is the direct recording download. There is no accuracy percentage -- "
            "reproducible timing measurements only."
        ),
        epilog=(
            _exit_codes_epilog("capture") + "\n\n"
            "Examples:\n"
            "  hotato capture --stack vapi --call-id CALL_ID\n"
            "  hotato capture --stack retell --call-id CALL_ID\n"
            "  hotato capture --stack twilio --recording-sid RE...\n"
            "  hotato capture --stack livekit --caller a.wav --agent b.wav\n"
            "  hotato capture --stack pipecat --stereo captured.wav\n"
            "  hotato capture --stack vapi --demo\n"
            "\n"
            "vapi/retell read VAPI_API_KEY / RETELL_API_KEY; twilio reads "
            "TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN; --demo runs offline with "
            "zero deps."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    c.add_argument("--stack", required=True, choices=list(_capture.CAPTURE_STACKS),
                   help="voice stack the call came from (the mono stacks bland/"
                        "elevenlabs/synthflow/millis/cartesia need --allow-mono)")
    c.add_argument("--demo", action="store_true",
                   help="prove the capture -> score loop on a bundled two-channel reference (offline, zero deps, no API)")
    # already-captured input (works for every stack, incl. livekit/pipecat/retell)
    c.add_argument("--stereo", "--wav", dest="stereo",
                   help="score an existing two-channel WAV (caller on ch0, agent on ch1)")
    c.add_argument("--caller", help="mono WAV of the caller channel (with --agent)")
    c.add_argument("--agent", help="mono WAV of the agent channel (with --caller)")
    # vapi
    c.add_argument("--call-id", help="[vapi] the id of an ended, recorded call")
    c.add_argument("--api-key", help="[vapi|retell] private API key (else env VAPI_API_KEY / RETELL_API_KEY)")
    # twilio
    c.add_argument("--recording-sid", help="[twilio] the Recording SID (RE...) of a dual-channel recording")
    c.add_argument("--allow-mono", action="store_true",
                   help="accept a mono-only recording in degraded mode; separated talk-over cannot be attributed on mono")
    c.add_argument("--account-sid", help="[twilio] Account SID (else env TWILIO_ACCOUNT_SID)")
    c.add_argument("--auth-token", help="[twilio] Auth Token (else env TWILIO_AUTH_TOKEN)")
    # shared scoring knobs
    c.add_argument("--onset", type=float, default=None, help="caller onset in seconds (else auto-detected)")
    c.add_argument("--expect", default="yield", choices=["yield", "hold"],
                   help="'yield' (agent should stop for the caller) or 'hold' (caller event is a backchannel)")
    c.add_argument("--caller-channel", type=_channel_arg, default=0)
    c.add_argument("--agent-channel", type=_channel_arg, default=1)
    c.add_argument("--out", default=None, help="where to write the downloaded recording (else a temp file)")
    _add_format_arg(c)
    c.set_defaults(func=_cmd_capture)

    # --- drive: re-run the LIVE agent to get a red gate to green ----------
    dr = sub.add_parser(
        "drive",
        help="re-run the LIVE agent to get a red regression gate to green",
        description=(
            "Originate ONE fresh call against your CURRENT agent, capture the "
            "new recording, and score it against a contract's declared "
            "invariant (--expect yield/hold). Where `hotato contract verify` "
            "re-scores the frozen recording (which never changes, so a pinned "
            "bad call stays red), `hotato drive` produces the FRESH evidence a "
            "recapture needs to go green. It verifies the invariant on the new "
            "call; it does not assert the conversation is identical to the "
            "frozen one. Origination is available for vapi, twilio and telnyx; "
            "for any other stack it points you at the manual recapture path "
            "(docs/RECAPTURE.md). Placing a call is real and billable, so it "
            "requires credentials, an explicit --yes egress opt-in, and a drive "
            "target; nothing dials without all three."
        ),
        epilog=(
            _exit_codes_epilog("drive") + "\n\n"
            "Examples:\n"
            "  hotato drive contracts/refund-cutoff-001.hotato --stack vapi "
            "--assistant asst_staging --phone-number-id PN --customer "
            "+15551234567 --yes\n"
            "  hotato drive caller.scenario.json --stack twilio --to "
            "+15550000001 --from +15550000002 --yes\n"
            "  hotato drive caller.scenario.json --stack telnyx --to "
            "+15550000001 --from +15550000002 --yes\n"
            "\n"
            "vapi reads VAPI_API_KEY / VAPI_PHONE_NUMBER_ID / "
            "HOTATO_DRIVE_CUSTOMER_NUMBER; twilio reads TWILIO_ACCOUNT_SID / "
            "TWILIO_AUTH_TOKEN / HOTATO_DRIVE_TO_NUMBER / HOTATO_DRIVE_FROM_NUMBER; "
            "telnyx reads TELNYX_API_KEY / TELNYX_CONNECTION_ID / "
            "HOTATO_DRIVE_TO_NUMBER / HOTATO_DRIVE_FROM_NUMBER. "
            "HOTATO_DRIVE_OPT_IN=1 is the env form of --yes."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    dr.add_argument(
        "input",
        help="a .hotato contract bundle (the red gate), or a "
             "hotato.scenario.v1 caller-stimulus file")
    dr.add_argument("--stack", default=None,
                    help="voice stack to originate against (vapi, twilio or "
                         "telnyx); read from a .hotato bundle when omitted")
    dr.add_argument("--expect", default=None, choices=["yield", "hold"],
                    help="the invariant to verify on the fresh call (default: "
                         "the contract's label; else yield)")
    dr.add_argument("--scenario", default=None,
                    help="[twilio|telnyx] a hotato.scenario.v1 scripted caller stimulus "
                         "when the input is a bundle (a bundle stores timing "
                         "evidence, not a caller script)")
    dr.add_argument("--assistant", default=None,
                    help="[vapi] the assistant/clone id to originate the call FROM")
    dr.add_argument("--api-key", default=None,
                    help="[vapi|telnyx] API key (else env VAPI_API_KEY / "
                         "TELNYX_API_KEY)")
    dr.add_argument("--connection-id", dest="connection_id", default=None,
                    help="[telnyx] the TeXML Application (connection) id to "
                         "place the call through (else env TELNYX_CONNECTION_ID)")
    dr.add_argument("--account-sid", default=None,
                    help="[twilio] Account SID (else env TWILIO_ACCOUNT_SID)")
    dr.add_argument("--auth-token", default=None,
                    help="[twilio] Auth Token (else env TWILIO_AUTH_TOKEN)")
    dr.add_argument("--to", dest="to_number", default=None,
                    help="[twilio|telnyx] the agent's phone number to call "
                         "(else env HOTATO_DRIVE_TO_NUMBER)")
    dr.add_argument("--from", dest="from_number", default=None,
                    help="[twilio|telnyx] your Twilio/Telnyx number to call "
                         "from (else env HOTATO_DRIVE_FROM_NUMBER)")
    dr.add_argument("--phone-number-id", dest="phone_number_id", default=None,
                    help="[vapi] the phoneNumberId to originate from (else env "
                         "VAPI_PHONE_NUMBER_ID)")
    dr.add_argument("--customer", dest="customer_number", default=None,
                    help="[vapi] the customer number the assistant calls (else "
                         "env HOTATO_DRIVE_CUSTOMER_NUMBER)")
    dr.add_argument("--base-url", dest="base_url", default=None,
                    help="provider API base URL (else the provider default)")
    dr.add_argument("--poll-interval", dest="poll_interval", type=float,
                    default=None, help="seconds between call-status polls")
    dr.add_argument("--max-wait", dest="max_wait", type=float, default=None,
                    help="max seconds to wait for the call to finish")
    dr.add_argument("--max-talk-over", dest="max_talk_over", type=float,
                    default=None,
                    help="override the yield talk-over bound scored on the "
                         "fresh call")
    dr.add_argument("--max-time-to-yield", dest="max_time_to_yield", type=float,
                    default=None,
                    help="override the yield time-to-yield bound scored on the "
                         "fresh call")
    dr.add_argument("--out", default=None,
                    help="where to write the fresh recording (else a temp file)")
    dr.add_argument("--contracts-out", dest="contracts_out", default=None,
                    help="dir the printed recapture `contract create` writes to "
                         "(default: the bundle's parent, else contracts)")
    dr.add_argument("--yes", action="store_true",
                    help="authorize placing a REAL, billable call (else "
                         "HOTATO_DRIVE_OPT_IN=1)")
    _add_format_arg(dr)
    dr.set_defaults(func=_cmd_drive)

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
    s.add_argument("--stack", required=True, choices=list(_capture.STACKS),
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
            "(vapi, retell, twilio, telnyx, bland, elevenlabs, synthflow, millis, "
            "cartesia); LiveKit/Pipecat are capture-in-your-infra (use `hotato "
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
    # stack's two-channel capture setup (livekit, pipecat and the vendor stacks)
    cn.add_argument("--setup", metavar="STACK", default=argparse.SUPPRESS,
                    help="instead of connecting, print STACK's two-channel capture "
                         "setup (the one a LiveKit or Pipecat deployment needs)")
    _add_format_arg(cn)
    cn.set_defaults(func=_cmd_connect)

    # --- pull: bulk-fetch recent recordings into a local directory --------
    pu = sub.add_parser(
        "pull",
        help="bulk-fetch recent recordings from a connected stack into a local "
             "folder",
        description=(
            "List a stack's recent recordings via its verified list endpoint and "
            "download each one by looping the same single-call fetch `hotato "
            "capture` uses, into a local directory. Dual-channel stacks (vapi, "
            "twilio, retell, telnyx) fetch a separated 2-channel file; mono/mixed "
            "stacks (bland, elevenlabs, synthflow, millis, cartesia) require "
            "--allow-mono and are indicative only. ElevenLabs also writes each "
            "conversation's transcript and metadata as <file>.call.json. A recording that cannot be fetched is "
            "reported as a clean skip with its reason and the pull continues -- "
            "one bad call never crashes the run. Everything scores "
            "OFFLINE, later or in the same invocation with --score; the only "
            "network here is the direct recording download."
        ),
        epilog=(
            _exit_codes_epilog("pull") + "\n\n"
            "Examples:\n"
            "  hotato pull --stack vapi --since 7d --limit 50\n"
            "  hotato pull\n"
            "  hotato pull --stack vapi --since 7d --score\n"
            "  hotato pull --stack retell --call-id c1 --call-id c2\n"
            "  hotato pull --stack bland --allow-mono --limit 20\n"
            "  hotato pull --stack elevenlabs --agent-id AGENT_ID --allow-mono\n"
            "  hotato pull --stack telnyx --since 1d\n"
            "\n"
            "with no --stack, pull uses your only connected stack."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pu.add_argument("--stack", default=None, choices=list(_capture.PULL_STACKS),
                    help="stack to pull from (optional if exactly one is connected)")
    pu.add_argument("--since", default=None, metavar="WINDOW",
                    help="only recordings newer than this window, e.g. 7d, 12h, "
                         "30m, 2w (applied server-side where the vendor confirms "
                         "a date filter, else client-side)")
    pu.add_argument("--limit", type=int, default=50,
                    help="max recordings to fetch (default 50)")
    pu.add_argument("--call-id", action="append", metavar="ID",
                    help="fetch an explicit recording id (repeatable); default "
                         "is the vendor's recent-call list. For twilio "
                         "pass Recording SIDs (RE...)")
    pu.add_argument("--allow-mono", action="store_true",
                    help="allow pulling mono/mixed stacks (degraded; separated "
                         "talk-over cannot be attributed on mono)")
    pu.add_argument("--score", action="store_true",
                    help="after the pull, score each pulled dual-channel "
                         "recording offline with the standard scorer (expected "
                         "behavior: yield, the agent stops for the caller) and "
                         "exit 1 when a scorable event failed; a pulled set "
                         "with no dual-channel recording is refused (exit 2)")
    _add_cred_args(pu)
    pu.add_argument("--out", default=None, metavar="DIR",
                    help="download directory (default hotato-pull-<stack>)")
    _add_format_arg(pu)
    pu.set_defaults(func=_cmd_pull)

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
            "  hotato sweep --demo\n"
            "  hotato sweep --stack vapi --since 7d\n"
            "  hotato sweep\n"
            "  hotato sweep --stack twilio --limit 100 --out calls.html\n"
            "  hotato sweep --stack retell --call-id c1 --call-id c2\n"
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
    sw.add_argument("--caller-channel", type=_channel_arg, default=0)
    sw.add_argument("--agent-channel", type=_channel_arg, default=1)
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
                    help="a previous envelope JSON (hotato run --format json > "
                         "base.json) to compare against: renders per-scenario "
                         "talk-over and time-to-yield deltas with clear "
                         "worse/better marks")
    rp.add_argument("--trace", default=None, metavar="voice_trace.jsonl",
                    help="a hotato voice trace (hotato trace ingest ... --out "
                         "voice_trace.jsonl) to render as a collapsed 'Trace "
                         "(context, not a score)' section: discrete voice-"
                         "pipeline events (TTS cancel/stop, ASR partials, tool "
                         "calls) shown alongside the timing. Context only, "
                         "never scored; a redacted span shows [redacted].")
    rp.add_argument("--otel", default=None, metavar="FILE",
                    help="an OTel trace file (the shapes `hotato trace "
                         "ingest` reads), parsed in memory with the same "
                         "redaction defaults and attached like --trace. When "
                         "its spans carry Pipecat or LiveKit STT/LLM/TTS "
                         "stages, the report adds the per-stage latency table "
                         "(P50/P95 per stage, n shown; see "
                         "docs/LATENCY-STAGES.md).")
    rp.add_argument("--out", default=None, metavar="PATH",
                    help="where to write the report (default hotato-report.html, "
                         "or hotato-report.md with --format md)")
    rp.add_argument("--no-fail", action="store_true", help="always exit 0 (do not fail CI on a regression)")
    rp.set_defaults(func=_cmd_report)

    # --- team: aggregate a directory of run envelopes -----------------------
    t = sub.add_parser(
        "team",
        help="aggregate a directory of run envelopes into a trend (pass rate, "
             "talk-over, time to yield)",
        description=(
            "Aggregate many runs into one trend view. Point it at a "
            "directory of envelope JSONs (hotato run --format json > runs/001.json). "
            "It reports runs, mean/median/p90 talk-over and time-to-yield pooled "
            "across all events, mean/median/p90/p95 response gap (dead air before "
            "the agent speaks), pass rate per run over time, the most common "
            "failure class, and a pass-rate trend line in the HTML page. Also "
            "pools fleet latency percentiles: p50/p90/p99 of response gap, time "
            "to yield, and talk-over across the whole corpus (nearest-rank, so "
            "every percentile is an observed value), with null measurements "
            "excluded and counted, never treated as 0. Every "
            "number is a real measurement pooled from the envelopes; fewer than 2 "
            "runs is stated plainly (exit 0), never padded into a trend. "
            "--max-response-gap gates the pooled p95 response gap: a latency SLA "
            "that fails (exit 1) exactly when p95 exceeds the bound."
        ),
        epilog=(
            _exit_codes_epilog("team") + "\n\n"
            "Examples:\n"
            "  hotato run --suite barge-in --format json > runs/001.json\n"
            "  hotato team runs/ --html team.html\n"
            "  hotato team runs/ --order name --format json\n"
            "  hotato team runs/ --max-response-gap 0.8"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    t.add_argument("dir", help="directory of hotato envelope JSONs")
    t.add_argument("--order", default="name", choices=["name", "mtime"],
                   help="run order for the trend: filename (DEFAULT, "
                        "content-derived; use a numeric prefix as an explicit "
                        "index) or file mtime (filesystem-dependent, not "
                        "reproducible across checkout/extract/rsync)")
    t.add_argument("--out", default=None, metavar="PATH",
                   help="write the aggregate envelope JSON here")
    t.add_argument("--html", default=None, metavar="PATH",
                   help="write a self-contained HTML team page here")
    t.add_argument("--format", default="text", choices=["json", "text"],
                   help="stdout format (default text)")
    t.add_argument("--max-response-gap", type=float, default=None,
                   help="latency SLA: fail if the pooled p95 response gap "
                        "(dead air before the agent speaks) exceeds this many "
                        "seconds")
    t.add_argument("--no-fail", action="store_true",
                   help="always exit 0 (do not fail CI on a latency SLA breach)")
    t.set_defaults(func=_cmd_team)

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
    x.add_argument("--no-fail", action="store_true", help="always exit 0 (do not fail CI on a regression)")
    x.set_defaults(func=_cmd_export)

    # --- benchmark: identical scenarios, YOUR stack, comparable results ----
    b = sub.add_parser(
        "benchmark",
        help="score YOUR stack's captured recordings on a fixed scenario set; "
             "compare result files with: hotato benchmark compare",
        description=(
            "Run one fixed scenario set through YOUR configured voice stack and "
            "score the recordings you captured, so result files are comparable "
            "across stacks and configs. You bring the captures (see `hotato "
            "setup` and `hotato capture`); hotato measures timing on the "
            "recordings it is given, offline. It ships no vendor numbers, no "
            "leaderboard, and no accuracy percentage. Scenarios without a "
            "matching recording are listed as not captured, never scored as "
            "failures. Walkthrough: docs/BENCHMARK-STACKS.md."
        ),
        epilog=(
            _exit_codes_epilog("benchmark") + "\n\n"
            "Examples:\n"
            "  hotato benchmark --stack livekit --recordings captures/livekit --out livekit.json\n"
            "  hotato benchmark --stack vapi --recordings captures/vapi --out vapi.json\n"
            "  hotato benchmark compare livekit.json vapi.json\n"
            "  hotato benchmark compare livekit.json vapi.json --format json --out cmp.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bsub = b.add_subparsers(dest="bench_command", required=False,
                            metavar="compare")
    bc = bsub.add_parser(
        "compare",
        help="side-by-side table of two or more benchmark result files",
        description=(
            "Compare two or more benchmark result JSONs scenario by scenario: "
            "yielded, talk-over, and time to yield per input, with signed "
            "deltas against the first file, plus summary medians. Only the "
            "intersection of scenarios captured in every input is compared; "
            "the rest is listed as skipped. Measurements only: no ranking, "
            "no winner."
        ),
        epilog=_exit_codes_epilog("benchmark compare"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bc.add_argument("results", nargs="+", metavar="RESULT.json",
                    help="benchmark result files written by "
                         "`hotato benchmark --out` (two or more)")
    bc.add_argument("--format", default="md", choices=["md", "json"],
                    help="comparison format (default md)")
    bc.add_argument("--out", default=None, metavar="FILE",
                    help="write the comparison here (default: stdout)")
    bc.set_defaults(func=_cmd_benchmark_compare)
    b.add_argument("--stack", default=None,
                   choices=["vapi", "twilio", "livekit", "pipecat", "generic"],
                   help="the voice stack the recordings came from (labels the "
                        "result and the fix knobs; never changes a measurement)")
    b.add_argument("--recordings", default=None, metavar="DIR",
                   help="directory of YOUR captured dual-channel recordings, "
                        "one per scenario, named <scenario-id>.wav")
    b.add_argument("--scenarios", default=None, metavar="DIR",
                   help="dir of scenario JSON labels (default: the bundled "
                        "battery; corpus/suites/*/scenarios also work)")
    b.add_argument("--suffix", default=None,
                   help="recording filename suffix (default: auto-detect among "
                        ".wav, .stereo.wav, .example.wav)")
    b.add_argument("--caller-channel", type=_channel_arg, default=0)
    b.add_argument("--agent-channel", type=_channel_arg, default=1)
    b.add_argument("--out", default=None, metavar="PATH",
                   help="write the benchmark result JSON here (default: stdout)")
    b.add_argument("--fail-on-regression", action="store_true",
                   help="exit 1 when any SCORED event fails its scenario "
                        "thresholds (default: exit 0; the benchmark measures, "
                        "it does not gate)")
    b.set_defaults(func=_cmd_benchmark)

    # --- bench: the frozen suites, run + re-execution verify ---------------
    bn = sub.add_parser(
        "bench",
        help="run a frozen scenario battery and verify a result by "
             "re-execution + hash comparison",
        description=(
            "hotato bench: a versioned freeze of the shipped scenario "
            "batteries, pinned by content hash. `bench run` scores one "
            "battery end to end (pass counts, per-signal ms-error "
            "distributions, confusion cells; no blended score) and writes a "
            "content-addressed result. `bench verify` re-executes the pinned "
            "battery and hash-compares, so a result is checked by re-running "
            "it, never by trusting it. Protocol: BENCH-SPEC.md "
            "(docs/BENCH-SPEC.md)."
        ),
        epilog=_exit_codes_epilog("bench"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bnsub = bn.add_subparsers(dest="bench_cmd", required=True,
                              metavar="run|verify")
    bnr = bnsub.add_parser(
        "run",
        help="score one frozen battery and write a content-addressed result",
        description=(
            "Run one frozen scenario battery through the shipped scorer "
            "under the default config and emit the bench result: per-suite "
            "pass counts, per-signal measurement-error distributions in "
            "milliseconds, and the four did_yield confusion cells, plus the "
            "suite's content hash (the freeze pin) and the result's own "
            "canonical sha256 address. Offline; deterministic; no blended "
            "score anywhere. `bundled` (the packaged 8-scenario battery) "
            "always runs; the corpus/suites tiers (silver, silver-defects, "
            "gold, gold-defects) run from a source checkout."
        ),
        epilog=(
            _exit_codes_epilog("bench run") + "\n\n"
            "Examples:\n"
            "  hotato bench run --out bench-bundled.json\n"
            "  hotato bench run --suite gold --out bench-gold.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bnr.add_argument("--suite", default="bundled",
                     help="battery to run: bundled (packaged, the default), "
                          "or a corpus/suites name (silver, silver-defects, "
                          "gold, gold-defects) in a source checkout")
    bnr.add_argument("--suites-dir", default=None, metavar="DIR",
                     help="explicit corpus/suites tree (default: auto-detect "
                          "next to the package, then under the current "
                          "directory)")
    bnr.add_argument("--out", default=None, metavar="FILE",
                     help="write the bench result JSON here (default: stdout)")
    bnr.set_defaults(func=_cmd_bench_run)
    bnv = bnsub.add_parser(
        "verify",
        help="re-execute a bench result's pinned battery and hash-compare",
        description=(
            "Verify a bench result by re-execution: check the file's own "
            "content_hash against its body, check the local battery against "
            "the suite content hash the result pins, re-run the battery "
            "through the same code path `bench run` uses, and compare the "
            "recomputed result body to the stored one via their canonical "
            "sha256 addresses. The verdict is a hash comparison of two "
            "executions, never a judgment call."
        ),
        epilog=(
            _exit_codes_epilog("bench verify") + "\n\n"
            "Examples:\n"
            "  hotato bench verify bench-bundled.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bnv.add_argument("result", metavar="RESULT.json",
                     help="a bench result written by `hotato bench run --out`")
    bnv.add_argument("--suites-dir", default=None, metavar="DIR",
                     help="explicit corpus/suites tree (default: auto-detect "
                          "next to the package, then under the current "
                          "directory)")
    bnv.set_defaults(func=_cmd_bench_verify)

    # --- doctor: the 5-minute path in one command --------------------------
    d = sub.add_parser(
        "doctor",
        help="one command: score (or self-test), render the HTML report, open it",
        description=(
            "The 5-minute path in one command. If you pass a recording (--stereo, "
            "or --caller and --agent) it scores that; otherwise it runs the bundled "
            "self-test battery. Either way it renders the self-contained HTML report "
            "and tries to open it in your browser (best-effort; on a headless box it "
            "just prints the path). A convenience wrapper over the existing scorer "
            "and report -- nothing new is claimed. Everything runs offline."
        ),
        epilog=(
            _exit_codes_epilog("doctor") + "\n\n" + _LABEL_NOTE + "\n\n"
            "Examples:\n"
            "  hotato doctor --stereo call.wav\n"
            "  hotato doctor --demo\n"
            "  hotato doctor\n"
            "  hotato doctor --no-open --format json\n"
            "\n"
            "--stereo scores your call and opens the report; --demo (or no "
            "recording) runs the self-test; --format json prints the machine "
            "envelope."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    d.add_argument("--stereo", help="two-channel WAV (caller on one channel, agent on the other)")
    d.add_argument("--caller", help="mono WAV of the caller channel")
    d.add_argument("--agent", help="mono WAV of the agent channel")
    d.add_argument("--demo", action="store_true",
                   help="run the bundled self-test battery (the default when no recording is given)")
    d.add_argument("--onset", type=float, default=None, help="caller onset in seconds (else auto-detected)")
    d.add_argument("--expect", default="yield", choices=["yield", "hold"],
                   help="expected behaviour for a recording: 'yield' or 'hold'")
    d.add_argument("--stack", default="generic",
                   choices=["generic", "vapi", "twilio", "livekit", "pipecat", "retell"],
                   help="voice stack the recording came from (labels the fix knob only)")
    d.add_argument("--caller-channel", type=_channel_arg, default=0)
    d.add_argument("--agent-channel", type=_channel_arg, default=1)
    d.add_argument("--out", default=None, metavar="PATH",
                   help="where to write the report (default: a temp file)")
    d.add_argument("--format", default="text", choices=["json", "text"],
                   help="stdout format (default text summary; json prints "
                        "only the machine envelope to stdout, with the report "
                        "path on stderr)")
    d.add_argument("--no-open", action="store_true", help="do not launch a browser; just write and print the path")
    d.add_argument("--no-fail", action="store_true", help="always exit 0 (do not fail on a regression)")
    d.set_defaults(func=_cmd_doctor)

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
            "[FAIL] verdicts, the fix classes (config and engagement-control), "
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
    dm.add_argument("--no-open", action="store_true",
                    help="do not launch a browser; just write and print the path")
    _add_format_arg(dm, choices=("text", "json"))
    dm.add_argument("--fail", action="store_true",
                    help="exit with the real regression code (1: this battery "
                         "fails by design) instead of the default 0")
    dm.set_defaults(func=_cmd_demo)

    st = sub.add_parser(
        "start",
        help="guided, credential-less first run: sweep the bundled demo "
             "calls, create+verify one demo failure contract, run one say-do "
             "conversation check, write the result + dashboard + funnel "
             "card, and print the exact next commands",
        description=(
            "The zero-setup first run, in two acts. Act one (timing): `hotato "
            "start --demo` sweeps the two bundled real demo calls (no "
            "account, no network, no credentials), writes the sweep result "
            "(hotato-sweep.json), a self-contained HTML dashboard "
            "(hotato-sweep.html), and the threshold-funnel card "
            "(hotato-no-single-threshold.svg); creates one demo failure "
            "contract (contracts/demo-missed-interruption.hotato) from a "
            "real missed-interruption candidate with --expect yield and "
            "verifies it immediately (it genuinely fails -- this is the "
            "loop: a real failure becomes a candidate, becomes a portable "
            "contract, and contract verify catches it). Act two (say-do): "
            "runs one conversation check over the bundled scripted "
            "conversation (saydo/) through the same machinery hotato test "
            "run drives -- the agent says the refund was sent, the trace "
            "shows no such tool call succeeded, so the check fails by "
            "design. Then it prints the exact next commands: promote a "
            "candidate into a permanent fixture, run those fixtures in CI, "
            "re-verify the demo contract, replay the say-do gate, and "
            "render a card. hotato start --stereo CALL.wav runs the "
            "guided own-call flow (trust -> scan -> review -> human label "
            "-> contract + evidence-tier card). To score a live provider stack "
            "or a folder of recordings, use hotato sweep / hotato analyze."
        ),
        epilog=(
            _exit_codes_epilog("start") + "\n\n"
            "Examples:\n"
            "  hotato start --demo\n"
            "  hotato start --demo --dir ./firstrun --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    st.add_argument("--demo", action="store_true",
                    help="run the guided, credential-less demo first run")
    st.add_argument("--stereo", default=None, metavar="CALL_WAV",
                    help="guided own-call flow on a dual-channel recording: trust "
                         "preflight, candidate scan, local review page, (with "
                         "--label) a human-labelled contract + evidence-tier card")
    st.add_argument("--confirm-channels", action="store_true",
                    help="confirm the caller/agent channel mapping when --stereo "
                         "trust flags a possible swap (required to mint a contract "
                         "from a swap-suspect recording)")
    st.add_argument("--dir", default=None, metavar="DIR",
                    help="directory to write the outputs into (default: the "
                         "current directory)")
    _add_format_arg(st, choices=("text", "json"))
    st.add_argument("--label", default=None, choices=["yield", "hold"],
                    help="(--stereo) your human label for the top candidate; creates a contract")
    st.add_argument("--onset", type=float, default=None,
                    help="(--stereo) pin the caller onset in seconds (else the top candidate)")
    st.add_argument("--caller-channel", type=_channel_arg, default=0,
                    help="(--stereo) caller channel index")
    st.add_argument("--agent-channel", type=_channel_arg, default=1,
                    help="(--stereo) agent channel index")
    st.set_defaults(func=_cmd_start)

    cd = sub.add_parser(
        "card",
        help="render a shareable SVG card (1200x630, offline, no external "
             "assets) from a sweep candidate (FILE#N), a fix plan, a "
             "verify result, a contract, or a test-run result",
        description=(
            "Turn a hotato result into a self-contained SVG card you can drop "
            "into a PR or an issue. Six kinds are auto-detected: a "
            "talk-over candidate and a false-stop candidate (from a "
            "sweep/analyze candidate ref FILE#N), the threshold-funnel fix "
            "plan (the hero card), a supported verify rollup, a "
            "human-labeled timing contract, and a say-do failure (a hotato "
            "test run result whose tool/state evidence failed a declared "
            "outcome). The SVG is "
            "DETERMINISTIC (a pure function of the input JSON: no timestamps, "
            "no version, no randomness) and references no font, image, "
            "stylesheet, or link; all color is inline. It names the MEASURED "
            "timing moment (or the evidence a say-do check read) and never a "
            "verdict about intent, and carries no "
            "accuracy number. Redacted by default: a call id, a path (only a "
            "basename is ever shown), and a vendor recording name are hidden "
            "unless --include-identifiers."
        ),
        epilog=(
            _exit_codes_epilog("card") + "\n\n"
            "Examples:\n"
            "  hotato scan --from vapi --demo --format json > hotato-sweep.json\n"
            "  hotato card hotato-sweep.json#1 --out talk-over.svg\n\n"
            "  hotato demo --format json > demo.json\n"
            "  hotato plan demo.json --out fix-plan.json\n"
            "  hotato card fix-plan.json --out no-single-threshold.svg\n\n"
            "  hotato start --demo\n"
            "  hotato card saydo/test-run.json --out saydo-card.svg"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cd.add_argument("input", metavar="INPUT[#REF]",
                    help="a fix-plan, verify, contract, or test-run JSON "
                         "file, or a sweep/analyze candidate ref FILE#N (the "
                         "#N rank the report shows)")
    cd.add_argument("--out", default=None, metavar="FILE.svg",
                    help="write the SVG here (atomic); without it the SVG is "
                         "written to stdout")
    cd.add_argument("--include-identifiers", action="store_true",
                    help="show the source recording's basename on a candidate "
                         "card; hidden by default (a card is shareable)")
    cd.set_defaults(func=_cmd_card)

    bdg = sub.add_parser(
        "badge",
        help="write a README badge (shields.io endpoint JSON) from a contract "
             "verify, suite run, or test run result, and print its Markdown",
        description=(
            "Write a shields.io endpoint JSON (label \"voice tested\", message "
            "\"hotato N/M pass\", green when every check passed, else red) "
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
            "Read a hotato envelope JSON (hotato run --format json > result.json) "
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

    # --- inspect: Level 1, read the CURRENT turn-taking config --------------
    ins = sub.add_parser(
        "inspect",
        help="read the current turn-taking config from a stack and normalize "
             "it (read-only)",
        description=(
            "Fetch (Vapi, Retell) or statically parse (LiveKit, Pipecat) the "
            "turn-taking configuration a target is actually running and "
            "normalize it into one model: interrupt_min_words, "
            "interrupt_voice_seconds, resume_backoff_seconds, "
            "endpointing_wait_seconds, backchannel_aware, plus the raw fields "
            "and provenance. Unknown or absent options are null with a note; "
            "values are never guessed. Suspicious values are surfaced as "
            "observations, not judgments. Read-only by construction: the only "
            "network calls are GETs, config files are parsed without being "
            "imported or executed, and nothing is ever written back."
        ),
        epilog=(
            _exit_codes_epilog("inspect") + "\n"
            "Examples:\n"
            "  hotato inspect --stack vapi --assistant-id ASSISTANT_ID\n"
            "  hotato inspect --stack retell --agent-id AGENT_ID\n"
            "  hotato inspect --stack livekit --config agent.py\n"
            "  hotato inspect --stack pipecat --config bot.py --format json\n"
            "\n"
            "vapi/retell read VAPI_API_KEY / RETELL_API_KEY for the one "
            "read-only GET."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ins.add_argument("--stack", required=True,
                     choices=["vapi", "retell", "livekit", "pipecat"],
                     help="which stack to inspect")
    ins.add_argument("--assistant-id", help="[vapi] assistant id to fetch")
    ins.add_argument("--agent-id", help="[retell] agent id to fetch")
    ins.add_argument("--config", metavar="FILE.py",
                     help="[livekit|pipecat] python config file to parse "
                          "statically (never imported or executed)")
    ins.add_argument("--api-key",
                     help="[vapi|retell] API key (else env VAPI_API_KEY / "
                          "RETELL_API_KEY); used for one read-only GET")
    _add_format_arg(ins)
    ins.set_defaults(func=_cmd_inspect)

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
            "(refusal on the threshold funnel, instrumentation "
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
            "Read a finished result -- a run envelope (hotato run --format "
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

    # --- fixture create: bad call moment -> permanent regression fixture ----
    fx = sub.add_parser(
        "fixture",
        help="turn a bad call moment into a permanent regression fixture "
             "(hotato fixture create / promote)",
        description=(
            "Fixture tooling for the regression loop (see "
            "docs/BAD-CALL-TO-CI.md)."
        ),
        epilog=_exit_codes_epilog("fixture"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    fxsub = fx.add_subparsers(dest="fixture_command", required=True,
                              metavar="create|promote")
    fc = fxsub.add_parser(
        "create",
        help="write scenarios/<id>.json + audio/<id>.example.wav from one "
             "call moment, validated by scoring it immediately",
        description=(
            "Turn ONE moment of a recording you already have into a fixture "
            "that `hotato run --scenarios DIR --audio DIR` scores forever. "
            "By default the audio is clipped around the event (--pre seconds "
            "before the onset, --post after) and the fixture onset is "
            "re-based to the clip; --no-clip keeps the full recording. The "
            "audio is always written as ONE two-channel WAV (caller on "
            "channel 0, agent on channel 1). The created fixture is scored "
            "immediately; an input that cannot be judged is refused with the "
            "reason (exit 2), never written as a fixture that would "
            "report a meaningless verdict. Offline; no accuracy percentage "
            "anywhere."
        ),
        epilog=(
            _exit_codes_epilog("fixture create") + "\n\n" + _LABEL_NOTE + "\n\n"
            "Examples:\n"
            "  hotato fixture create --stereo bad-call.wav --id refund-cutoff-001 "
            "--onset 42.18 --expect yield --max-talk-over 0.6 --out tests/hotato\n"
            "  hotato fixture create --caller c.wav --agent a.wav --id ack-hold-002 "
            "--onset 12.4 --expect hold --out tests/hotato\n"
            "  hotato run --scenarios tests/hotato/scenarios --audio tests/hotato/audio"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    fc.add_argument("--stereo", help="two-channel WAV (caller on one channel, agent on the other)")
    fc.add_argument("--caller", help="mono WAV of the caller channel (with --agent)")
    fc.add_argument("--agent", help="mono WAV of the agent channel (with --caller)")
    fc.add_argument("--id", required=True,
                    help="fixture id slug, e.g. refund-interruption-001")
    fc.add_argument("--title", default=None,
                    help="human title (default: the id with spaces)")
    fc.add_argument("--onset", type=float, required=True,
                    help="the moment (seconds into the SOURCE recording) the "
                         "caller took or attempted the floor")
    fc.add_argument("--expect", required=True, choices=["yield", "hold"],
                    help="YOUR label for the event: 'yield' (the agent should "
                         "stop for the caller) or 'hold' (the agent should "
                         "keep speaking)")
    fc.add_argument("--out", required=True, metavar="DIR",
                    help="fixture root; writes DIR/scenarios/<id>.json and "
                         "DIR/audio/<id>.example.wav")
    fc.add_argument("--stack", default="generic",
                    choices=["generic", "vapi", "twilio", "livekit",
                             "pipecat", "retell"],
                    help="voice stack the recording came from (labels the "
                         "validation fix knob only)")
    fc.add_argument("--max-talk-over", type=float, default=None,
                    help="[yield] fail the fixture if talk-over exceeds this many seconds")
    fc.add_argument("--max-time-to-yield", type=float, default=None,
                    help="[yield] fail the fixture if the yield is slower than this many seconds")
    fc.add_argument("--tags", default=None,
                    help="comma-separated tags for the scenario JSON")
    fc.add_argument("--category", default=None,
                    choices=["should_yield", "should_not_yield"],
                    help="scenario category (default: derived from --expect)")
    fc.add_argument("--pre", type=float, default=2.0,
                    help="seconds of audio kept BEFORE the onset when clipping (default 2.0)")
    fc.add_argument("--post", type=float, default=6.0,
                    help="seconds of audio kept AFTER the onset when clipping (default 6.0)")
    fc.add_argument("--no-clip", action="store_true",
                    help="keep the full recording and the original onset instead of clipping")
    fc.add_argument("--force", action="store_true",
                    help="overwrite an existing fixture with the same id")
    fc.add_argument("--caller-channel", type=_channel_arg, default=0)
    fc.add_argument("--agent-channel", type=_channel_arg, default=1)
    fc.add_argument("--reviewer", default=None, metavar="NAME",
                    help="the accountable human who reviewed this recording and "
                         "chose --expect; bound into the signed label-record. "
                         "A signed 'human'/'human-shared' authority is minted "
                         "only when this is given AND a human-review "
                         "confirmation holds (an interactive terminal, or "
                         "--i-attest-human-review); otherwise the label "
                         "degrades honestly to 'asserted'")
    fc.add_argument("--i-attest-human-review", action="store_true",
                    help="attest that a human actually reviewed this audio "
                         "(required to mint a signed label-record from a "
                         "non-interactive/CI invocation; a reviewer NAME alone "
                         "is only a claim, not proof a human looked)")
    _add_format_arg(fc, choices=("text", "json"))
    fc.set_defaults(func=_cmd_fixture_create)

    # --- fixture promote: sweep/analyze candidate -> regression fixture -----
    fp = fxsub.add_parser(
        "promote",
        help="promote one sweep/analyze candidate (FILE#N or FILE#CALL:N) "
             "into a permanent regression fixture",
        description=(
            "Promote a candidate moment from a `hotato sweep --format json` "
            "or `hotato analyze --format json` result into a fixture that "
            "`hotato run --scenarios DIR --audio DIR` scores forever. The "
            "ref names the result file and the candidate: FILE#N is the Nth "
            "candidate in the file (1-based, rank order -- the same #N rank "
            "the report shows); FILE#CALL:N is the Nth candidate from one "
            "call (its source file name, with or without the extension, or "
            "the pulled call id). The candidate carries the recording, the "
            "onset, and the kind, so unlike `fixture create` no --stereo "
            "and no --onset is needed; you add the label. The created "
            "fixture is scored immediately; a candidate that cannot be "
            "judged is refused with the reason (exit 2), never "
            "written as a fixture that would report a meaningless verdict. "
            "Offline; no accuracy percentage anywhere."
        ),
        epilog=(
            _exit_codes_epilog("fixture promote") + "\n\n" + _LABEL_NOTE
            + "\n\n"
            "Examples:\n"
            "  hotato scan --from vapi --demo --format json > hotato-sweep.json\n"
            "  hotato fixture promote hotato-sweep.json#3 --expect yield "
            "--id refund-cutoff-001 --out tests/hotato\n"
            "  hotato fixture promote analyze.json#call_abc123:2 --expect hold "
            "--id ack-hold-002 --out tests/hotato\n"
            "  hotato run --scenarios tests/hotato/scenarios --audio tests/hotato/audio"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    fp.add_argument("ref", metavar="CANDIDATE_REF",
                    help="which candidate: FILE#N or FILE#CALL:N, e.g. "
                         "hotato-sweep.json#3 or analyze.json#call_abc123:2")
    fp.add_argument("--expect", required=True, choices=["yield", "hold"],
                    help="YOUR label for the event: 'yield' (the agent should "
                         "stop for the caller) or 'hold' (the agent should "
                         "keep speaking)")
    fp.add_argument("--id", required=True,
                    help="fixture id slug, e.g. refund-interruption-001")
    fp.add_argument("--out", required=True, metavar="DIR",
                    help="fixture root; writes DIR/scenarios/<id>.json and "
                         "DIR/audio/<id>.example.wav")
    fp.add_argument("--folder", default=None, metavar="DIR",
                    help="folder holding the swept/analyzed recordings, for "
                         "when the folder recorded in the result file does "
                         "not resolve from here")
    fp.add_argument("--title", default=None,
                    help="human title (default: the id with spaces)")
    fp.add_argument("--stack", default="generic",
                    choices=["generic", "vapi", "twilio", "livekit",
                             "pipecat", "retell"],
                    help="voice stack the recording came from (labels the "
                         "validation fix knob only)")
    fp.add_argument("--max-talk-over", type=float, default=None,
                    help="[yield] fail the fixture if talk-over exceeds this many seconds")
    fp.add_argument("--max-time-to-yield", type=float, default=None,
                    help="[yield] fail the fixture if the yield is slower than this many seconds")
    fp.add_argument("--tags", default=None,
                    help="comma-separated tags for the scenario JSON")
    fp.add_argument("--pre", type=float, default=2.0,
                    help="seconds of audio kept BEFORE the onset when clipping (default 2.0)")
    fp.add_argument("--post", type=float, default=6.0,
                    help="seconds of audio kept AFTER the onset when clipping (default 6.0)")
    fp.add_argument("--no-clip", action="store_true",
                    help="keep the full recording and the original onset instead of clipping")
    fp.add_argument("--force", action="store_true",
                    help="overwrite an existing fixture with the same id")
    fp.add_argument("--caller-channel", type=_channel_arg, default=0)
    fp.add_argument("--agent-channel", type=_channel_arg, default=1)
    _add_format_arg(fp, choices=("text", "json"))
    fp.set_defaults(func=_cmd_fixture_promote)

    # --- regression: confirmed failure -> committed regression candidate -----
    #
    # `hotato regression prepare` projects ONE confirmed failure into a
    # sanitized, deterministic, committed regression candidate bundle LOCALLY.
    # It reuses the Failure Record projection (share-safe, no raw payload), the
    # conversation-test schema, and the corpus validator; it never uploads,
    # commits, opens a PR, or changes an agent. Consent/rights/license/redaction
    # metadata is read from VERSIONED files, never free-form on the command line.
    reg = sub.add_parser(
        "regression",
        help="prepare a committed regression candidate from one confirmed "
             "failure (hotato regression prepare)",
        description=(
            "Turn one confirmed failure into a sanitized, deterministic, "
            "committed regression candidate on disk. Prepares files locally "
            "and stops; it never uploads, commits, opens a pull request, or "
            "changes an agent."
        ),
        epilog=_exit_codes_epilog("regression"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    regsub = reg.add_subparsers(dest="regression_command", required=True,
                                metavar="prepare")
    rp2 = regsub.add_parser(
        "prepare",
        help="project one confirmed failure + versioned rights/redaction "
             "metadata into a share-safe regression candidate bundle",
        description=(
            "Project ONE confirmed failure into a sanitized, deterministic, "
            "committed regression candidate bundle, then stop for a human "
            "review. The source is a `hotato test run` / `suite run` / "
            "`contract verify` result saved with --format json (append "
            "SOURCE#SELECTOR to pick one failing entry), or an already-"
            "projected hotato.failure-record.v1 document. Rights and redaction "
            "metadata are read from VERSIONED files (never free-form "
            "consent/license strings on the command line); the tool validates "
            "that the required statements are PRESENT and well-typed but "
            "cannot judge whether they are correct. The bundle omits raw "
            "audio, transcript, tool, and state payloads and keeps evidence "
            "references and sha256 digests only; a private regression and a "
            "public corpus candidate use separate profiles. Identical inputs "
            "produce byte-identical files. Every refusal fails closed with no "
            "partial output at --out."
        ),
        epilog=(
            _exit_codes_epilog("regression prepare") + "\n\n"
            "Examples:\n"
            "  hotato test run checks.yaml --transcript call.json "
            "--format json > result.json\n"
            "  hotato regression prepare --from result.json --rights rights.json "
            "--redaction redaction.json --out staged/refund-postcondition\n"
            "  hotato regression prepare --from suite-run.json#refund-test "
            "--rights rights.json --redaction redaction.json --workspace . "
            "--out staged/refund-postcondition"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rp2.add_argument(
        "--from", dest="source", required=True, metavar="SOURCE",
        help="the confirmed-failure source: a hotato test-run / suite-run / "
             "contract-verify result JSON (append SOURCE#SELECTOR to pick one "
             "failing entry), or a hotato.failure-record.v1 document")
    rp2.add_argument(
        "--rights", required=True, metavar="FILE",
        help="versioned rights.json: contributor, source description, rights "
             "basis, license, consent/permitted-use, private-data review "
             "state, origin (captured|simulated), intended_use, public_release")
    rp2.add_argument(
        "--redaction", required=True, metavar="FILE",
        help="versioned redaction.json: method, reviewer, "
             "completeness_declared, optional unredacted_sentinels and audio "
             "codec/channel mapping")
    rp2.add_argument(
        "--out", required=True, metavar="DIR",
        help="destination bundle directory (must not exist unless --force); "
             "built in a temp dir and moved into place with one atomic rename")
    rp2.add_argument(
        "--workspace", default=None, metavar="DIR",
        help="the declared workspace evidence locators must resolve inside "
             "(default: the source file's directory); a traversal or symlink "
             "escape is refused")
    rp2.add_argument(
        "--record", default=None, metavar="FILE",
        help="optional already-projected hotato.failure-record.v1 to cross-"
             "check by content address; a mismatch is refused")
    rp2.add_argument("--force", action="store_true",
                     help="replace an existing --out directory")
    _add_format_arg(rp2, choices=("text", "json"))
    rp2.set_defaults(func=_cmd_regression_prepare)

    # --- counterexample: one failure -> proof-statused runnable capsule -----
    cx = sub.add_parser(
        "counterexample",
        help=(
            "compile one deterministic failure into an offline regression "
            "capsule with explicit proof status"
        ),
        description=(
            "Reduce one failing scripted scenario while preserving the exact "
            "typed deterministic assertion failure. Every accepted deletion is "
            "re-evaluated through Hotato's existing assertion engine. The default "
            "path is offline, stdlib-only, and atomic. A completed final deletion "
            "pass earns '1-minimal under hotato.reducers.v1 with the recorded "
            "observation-scope freezes'; a spent budget is "
            "reported separately and never upgraded into a minimality claim."
        ),
        epilog=_exit_codes_epilog("counterexample"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cxsub = cx.add_subparsers(
        dest="counterexample_command", required=True,
        metavar="compile|verify|reproduce|inspect|export|predicate",
    )

    cxc = cxsub.add_parser(
        "compile",
        help="reduce one failing scenario/test pair and emit a .hotato-repro directory",
        description=(
            "Compile one private runnable counterexample. V1 accepts a deterministic "
            "hotato.scenario plus conversation-test and a unique supported "
            "deterministic assertion id. Model-judged targets, DTMF, external "
            "timing bundles, custom policy-pack paths, and unsupported scripted-"
            "evidence shapes are refused. The output path must not exist."
        ),
        epilog=(
            _exit_codes_epilog("counterexample compile") + "\n\n"
            "Example:\n"
            "  hotato counterexample compile --scenario refund.scenario.json "
            "--test refund.test.json --target refund-posted "
            "--out repros/refund-posted.hotato-repro"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cxc.add_argument("--scenario", required=True, metavar="FILE",
                     help="deterministic hotato.scenario JSON/YAML-subset file")
    cxc.add_argument("--test", required=True, metavar="FILE",
                     help="conversation-test containing the target deterministic assertion")
    cxc.add_argument("--target", required=True, metavar="ASSERTION_ID",
                     help="unique supported assertion id in assertions.deterministic")
    cxc.add_argument("--out", required=True, metavar="DIR",
                     help="new .hotato-repro directory; built then atomically promoted")
    cxc.add_argument("--workspace", default=None, metavar="DIR",
                     help="root both input files must resolve inside (default: their common parent)")
    cxc.add_argument("--budget", type=int, default=512,
                     help="maximum uncached candidate evaluations (default 512; hard max 100000)")
    cxc.add_argument("--seed", type=int, default=None,
                     help="scripted replay seed (default: scenario.seed or 0)")
    _add_format_arg(cxc, choices=("text", "json"))
    cxc.set_defaults(func=_cmd_counterexample_compile)

    cxv = cxsub.add_parser(
        "verify",
        help="independently verify integrity, exact failure replay, and claimed minimality",
        epilog=_exit_codes_epilog("counterexample verify"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cxv.add_argument("path", metavar="DIR", help="private runnable .hotato-repro directory")
    _add_format_arg(cxv, choices=("text", "json"))
    cxv.set_defaults(func=_cmd_counterexample_verify)

    cxr = cxsub.add_parser(
        "reproduce",
        help="run the reduced fixture under the current evaluator without asserting provenance equality",
        description=(
            "Check whether the source-selected structured failure branch still "
            "occurs under the current "
            "Hotato evaluator. Integrity and the delete-only source-to-fixture chain "
            "remain enforced. Historical intermediate verdicts are not replayed when "
            "the evaluator differs; use verify for the full proof audit."
        ),
        epilog=_exit_codes_epilog("counterexample reproduce"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cxr.add_argument("path", metavar="DIR", help="private runnable .hotato-repro directory")
    _add_format_arg(cxr, choices=("text", "json"))
    cxr.set_defaults(func=_cmd_counterexample_reproduce)

    cxi = cxsub.add_parser(
        "inspect",
        help="print an integrity-checked capsule summary without executing it",
        epilog=_exit_codes_epilog("counterexample inspect"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cxi.add_argument("path", metavar="DIR")
    _add_format_arg(cxi, choices=("text", "json"))
    cxi.set_defaults(func=_cmd_counterexample_inspect)

    cxe = cxsub.add_parser(
        "export",
        help="derive a non-runnable share-safe projection after private verification",
        epilog=_exit_codes_epilog("counterexample export"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cxe.add_argument("path", metavar="DIR", help="verified private runnable capsule")
    cxe.add_argument("--out", required=True, metavar="DIR", help="new share-safe directory")
    cxe.add_argument("--profile", default="share-safe-v1", choices=("share-safe-v1",))
    _add_format_arg(cxe, choices=("text", "json"))
    cxe.set_defaults(func=_cmd_counterexample_export)

    cxp = cxsub.add_parser(
        "predicate",
        help="evaluator git-bisect predicate: target present=1, absent=0, untestable=125",
        epilog=_exit_codes_epilog("counterexample predicate"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cxp.add_argument("path", metavar="DIR")
    cxp.set_defaults(func=_cmd_counterexample_predicate)

    # --- contract: the portable failure contract -----------------------------
    ct = sub.add_parser(
        "contract",
        help="turn a bad call moment into a portable, CI-enforced failure "
             "contract (hotato contract create/verify/inspect/pack/unpack)",
        description=(
            "Failure-contract tooling: create a self-contained "
            "<id>.hotato bundle from a real call moment (audio, frame "
            "evidence, an input-health report, a shareable card, and a CI "
            "policy), verify a directory of contracts for CI, inspect one, "
            "and pack/unpack the bundle as a single portable archive. See "
            "docs/CONTRACTS.md."
        ),
        epilog=_exit_codes_epilog("contract"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ctsub = ct.add_subparsers(dest="contract_command", required=True,
                              metavar="create|verify|inspect|pack|unpack")

    cc = ctsub.add_parser(
        "create",
        help="write a <id>.hotato bundle from one call moment, validated by "
             "scoring it immediately",
        description=(
            "Turn ONE moment of a recording you already have into a "
            "portable failure contract: contract.json, the (clipped) "
            "audio, frame-level evidence, an input-health (trust) report, a "
            "shareable SVG card, a CI policy, and the exact replay/CI "
            "commands. Reuses the same round-trip scorability guarantee "
            "`fixture create` gives: a not-scorable moment is refused with "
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
            "  hotato contract create --from-candidate hotato-sweep.json#1 "
            "--expect yield --id refund-cutoff-001 --out contracts\n"
            "  hotato contract create --stereo bad-call.wav --onset 42.18 "
            "--expect yield --id refund-cutoff-001 --out contracts\n"
            "  hotato contract verify contracts/ --junit contracts-junit.xml"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cc.add_argument("--from-candidate", metavar="FILE#N",
                    help="a hotato scan --from/analyze --format json candidate ref "
                         "(FILE#N or FILE#CALL:N); resolves the source "
                         "recording and onset the same way `fixture promote` "
                         "does")
    cc.add_argument("--stereo", help="two-channel WAV (caller on one channel, "
                                     "agent on the other)")
    cc.add_argument("--caller", help="mono WAV of the caller channel (with --agent)")
    cc.add_argument("--agent", help="mono WAV of the agent channel (with --caller)")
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
                         "hotato.replay.v1 bridge). Requires --replay")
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
                         "(default 10)")
    cv.add_argument("--replay-allow-remote", action="store_true",
                    help="allow a non-loopback wss:// replay target (sends the "
                         "pinned caller audio off this machine)")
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

    # --- trace: the observability bridge (voice_trace.v1) --------------------
    tr = sub.add_parser(
        "trace",
        help="attach an OTel-flavored voice trace to a failure contract "
             "(hotato trace ingest/attach/export)",
        description=(
            "Bridge a voice-pipeline trace (audio activity, TTS cancel/"
            "stop, ASR partials, tool calls, ...) into a failure contract's "
            "evidence, so a talk-over is not just a measured span but "
            "'evidence suggests TTS cancellation lagged: cancel requested "
            "at 42.40s, audio stopped at 43.60s'. Stays open and local: "
            "never a hosted trace store, never a network call. See "
            "docs/TRACE.md and docs/OTEL.md."
        ),
        epilog=_exit_codes_epilog("trace"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    trsub = tr.add_subparsers(dest="trace_command", required=True,
                              metavar="ingest|attach|export|latency")

    ti = trsub.add_parser(
        "ingest",
        help="parse an OTel-flavored source into hotato.voice_trace.v1 "
             "JSONL",
        description=(
            "Parse --otel FILE (a standard OTel JSON export with a "
            "top-level resourceSpans array, OR hotato's own documented "
            "per-line bridge JSONL -- see docs/OTEL.md) into "
            "hotato.voice_trace.v1 and write it as JSONL (one meta line, "
            "then one line per span, same convention evidence/frames.jsonl "
            "uses). NOT full OTel wire-protocol coverage: only span name, "
            "start/end time, attributes, and span events are read; an "
            "unrecognized span name is passed through unchanged rather "
            "than dropped."
        ),
        epilog=(
            _exit_codes_epilog("trace ingest") + "\n\n"
            "Examples:\n"
            "  hotato trace ingest --otel traces.jsonl --out voice_trace.jsonl\n"
            "  hotato trace ingest --otel export.json --out voice_trace.jsonl "
            "--stack vapi --include-identifiers --include-text"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ti.add_argument("--otel", required=True, metavar="FILE",
                    help="an OTel JSON export (resourceSpans) or hotato's "
                         "OTel bridge JSONL")
    ti.add_argument("--out", required=True, metavar="PATH",
                    help="voice_trace.jsonl path to write")
    ti.add_argument("--call-id", default=None,
                    help="override/attach a call id (redacted unless "
                         "--include-identifiers)")
    ti.add_argument("--stack", default=None,
                    help="override/attach the deployment stack (default: "
                         "read from the source's resource attributes)")
    ti.add_argument("--agent-id", default=None,
                    help="override/attach an agent id (redacted unless "
                         "--include-identifiers)")
    ti.add_argument("--git-sha", default=None,
                    help="override/attach the deployment git SHA")
    ti.add_argument("--config-hash", default=None,
                    help="override/attach the deployment config hash")
    ti.add_argument("--include-identifiers", action="store_true",
                    help="keep call_id and deployment.agent_id instead of "
                         "redacting them (default: redacted)")
    ti.add_argument("--include-text", action="store_true",
                    help="keep an asr_partial span's transcript text "
                         "instead of redacting it (default: redacted; "
                         "text_redacted stays true either way it is stated)")
    ti.add_argument("--force", action="store_true",
                    help="overwrite an existing --out file")
    _add_format_arg(ti, choices=("text", "json"))
    ti.set_defaults(func=_cmd_trace_ingest)

    ta = trsub.add_parser(
        "attach",
        help="write a voice trace into a contract bundle and re-render its "
             "evidence timeline with the trace's events drawn as an "
             "aligned row",
        description=(
            "Copy --trace (a hotato.voice_trace.v1 JSONL from `trace "
            "ingest`) into <bundle>/traces/voice_trace.jsonl and re-render "
            "evidence/timeline.html. Rebuilds the timeline from the "
            "bundle's OWN evidence/frames.jsonl and contract.json -- never "
            "re-runs the VAD or diarizer, so this never needs the "
            "diarization extra installed and never re-scores the audio."
        ),
        epilog=(
            _exit_codes_epilog("trace attach") + "\n\n"
            "Examples:\n"
            "  hotato trace attach contracts/refund-cutoff-001.hotato "
            "--trace voice_trace.jsonl"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ta.add_argument("bundle", metavar="BUNDLE_DIR",
                    help="a <id>.hotato contract bundle directory")
    ta.add_argument("--trace", required=True, metavar="PATH",
                    help="a hotato.voice_trace.v1 JSONL file (from `hotato "
                         "trace ingest`)")
    ta.add_argument("--force", action="store_true",
                    help="replace an already-attached trace")
    _add_format_arg(ta, choices=("text", "json"))
    ta.set_defaults(func=_cmd_trace_attach)

    te = trsub.add_parser(
        "export",
        help="write a voice trace back out as OTel-flavored bridge JSONL "
             "or as OTLP/JSON with the hotato voice conventions",
        description=(
            "Write <bundle>/traces/voice_trace.jsonl (or a voice_trace.jsonl "
            "file given directly) back out. --format otel writes hotato's "
            "OTel-flavored bridge JSONL -- the same shape `trace ingest` "
            "reads, so ingest -> attach -> export -> ingest round-trips "
            "the same spans. --format otlp-json writes a standard OTLP/JSON "
            "export carrying the hotato voice semantic conventions "
            "(voice.conversation and voice.turn spans, hotato.voice.* "
            "attributes: turn boundaries, barge-in, talk-over, STT / "
            "end-of-turn / LLM / TTS latency, time to first audio); see "
            "docs/OTEL-VOICE-CONVENTIONS.md."
        ),
        epilog=(
            _exit_codes_epilog("trace export") + "\n\n"
            "Examples:\n"
            "  hotato trace export contracts/refund-cutoff-001.hotato "
            "--format otel --out otel.jsonl\n"
            "  hotato trace export voice_trace.jsonl --format otlp-json "
            "--out otlp.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    te.add_argument("bundle", metavar="BUNDLE_DIR",
                    help="a <id>.hotato contract bundle directory, or a "
                         "voice_trace.jsonl file")
    te.add_argument("--format", default="otel", choices=["otel", "otlp-json"],
                    help="export format: 'otel' (hotato's OTel bridge JSONL, "
                         "the default) or 'otlp-json' (standard OTLP/JSON "
                         "with the hotato voice conventions)")
    te.add_argument("--out", required=True, metavar="PATH",
                    help="path to write the exported JSONL")
    te.add_argument("--force", action="store_true",
                    help="overwrite an existing --out file")
    te.add_argument("--json", action="store_true",
                    help="print the machine result summary instead of text "
                         "(--format is already claimed by the export "
                         "format on this subcommand)")
    te.set_defaults(func=_cmd_trace_export)

    tl = trsub.add_parser(
        "latency",
        help="per-stage latency per turn (STT, LLM first token and total, "
             "TTS first byte, end to end) with per-call P50/P95",
        description=(
            "Read --otel FILE (the same shapes `trace ingest` reads: a "
            "standard OTel JSON export, a Collector file-exporter JSONL of "
            "such exports, hotato's bridge JSONL, or an ingested "
            "voice_trace.jsonl) and compute, per turn, the STT latency, the "
            "LLM time to first token and total, the TTS time to first byte, "
            "and the end-to-end response latency, from the span names and "
            "attributes Pipecat and LiveKit Agents emit (see "
            "docs/LATENCY-STAGES.md). Then per call, per stage: P50 and P95 "
            "by the nearest-rank method with n shown; a stage measured on "
            "fewer than 5 turns reads INCONCLUSIVE instead of percentiles. "
            "Offline; reads the file only."
        ),
        epilog=(
            _exit_codes_epilog("trace latency") + "\n\n"
            "Examples:\n"
            "  hotato trace latency --otel pipecat-trace.json\n"
            "  hotato trace latency --otel livekit-trace.json --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    tl.add_argument("--otel", required=True, metavar="FILE",
                    help="an OTel JSON export (resourceSpans), a JSONL of "
                         "them, hotato's OTel bridge JSONL, or a "
                         "voice_trace.jsonl")
    _add_format_arg(tl, choices=("text", "json"))
    tl.set_defaults(func=_cmd_trace_latency)

    # --- observe: local-first, deterministic LLM/voice observability --------
    ob = sub.add_parser(
        "observe",
        help="local-first, deterministic observability over voice traces "
             "(hotato observe capture/cost/percentiles/report)",
        description=(
            "The observability an LLM or voice agent already emits as "
            "OpenTelemetry spans, read on your machine instead of shipped to "
            "an account. Capture a process's spans through a local file sink "
            "(no account, no config, and hotato opens no socket and makes no "
            "network call of its own), then roll up per-model token cost, "
            "latency percentiles, and one self-contained HTML report. Tokens "
            "are facts from the spans; USD is a local estimate from a price "
            "table you keep; a value no span reported reads 'not captured', "
            "never 0. See docs/OBSERVE.md."
        ),
        epilog=_exit_codes_epilog("observe"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    obsub = ob.add_subparsers(dest="observe_command", required=True,
                              metavar="capture|cost|percentiles|report")

    oc = obsub.add_parser(
        "capture",
        help="run a command, capture its OTel spans to a local file, and "
             "ingest them into a voice trace",
        description=(
            "Run `-- <command...>` with a LOCAL FILE SINK wired through its "
            "environment: HOTATO_OTEL_FILE plus a file:// OTLP endpoint and "
            "OTEL_EXPORTER_OTLP_PROTOCOL=http/json. Any OTel-emitting process "
            "(or one that writes hotato's OTel bridge JSONL to "
            "$HOTATO_OTEL_FILE) is captured with zero account and zero "
            "config; hotato adds no socket, no listener, and no network of "
            "its own. On exit the captured spans are ingested through the "
            "same `trace ingest` path into --out, and a one-screen summary "
            "(span count, per-hop latency, token totals) is printed. The "
            "child's own network is the child's business."
        ),
        epilog=(
            _exit_codes_epilog("observe capture") + "\n\n"
            "Examples:\n"
            "  hotato observe capture --out voice_trace.jsonl -- python agent.py\n"
            "  hotato observe capture --out run.jsonl --force -- node index.js"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    oc.add_argument("--out", default="voice_trace.jsonl", metavar="PATH",
                    help="voice_trace.jsonl to write (default voice_trace.jsonl)")
    oc.add_argument("--force", action="store_true",
                    help="overwrite an existing --out file")
    _add_format_arg(oc, choices=("text", "json"))
    oc.add_argument("command", nargs=argparse.REMAINDER,
                    metavar="-- COMMAND [ARGS...]",
                    help="the command to run, after a `--` separator")
    oc.set_defaults(func=_cmd_observe_capture)

    ocst = obsub.add_parser(
        "cost",
        help="roll up per-model LLM token usage (and an estimated USD cost "
             "with --prices) from a voice trace",
        description=(
            "Sum each span's LLM token usage -- gen_ai.usage.input_tokens / "
            "output_tokens / cached / reasoning, by first-match alias -- per "
            "model and in total. Tokens are facts read from the spans. With "
            "--prices (a LOCAL per-model $/1M table, or 'starter' for the "
            "bundled one) an estimated USD cost is added, labeled 'estimated "
            "from <table>'. A category no span reported reads 'not captured' "
            "(null plus a missing-span count), never 0; a model with no price "
            "row is unpriced (null), never a guessed rate."
        ),
        epilog=(
            _exit_codes_epilog("observe cost") + "\n\n"
            "Examples:\n"
            "  hotato observe cost voice_trace.jsonl\n"
            "  hotato observe cost voice_trace.jsonl --prices starter\n"
            "  hotato observe cost voice_trace.jsonl --prices my-rates.yaml --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ocst.add_argument("trace", metavar="voice_trace.jsonl",
                      help="a hotato.voice_trace.v1 JSONL file")
    ocst.add_argument("--prices", default=None, metavar="FILE",
                      help="a LOCAL per-model $/1M price table (YAML or JSON), "
                           "or 'starter' for the bundled table; without it "
                           "USD stays null and only token facts are reported")
    _add_format_arg(ocst, choices=("text", "json"))
    ocst.set_defaults(func=_cmd_observe_cost)

    opct = obsub.add_parser(
        "percentiles",
        help="p50/p90/p99 of per-hop and end-to-end latency over a folder of "
             "traces (nearest-rank)",
        description=(
            "Over every readable voice trace in DIR, report p50 / p90 / p99 "
            "of each per-hop latency (STT, LLM, tool, TTS, transport) and of "
            "end-to-end latency by the nearest-rank method "
            "(hotato._stats.nearest_rank): with the measured values sorted "
            "and n of them, rank = ceil(q*n) and the percentile is the value "
            "at that rank, so every percentile is an observed measurement. A "
            "trace that did not capture a hop is excluded with the excluded "
            "count shown, never counted as 0."
        ),
        epilog=(
            _exit_codes_epilog("observe percentiles") + "\n\n"
            "Examples:\n"
            "  hotato observe percentiles traces/\n"
            "  hotato observe percentiles traces/ --html latency.html --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    opct.add_argument("dir", metavar="DIR",
                      help="a folder of ingested voice_trace.jsonl files")
    opct.add_argument("--html", default=None, metavar="PATH",
                      help="also write a self-contained HTML latency panel here")
    _add_format_arg(opct, choices=("text", "json"))
    opct.set_defaults(func=_cmd_observe_percentiles)

    orpt = obsub.add_parser(
        "report",
        help="write one self-contained HTML summary of a folder of traces "
             "(latency percentiles, token totals, worst traces)",
        description=(
            "Summarize every readable voice trace in DIR into ONE "
            "self-contained HTML page (inline CSS and SVG, no external "
            "request): trace and span counts, per-hop latency and its "
            "percentiles, per-model token totals and an estimated USD line "
            "(with --prices), and links to the slowest traces. Every number "
            "is derived on your machine."
        ),
        epilog=(
            _exit_codes_epilog("observe report") + "\n\n"
            "Examples:\n"
            "  hotato observe report traces/ --out observe.html\n"
            "  hotato observe report traces/ --out observe.html --prices starter"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    orpt.add_argument("dir", metavar="DIR",
                      help="a folder of ingested voice_trace.jsonl files")
    orpt.add_argument("--out", default="observe.html", metavar="PATH",
                      help="the HTML file to write (default observe.html)")
    orpt.add_argument("--prices", default=None, metavar="FILE",
                      help="a LOCAL per-model $/1M price table (YAML or JSON), "
                           "or 'starter'; adds an estimated USD line")
    orpt.add_argument("--force", action="store_true",
                      help="overwrite an existing --out file")
    _add_format_arg(orpt, choices=("text", "json"))
    orpt.set_defaults(func=_cmd_observe_report)

    # --- assert: the deterministic assertion engine (assert.v1) -------------

    asrt = sub.add_parser(
        "assert",
        help="run a deterministic assertions.yaml against a call's "
             "transcript/spans/timing (phrase/pii/policy/tool_call/outcome)",
        description=(
            "The deterministic/judge split made structural: phrase, pii, policy, "
            "tool_call, and outcome assertions -- every one of them pure "
            "regex/checksum/span-lookup, never a model call. The summary "
            "always splits deterministic pass/fail/inconclusive counts "
            "from a separate judge count and never emits a merged score "
            "(a judge kind is a separate, quarantined capability, not "
            "built here)."
        ),
        epilog=_exit_codes_epilog("assert"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    asub = asrt.add_subparsers(dest="assert_command", required=True,
                               metavar="init|run|packs")

    ai = asub.add_parser(
        "init",
        help="write a starter assertions.yaml inferred from a trace's "
             "tool_call spans (+ timing, with --stereo)",
        description=(
            "Infer a starter assertions.yaml from --from-trace (a "
            "hotato.voice_trace.v1 JSONL, from `hotato trace ingest`): one "
            "tool_call 'was it called' assertion per distinct tool seen, "
            "a require_order assertion when 2+ distinct tools were "
            "observed, and -- only with --stereo -- one outcome "
            "field_present starter grounded in that recording's own "
            "scored verdict. A STARTER the user edits, never a claim "
            "these are the RIGHT assertions for the call."
        ),
        epilog=(
            _exit_codes_epilog("assert init") + "\n\n"
            "Examples:\n"
            "  hotato assert init --from-trace voice_trace.jsonl\n"
            "  hotato assert init --from-trace voice_trace.jsonl "
            "--stereo call.wav --out assertions.yaml"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ai.add_argument("--from-trace", required=True, metavar="FILE",
                    help="a hotato.voice_trace.v1 JSONL (from `hotato "
                         "trace ingest`)")
    ai.add_argument("--stereo", default=None, metavar="WAV",
                    help="also score this recording to seed a timing-based "
                         "outcome starter (optional; the trace's tool_call "
                         "spans alone are enough for the tool_call "
                         "starters)")
    ai.add_argument("--out", default="assertions.yaml", metavar="PATH",
                    help="assertions.yaml path to write (default "
                         "assertions.yaml)")
    ai.add_argument("--force", action="store_true",
                    help="overwrite an existing --out file")
    _add_format_arg(ai, choices=("text", "json"))
    ai.set_defaults(func=_cmd_assert_init)

    ar = asub.add_parser(
        "run",
        help="evaluate an assertions.yaml against a call's transcript/"
             "spans/timing",
        description=(
            "Build a Context from --transcript (or --transcribe over "
            "--stereo), --trace, and -- via --stereo -- a freshly scored "
            "run's timing, then evaluate --assertions against it. Every "
            "one of the 5 kinds here is deterministic; --format text "
            "prints per-kind PASS/FAIL/INCONCLUSIVE counts, and the judge "
            "count separately -- never one merged number. By default an "
            "INCONCLUSIVE (missing-input) result never fails the run; a "
            "CI/compliance suite can make it gate with --inconclusive-policy "
            "fail or refuse (or the same key in the assertions file)."
        ),
        epilog=(
            _exit_codes_epilog("assert run") + "\n\n"
            "Examples:\n"
            "  hotato assert run --transcript call.transcript.json "
            "--assertions assertions.yaml\n"
            "  hotato assert run --stereo call.wav --trace "
            "voice_trace.jsonl --assertions assertions.yaml\n"
            "  hotato assert run --stereo call.wav --transcribe "
            "--assertions assertions.yaml --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ar.add_argument("--assertions", default=None, metavar="FILE",
                    help="the assertions.yaml (or equivalent JSON) file to "
                         "evaluate; optional when one or more --pack is given "
                         "(at least one assertion source is required)")
    ar.add_argument("--pack", action="append", default=None, metavar="NAME",
                    help="merge a bundled assertion pack's checks into this "
                         "run (repeatable); list packs with `hotato assert "
                         "packs`. Combined with --assertions, or used alone. A "
                         "duplicate assertion id across the merged sources is a "
                         "usage error")
    ar.add_argument("--stereo", default=None, metavar="WAV",
                    help="score this recording for timing context "
                         "(outcome's field_present) and, with --transcribe, "
                         "as the ASR input")
    ar.add_argument("--transcript", default=None, metavar="FILE",
                    help="a transcript JSON file (a plain array of {role, "
                         "text, start, end} turns, or the {\"segments\": "
                         "[...]} shape hotato.transcribe / the MCP surface "
                         "write) -- lets assert run work fully without the "
                         "[transcribe] extra; never combined with "
                         "--transcribe")
    ar.add_argument("--transcribe", action="store_true",
                    help="transcribe --stereo with faster-whisper (the "
                         "[transcribe] extra) instead of passing "
                         "--transcript; requires --stereo")
    ar.add_argument("--transcribe-model", default="base.en", metavar="NAME",
                    help="faster-whisper model name for --transcribe "
                         "(default base.en)")
    ar.add_argument("--transcribe-device", default="auto",
                    choices=["auto", "cpu", "cuda"],
                    help="device for --transcribe (default auto: cuda if "
                         "available, else cpu)")
    ar.add_argument("--transcribe-cache-dir", default=None, metavar="DIR",
                    help="the content-addressed transcript cache (default: "
                         "~/.hotato/transcribe-cache); a cache hit replays a "
                         "byte-identical transcript and skips the model")
    ar.add_argument("--no-transcribe-cache", action="store_true",
                    help="re-transcribe fresh and DIFF against the cached "
                         "transcript, surfacing drift instead of replaying")
    ar.add_argument("--no-transcribe-store", action="store_true",
                    help="do not read or write the transcript cache at all "
                         "(every --transcribe run transcribes fresh; no "
                         "drift baseline is kept)")
    ar.add_argument("--trace", default=None, metavar="FILE",
                    help="a hotato.voice_trace.v1 JSONL (from `hotato "
                         "trace ingest`); tool_call assertions read only "
                         "these spans, never transcript text")
    ar.add_argument("--inconclusive-policy", default=None,
                    choices=["report", "fail", "refuse"],
                    help="how an INCONCLUSIVE (missing required input) result "
                         "gates the exit code: report (default) never fails "
                         "on inconclusive; fail treats it like a FAIL (exit "
                         "1); refuse withholds a verdict (exit 2, precedence "
                         "over a FAIL). Overrides any inconclusive_policy in "
                         "the --assertions file; CI/compliance suites should "
                         "set fail or refuse")
    _add_metrics_arg(ar)
    _add_format_arg(ar, choices=("text", "json"))
    ar.set_defaults(func=_cmd_assert_run)

    ap_ = asub.add_parser(
        "packs",
        help="list the bundled, deterministic assertion packs you can merge "
             "into a run with `assert run --pack`",
        description=(
            "List the curated assertion packs that ship in the wheel "
            "(required-disclosure, prohibited-language, pii-leak, "
            "identity-verification-order). Each pack is a set of assert.v1 "
            "assertions built only from the deterministic, offline, model-free "
            "kinds; merge one or more into a run with `hotato assert run --pack "
            "NAME`. Every check measures a deterministic signal (a phrase "
            "present or absent, a detector hit, a phrase ordering), never "
            "intent, and no pack makes a certification claim."
        ),
        epilog=(
            _exit_codes_epilog("assert packs") + "\n\n"
            "Examples:\n"
            "  hotato assert packs\n"
            "  hotato assert packs --format json\n"
            "  hotato assert run --pack pii-leak --pack required-disclosure "
            "--transcript call.transcript.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_format_arg(ap_, choices=("text", "json"))
    ap_.set_defaults(func=_cmd_assert_packs)

    am_ = asub.add_parser(
        "metrics",
        help="list the custom metric plugins hotato can find (your own checks, "
             "written as Python functions)",
        description=(
            "List the custom metrics found in ./hotato_metrics/, in each "
            "--metrics PATH, and in installed packages' 'hotato.metrics' entry "
            "points: each metric's name, lane (deterministic or judged), version, "
            "declared inputs and source file. Listing imports the plugin files. "
            "Reference a deterministic metric from an assertions file as "
            "{kind: custom, metric: NAME}; a judged one from a rubrics file or a "
            "conversation test's assertions.rubric the same way. See "
            "docs/CUSTOM-METRICS.md."
        ),
        epilog=(
            _exit_codes_epilog("assert metrics") + "\n\n"
            "Examples:\n"
            "  hotato assert metrics\n"
            "  hotato assert metrics --metrics examples/custom-metrics/hotato_metrics "
            "--format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_metrics_arg(am_)
    _add_format_arg(am_, choices=("text", "json"))
    am_.set_defaults(func=_cmd_assert_metrics)

    # --- test: the Phase-1 EXIT -- one conversation-test file end to end -----
    tst = sub.add_parser(
        "test",
        help="evaluate a conversation-test file against a supplied call and "
             "emit the per-dimension scorecard + conversation artifact",
        description=(
            "The Phase-1 conversation-QA entry point: one conversation-test "
            "file drives a deterministic evaluation of a supplied call, "
            "producing a per-dimension scorecard and a digest-bound "
            "conversation artifact. Success is a boolean over named conditions "
            "-- never a blended score."
        ),
        epilog=_exit_codes_epilog("test"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    tstsub = tst.add_subparsers(dest="test_command", required=True,
                                metavar="{run,new,from-call}")
    tr_ = tstsub.add_parser(
        "run",
        help="evaluate one conversation-test.yaml against a supplied "
             "transcript/trace/state/audio",
        description=(
            "Load + validate a conversation-test file, build a Context from "
            "the supplied --transcript / --trace / --state / --audio (scored "
            "for timing), evaluate the DETERMINISTIC assertion lane (the "
            "model-judged rubric lane is quarantined until Phase 3 -> "
            "INCONCLUSIVE), evaluate the file's success.required conditions, "
            "bind the evidence into a hotato.conversation.v1 artifact (--out), "
            "and render the unified report + per-dimension scorecard. There is "
            "NO overall_score anywhere. Missing input leaves a check "
            "INCONCLUSIVE, never guessed. The exit code honors the file's "
            "inconclusive_policy (report/fail/refuse) exactly as `assert run`, "
            "raised to non-zero when a success.required condition fails. "
            "--repetitions N runs the deterministic lane N times and reports the "
            "per-run outcomes, the run count, AND a real reliability aggregate "
            "(pass@1 / pass@k / pass^k + a Wilson CI); with N>1 that aggregate is "
            "threaded into the report's Reliability dimension. Every run scores "
            "the same recording, so the lane has zero variance and pass^k == "
            "pass@1 -- honest, never fabricated, never blended."
        ),
        epilog=(
            _exit_codes_epilog("test run") + "\n\n"
            "Examples:\n"
            "  hotato test run refund.yaml --agent support-v3 "
            "--audio call.wav --trace voice_trace.jsonl "
            "--transcript call.transcript.json --out ./conv-artifact\n"
            "  hotato test run refund.yaml --agent support-v3 "
            "--trace voice_trace.jsonl --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    tr_.add_argument("test_file", metavar="conversation-test.yaml|cases",
                     help="the conversation-test.v1 file to evaluate, OR a "
                          "case directory / persona+goal case file for "
                          "simulated conversations (docs/TESTS.md)")
    tr_.add_argument("--agent", required=True, metavar="ID",
                     help="agent_id under test (recorded on the conversation "
                          "artifact); in simulated-conversation mode the "
                          "target: chat:URL, vapi:ASSISTANT_ID or "
                          "retell:AGENT_ID")
    tr_.add_argument("--transcript", default=None, metavar="FILE",
                     help="a transcript JSON (a {role,text,start,end} array or "
                          "the {\"segments\": [...]} shape); phrase/pii/count "
                          "checks read it, absent -> those are INCONCLUSIVE")
    tr_.add_argument("--trace", default=None, metavar="FILE",
                     help="a hotato.voice_trace.v1 JSONL (from `hotato trace "
                          "ingest`); tool_call/tool_result/sequence/latency "
                          "checks read only these spans, absent -> INCONCLUSIVE")
    tr_.add_argument("--state", default=None, metavar="FILE",
                     help="a mock state-adapter sandbox (JSON, or SQLite by "
                          "extension) the state/state_change (Authority 2) "
                          "checks query; absent -> those are INCONCLUSIVE")
    tr_.add_argument("--audio", nargs="+", default=None,
                     metavar="WAV",
                     help="ONE dual-channel recording, or TWO mono files "
                          "(caller agent), scored for the timing context and "
                          "the report timeline; the single dual-channel form is "
                          "bound into the artifact's audio slot")
    tr_.add_argument("--repetitions", type=int, default=None, metavar="N",
                     help="run the deterministic lane N times (default: the "
                          "file's repetitions, else 1); reports the per-run "
                          "outcomes + a real reliability aggregate (pass@1 / "
                          "pass@k / pass^k + Wilson CI), threaded into the "
                          "report's Reliability dimension when N>1")
    tr_.add_argument("--out", default=None, metavar="DIR",
                     help="write the conversation artifact (conversation.json + "
                          "bound children) here; required for --format html/md")
    tr_.add_argument("--created-at", default=None, metavar="ISO8601",
                     help="the artifact's created_at (default: now, UTC); set "
                          "it for a byte-reproducible manifest")
    tr_.add_argument("--format", default="text",
                     choices=["text", "html", "md", "json"],
                     help="text (default: the per-dimension summary), html/md "
                          "(the unified report into --out, needs --audio), or "
                          "json (the full machine result)")
    _add_judge_args(tr_, sim=True)
    tr_.add_argument("--repeat", type=int, default=None, metavar="N",
                     help="(simulated-conversation mode) runs per case "
                          "(default: the case's repeat, else 3)")
    tr_.add_argument("--min-pass-rate", type=float, default=1.0, metavar="X",
                     help="(simulated-conversation mode) pass when each case's "
                          "pass rate is >= X (default 1.0: every repeat must "
                          "pass)")
    tr_.add_argument("--egress-opt-in", action="store_true",
                     help="(simulated-conversation mode) allow the agent "
                          "target to be off this machine (a non-local chat "
                          "URL, Vapi, Retell)")
    tr_.add_argument("--gate-judge", action="store_true",
                     help="opt into failing the exit code on a rubric FAIL "
                          "(model-judged results are ADVISORY by default and "
                          "never gate CI on their own)")
    _add_metrics_arg(tr_)
    tr_.set_defaults(func=_cmd_test_run)

    tn_ = tstsub.add_parser(
        "new",
        help="write a starter simulated-conversation case (persona, goal, "
             "criteria)",
        description="Write a starter case for `hotato test run`: YAML when "
                    "PyYAML is importable, else JSON. See docs/TESTS.md.",
        epilog=_exit_codes_epilog("test new"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    tn_.add_argument("name", metavar="NAME", help="the case name")
    tn_.add_argument("--out", default=".", metavar="DIR",
                     help="directory to write into (default: .)")
    tn_.add_argument("--json", action="store_true",
                     help="write JSON even when PyYAML is available")
    tn_.set_defaults(func=_cmd_test_new)
    tf_ = tstsub.add_parser(
        "from-call",
        help="turn a failed production call (transcript or report) into a "
             "simulated-conversation case",
        description="Infer a persona and goal from the caller's side of a "
                    "call and turn the failing moment into a success "
                    "criterion. Offline; review the case before relying on "
                    "it. See docs/TESTS.md.",
        epilog=_exit_codes_epilog("test from-call"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    tf_.add_argument("call", metavar="TRANSCRIPT_OR_REPORT",
                     help="a transcript JSON (turn array or {segments}) or a "
                          "report JSON carrying one")
    tf_.add_argument("--name", default=None, metavar="NAME",
                     help="the case name (default: the input file's name)")
    tf_.add_argument("--moment", default=None, metavar="TEXT",
                     help="the failing moment, as a success criterion in plain "
                          "language")
    tf_.add_argument("--at", type=float, default=None, metavar="SECONDS",
                     help="the failing moment's time in the call; the agent "
                          "reply there becomes the criterion")
    tf_.add_argument("--out", default=".", metavar="DIR",
                     help="directory to write into (default: .)")
    tf_.add_argument("--json", action="store_true",
                     help="write JSON even when PyYAML is available")
    tf_.set_defaults(func=_cmd_test_from_call)

    # --- suite: run a suite.v1 of conversation-tests -------------------------
    su = sub.add_parser(
        "suite",
        help="run a suite.v1 of conversation-tests and emit a per-dimension + "
             "reliability suite report",
        description=(
            "Execute a named set of conversation-tests (a suite.v1) and record "
            "the Release / Suite / Scenario / Run / Conversation / Evaluation "
            "rows into the fleet registry so `hotato ui` renders the five "
            "views. Success is per-dimension + reliability, never a blended "
            "score."
        ),
        epilog=_exit_codes_epilog("suite"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    susub = su.add_subparsers(dest="suite_command", required=True, metavar="run")
    sur = susub.add_parser(
        "run",
        help="run a suite.yaml against an agent (scenario-driven tests execute "
             "offline via the deterministic simulator)",
        description=(
            "Load + validate a suite.v1 file, resolve its conversation-test refs "
            "(relative to the suite file), and execute each. A test that "
            "declares a `scenario` runs OFFLINE through the deterministic "
            "scripted-caller simulator (its variation matrix expands into "
            "concrete runs, each rendered + validated + scored against the "
            "test's DETERMINISTIC lane; Authority-1 tool spans and the "
            "Authority-2 mock-state sandbox come from the scenario's agent_mock; "
            "no live agent, no network). The SUITE's inconclusive_policy is the "
            "effective policy for every test, so a required CI/compliance suite "
            "can make an INCONCLUSIVE (absent required input) FAIL the gate. The "
            "report carries per-dimension counts + reliability (pass@1 / pass@k "
            "/ pass^k) only -- there is NO blended score. A SIMULATOR_INVALID "
            "run is a broken fixture, never an agent PASS/FAIL. The exit code is "
            "the WORST test outcome under the policy."
        ),
        epilog=(
            _exit_codes_epilog("suite run") + "\n\n"
            "Examples:\n"
            "  hotato suite run smoke.suite.yaml --agent support-v3\n"
            "  hotato suite run examples/reference-agent/suite.json "
            "--agent reference-agent-v1 --out ./suite-out --parallel 8\n"
            "  hotato suite run ci.suite.yaml --agent support-v3 "
            "--release support-v3-rc2 --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sur.add_argument("suite_file", metavar="suite.yaml",
                     help="the suite.v1 file to run")
    sur.add_argument("--agent", required=True, metavar="ID",
                     help="agent_id under test (recorded on every conversation + "
                          "the release)")
    sur.add_argument("--release", default=None, metavar="ID",
                     help="release id to record the runs under (default: "
                          "'<agent>@<suite_id>'); use a stable id per release so "
                          "`release compare` can diff two of them")
    sur.add_argument("--parallel", type=int, default=None, metavar="N",
                     help="max worker threads for each scenario's matrix "
                          "(default: a CPU-based cap); the worker count never "
                          "changes the byte-identical result")
    sur.add_argument("--out", default=None, metavar="DIR",
                     help="write the per-test simulated conversation artifacts + "
                          "suite-report.md / suite-report.html / suite-run.json "
                          "here")
    sur.add_argument("--junit", default=None, metavar="PATH",
                     help="also write a JUnit XML report (one testsuite per "
                          "dimension, one testcase per test; an INCONCLUSIVE "
                          "dimension or SIMULATOR_INVALID run is an <error>, "
                          "never a silent pass) for a CI dashboard")
    sur.add_argument("--workspace", "-w", default="default", metavar="ID",
                     help="fleet-registry workspace to record into (default "
                          "'default'); browse it with `hotato ui -w ID`")
    sur.add_argument("--registry", default=None, metavar="PATH",
                     help="registry home directory (default ~/.hotato/fleet)")
    sur.add_argument("--no-registry", action="store_true",
                     help="do NOT record into the fleet registry (report only)")
    _add_format_arg(sur, choices=("text", "json"))
    sur.set_defaults(func=_cmd_suite_run)

    # --- release compare: digest-exact per-dimension release diff ------------
    rl = sub.add_parser(
        "release",
        help="compare two releases from the registry (per-dimension deltas, "
             "new-failures / fixed-since)",
        description=(
            "Operate on releases recorded by `hotato suite run`. `compare` "
            "diffs two of them per dimension and per scenario, digest-exact -- "
            "there is NO single blended delta score."
        ),
        epilog=_exit_codes_epilog("release"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rlsub = rl.add_subparsers(dest="release_command", required=True, metavar="compare")
    rlc = rlsub.add_parser(
        "compare",
        help="compare a baseline release to a candidate release from the "
             "registry",
        description=(
            "Compare two releases (baseline first, candidate second) from the "
            "fleet registry: per-dimension counts for each side + their per-count "
            "delta (never a single blended delta score), NEW FAILURES (a "
            "scenario x dimension that PASSED on the baseline and FAILs on the "
            "candidate), FIXED-SINCE (the reverse), and every per-scenario "
            "status change. New-failures / fixed-since are diffed only where "
            "BOTH releases ran the same scenario x dimension -- a scenario one "
            "side never ran is new coverage, not a regression. A side with no "
            "runs is stated plainly, never a fabricated baseline."
        ),
        epilog=(
            _exit_codes_epilog("release compare") + "\n\n"
            "Examples:\n"
            "  hotato release compare support-v3-rc1 support-v3-rc2\n"
            "  hotato release compare rc1 rc2 -w team --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rlc.add_argument("release_a", metavar="BASELINE",
                     help="the baseline release id")
    rlc.add_argument("release_b", metavar="CANDIDATE",
                     help="the candidate release id")
    rlc.add_argument("--workspace", "-w", default="default", metavar="ID",
                     help="fleet-registry workspace (default 'default')")
    rlc.add_argument("--registry", default=None, metavar="PATH",
                     help="registry home directory (default ~/.hotato/fleet)")
    _add_format_arg(rlc, choices=("text", "json"))
    rlc.set_defaults(func=_cmd_release_compare)

    # --- baseline: tolerance-gated timing drift between two saved runs -------
    bl = sub.add_parser(
        "baseline",
        help="gate a candidate run against a saved baseline run with "
             "per-dimension timing tolerances",
        description=(
            "Operate on saved run envelopes (`hotato run --format json`). "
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
                          "(hotato run --format json)")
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
            "a `hotato test run --format json` result, a `hotato suite run "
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
            "  hotato test run checks.yaml --transcript call.json "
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

    # --- rubric: the REAL model-judge lane (schema rubric.v1) ----------------
    rb = sub.add_parser(
        "rubric",
        help="run the model-judge (rubric.v1) lane, or calibrate it on labels",
        description=(
            "The model-judged lane, kept SEPARATE from the deterministic "
            "assert.v1 wall. Every result is deterministic:false with full "
            "provenance (pinned model + digest, prompt id/version/sha256, "
            "temperature 0, cache_key, votes, confidence, citations). The "
            "default judge is a LOCAL Ollama model -- zero egress. ADVISORY by "
            "default; --gate opts into failing CI on a rubric FAIL. Cached "
            "verdicts replay byte-identically; --no-cache re-queries and "
            "surfaces drift. No overall_score, ever. See docs/RUBRIC.md."
        ),
        epilog=_exit_codes_epilog("rubric"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rbsub = rb.add_subparsers(dest="rubric_command", required=True,
                              metavar="run|calibrate|packs")
    rr = rbsub.add_parser(
        "run",
        help="score a rubrics file against a transcript (+ optional trace)",
        description=(
            "Evaluate each rubric in --rubrics against --transcript (and "
            "--trace) with a pinned LOCAL model, emitting a rubric.v1 envelope. "
            "Missing required evidence -> INCONCLUSIVE (no model call). A "
            "human_rubric is never model-scored (stays INCONCLUSIVE, "
            "human_required). ADVISORY unless --gate."
        ),
        epilog=(
            _exit_codes_epilog("rubric run") + "\n\n"
            "Examples:\n"
            "  hotato rubric run --rubrics rubrics.yaml --transcript call.json\n"
            "  hotato rubric run --rubrics r.yaml --transcript t.json --gate\n"
            "  hotato rubric run --rubrics r.yaml --transcript t.json --no-cache\n"
            "  hotato rubric run --pack empathy --pack call-resolution "
            "--transcript t.json\n"
            "  hotato rubric run --pack hallucination --transcript t.json "
            "--knowledge policy.md"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rr.add_argument("--rubrics", default=None, metavar="FILE",
                    help="a rubrics file: {version:1, rubrics:[...]} or a bare "
                         "list of rubric objects (id/criterion/evidence/...); "
                         "give --rubrics, --pack, or both")
    rr.add_argument("--pack", action="append", default=None, metavar="NAME",
                    help="also score a bundled judge rubric pack (repeatable; "
                         "list them with `hotato rubric packs`)")
    rr.add_argument("--knowledge", default=None, metavar="FILE",
                    help="a UTF-8 knowledge source (policy, FAQ, product facts) "
                         "for rubrics that declare 'knowledge'; a rubric with "
                         "knowledge: required is INCONCLUSIVE without it")
    rr.add_argument("--transcript", default=None, metavar="FILE",
                    help="a transcript JSON ({role,text,...} array or "
                         "{\"segments\":[...]}); absent -> transcript-requiring "
                         "rubrics are INCONCLUSIVE")
    rr.add_argument("--trace", default=None, metavar="FILE",
                    help="a hotato.voice_trace.v1 JSONL for tool_trace evidence")
    rr.add_argument("--gate", action="store_true",
                    help="fail the exit code (1) on a rubric FAIL; advisory "
                         "(exit 0) by default")
    rr.add_argument("--sign", action="store_true",
                    help="sign each cached verdict as a 'judge-record' "
                         "(Ed25519 [sign] extra, else HMAC), if a key is "
                         "configured; otherwise the verdict is simply unsigned")
    rr.add_argument("--out", default=None, metavar="FILE",
                    help="also write the rubric.v1 envelope JSON here")
    rr.add_argument("--format", default="text", choices=["text", "json"],
                    help="text (default) or the full rubric.v1 JSON")
    _add_judge_args(rr)
    _add_metrics_arg(rr)
    rr.set_defaults(func=_cmd_rubric_run)

    rp = rbsub.add_parser(
        "packs",
        help="list the bundled judge rubric packs you can run with "
             "`rubric run --pack`",
        description=(
            "List the judge rubric packs that ship in the wheel: instruction "
            "following, hallucination against a knowledge source, task "
            "completion, sentiment trajectory, CSAT proxy, empathy, call "
            "resolution and compliance disclosure read. Each is a "
            "judge_rubric with stated pass and fail criteria, scored by the "
            "pinned local judge in the advisory rubric lane. See "
            "docs/RUBRIC.md."
        ),
        epilog=(
            _exit_codes_epilog("rubric packs") + "\n\n"
            "Examples:\n"
            "  hotato rubric packs\n"
            "  hotato rubric packs --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_format_arg(rp, choices=("text", "json"))
    rp.set_defaults(func=_cmd_rubric_packs)

    rc = rbsub.add_parser(
        "calibrate",
        help="score a HUMAN-labeled corpus; write a reproducible agreement "
             "artifact",
        description=(
            "Score a directory of human-labeled calls and compute AGREEMENT + "
            "SELECTIVE ACCURACY on a held-out split, writing a reproducible "
            "ARTIFACT (raw counts + method + provenance) -- never a marketing "
            "number. Human labels are MANDATORY here: the model is scored "
            "against them, never used to create them."
        ),
        epilog=(
            _exit_codes_epilog("rubric calibrate") + "\n\n"
            "Each *.json item: {rubric, transcript, trace?, label:"
            "pass|fail|inconclusive, split?:train|held_out}.\n"
            "--review-labels DIR reads the label files the hotato console "
            "review queue writes (hotato.review-label.v1) and reports, per "
            "rubric, n, agree/disagree, and the agreement with a Wilson 95% "
            "interval -- never one pooled number; a rubric under 10 labels "
            "reads INCONCLUSIVE.\n"
            "Examples:\n"
            "  hotato rubric calibrate --labeled ./labeled --out agreement.json\n"
            "  hotato rubric calibrate --review-labels "
            "~/.hotato/fleet/serve/default/review-labels"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rc_src = rc.add_mutually_exclusive_group(required=True)
    rc_src.add_argument("--labeled", metavar="DIR",
                        help="a directory of *.json human-labeled calibration "
                             "items")
    rc_src.add_argument("--review-labels", metavar="DIR",
                        help="a directory of review-queue label files "
                             "(hotato.review-label.v1, written by the hotato "
                             "console review queue): report per-rubric "
                             "agreement with n and a Wilson 95%% interval; no "
                             "judge runs")
    rc.add_argument("--held-out-pct", type=int, default=30, metavar="PCT",
                    help="held-out percentage for items without an explicit "
                         "split (default 30); split is a stable hash of the "
                         "item id, so it is reproducible")
    rc.add_argument("--out", default=None, metavar="FILE",
                    help="write the calibration artifact (or, with "
                         "--review-labels, the agreement report) JSON here")
    rc.add_argument("--format", default="text", choices=["text", "json"],
                    help="text summary (default) or the full artifact JSON")
    _add_judge_args(rc)
    rc.set_defaults(func=_cmd_rubric_calibrate)

    # --- scenario: author, generate + validate test files -------------------
    scn = sub.add_parser(
        "scenario",
        help="write a starter conversation-test.yaml, generate a scenario "
             "suite from a system prompt, or validate one/many",
        description=(
            "Author and validate the test files. `init` writes a starter "
            "conversation-test.yaml you edit; `generate` reads an agent's "
            "system prompt and writes a whole scenario.v1 suite from it, "
            "offline and deterministically; `validate` structurally validates "
            "one file or a directory of them, of either kind (exit 2 on any "
            "malformed file) -- mirrors `assert init` / a validation pass."
        ),
        epilog=_exit_codes_epilog("scenario"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    scnsub = scn.add_subparsers(dest="scenario_command", required=True,
                                metavar="init|generate|validate")
    si = scnsub.add_parser(
        "init",
        help="write a starter conversation-test.yaml",
        description=(
            "Write a starter conversation-test.yaml: a simulated caller, the "
            "two SEPARATE assertion lanes (deterministic checks tagged across "
            "the report dimensions, plus one quarantined rubric ref), a boolean "
            "success over named conditions (never a score), and a commented "
            "`# inconclusive_policy: fail` line a CI suite uncomments. A starter "
            "you edit, never a claim these are the RIGHT checks for your call."
        ),
        epilog=(
            _exit_codes_epilog("scenario init") + "\n\n"
            "Examples:\n"
            "  hotato scenario init refund-flow --out refund.yaml\n"
            "  hotato scenario init --agent support-v3"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    si.add_argument("name", nargs="?", default="example-scenario",
                    help="the scenario id (default example-scenario)")
    si.add_argument("--agent", default="my-agent-v1", metavar="ID",
                    help="agent_id under test to seed the file with (default "
                         "my-agent-v1)")
    si.add_argument("--out", default="conversation-test.yaml", metavar="PATH",
                    help="path to write (default conversation-test.yaml)")
    si.add_argument("--force", action="store_true",
                    help="overwrite an existing --out file")
    _add_format_arg(si, choices=("text", "json"))
    si.set_defaults(func=_cmd_scenario_init)

    sg = scnsub.add_parser(
        "generate",
        help="generate a scenario.v1 suite from an agent's system prompt, "
             "product docs or caller transcripts (offline, deterministic)",
        description=(
            "Read an agent's system prompt, its product docs (--doc) and/or a "
            "folder of caller transcripts (--from-calls), and write a suite of "
            "hotato.scenario.v1 files. Capabilities from the prompt and docs "
            "are crossed with the shipped failure taxonomy (the seven corpus "
            "classes plus barge-in / dead air / latency spike / echo); each "
            "doc-sourced scenario names its doc file and line. Each caller "
            "transcript becomes one replay scenario (PII masked, caller turn "
            "timing kept, as `hotato generate --from-call`), one per distinct "
            "caller goal; repeats are reported and dropped. Pure string "
            "matching -- no model, no network -- so the same inputs always "
            "produce byte-identical files and you can diff a regenerated "
            "suite. The extraction rules are documented in "
            "hotato/scenario_gen.py.\n\n"
            "What it writes is a STARTING POINT you edit. The facts are "
            "synthetic placeholders, and a generator cannot know your agent's "
            "domain rules or which caller behaviours matter for your call."
        ),
        epilog=(
            _exit_codes_epilog("scenario generate") + "\n\n"
            "Examples:\n"
            "  hotato scenario generate --prompt agent-prompt.txt --out ./scenarios\n"
            "  hotato scenario generate --prompt agent-prompt.txt --out ./scenarios "
            "--max 12 --format json\n"
            "  hotato scenario generate --doc help-center.md --doc faq.md "
            "--out ./scenarios\n"
            "  hotato scenario generate --from-calls ./transcripts --out ./scenarios"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sg.add_argument("--prompt", default=None, metavar="FILE",
                    help="the agent's system prompt, as a text file (at least "
                         "one of --prompt / --doc / --from-calls is required)")
    sg.add_argument("--doc", action="append", default=None, metavar="FILE",
                    help="a product doc (markdown or plain text) to read "
                         "capabilities, required data and constraints from; "
                         "repeatable. Each scenario records the doc and line")
    sg.add_argument("--from-calls", default=None, metavar="DIR",
                    help="a directory of caller transcripts (*.json turn lists "
                         "or {segments|transcript} objects, *.txt 'Role: text' "
                         "lines): one replay scenario per distinct caller "
                         "goal, in sorted file order")
    sg.add_argument("--out", required=True, metavar="DIR",
                    help="directory to write the scenario files into "
                         "(created if absent)")
    sg.add_argument("--stack", default=None, metavar="NAME",
                    help="record this voice stack on each scenario's "
                         "environment (e.g. twilio, livekit)")
    sg.add_argument("--max", type=int, default=None, metavar="N",
                    help="write at most N scenarios; the truncation walks the "
                         "capability x failure-mode grid diagonally, so a "
                         "small suite still spans both axes (call replays "
                         "fill what is left)")
    _add_format_arg(sg, choices=("text", "json"))
    sg.set_defaults(func=_cmd_scenario_generate)

    sv = scnsub.add_parser(
        "validate",
        help="structurally validate one conversation-test file or a directory "
             "of them",
        description=(
            "Validate a conversation-test file (or every *.yaml/*.yml/*.json in "
            "a directory) against the conversation-test.v1 shape and honesty "
            "wall (no overall_score, closed success/dimension vocabularies, "
            "separate lanes). A file declaring kind hotato.scenario -- what "
            "`scenario generate` writes -- is validated against scenario.v1 "
            "instead, so one command covers a directory of either. Exit 2 if "
            "any file is malformed."
        ),
        epilog=(
            _exit_codes_epilog("scenario validate") + "\n\n"
            "Examples:\n"
            "  hotato scenario validate refund.yaml\n"
            "  hotato scenario validate ./scenarios --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sv.add_argument("path", metavar="PATH",
                    help="a conversation-test or scenario.v1 file, or a "
                         "directory of them")
    _add_format_arg(sv, choices=("text", "json"))
    sv.set_defaults(func=_cmd_scenario_validate)

    # --- generate: tests from an agent's prompt, or a replayed failed call --
    gen = sub.add_parser(
        "generate",
        help="generate test scenarios and evaluators from an agent's system "
             "prompt, or replay a failed call as a test",
        description=(
            "--from-prompt reads the agent's system prompt (a file, or - for "
            "stdin) plus an optional --tools list and --knowledge snippets, and "
            "writes a scenario set crossing personas, goals and edge cases "
            "(interruption, silence, correction, off-topic, red-team) as "
            "`hotato test run` case files, with the evaluators that judge them "
            "in evaluators.json. With --judge-provider a model writes the "
            "scenarios (each is re-validated by the case parser); without one, "
            "a deterministic offline template expansion writes them. "
            "--from-call reads a failed call's transcript and writes a case "
            "whose caller says the caller's turns in order, PII masked, plus a "
            "timed scenario.v1 doc marked origin=replay."
        ),
        epilog=(
            _exit_codes_epilog("generate") + "\n\n"
            "Examples:\n"
            "  hotato generate --from-prompt agent-prompt.txt --out ./tests\n"
            "  cat prompt.txt | hotato generate --from-prompt - --tools tools.json\n"
            "  hotato generate --from-call failed-call.json --out ./tests\n"
            "  hotato test run ./tests/scenarios --agent chat:URL"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    gen.add_argument("--from-prompt", default=None, metavar="FILE|-",
                     help="the agent's system prompt (- reads stdin)")
    gen.add_argument("--from-call", default=None, metavar="FILE|-",
                     help="a failed call's transcript: JSON turns or "
                          "{segments}, or 'Role: text' lines")
    gen.add_argument("--tools", default=None, metavar="FILE",
                     help="the agent's tools: JSON (names or function specs) "
                          "or one 'name: description' a line")
    gen.add_argument("--knowledge", action="append", default=None, metavar="FILE",
                     help="a knowledge snippet file (repeatable); each "
                          "paragraph can become a question goal")
    gen.add_argument("--max", type=int, default=20, metavar="N",
                     help="at most N scenarios, 1 to 200 (default 20)")
    gen.add_argument("--name", default=None, metavar="NAME",
                     help="the replay case's name (default: from the opener)")
    gen.add_argument("--call-id", default=None, metavar="ID",
                     help="the source call's id, kept on the replay case")
    gen.add_argument("--out", default="hotato-tests", metavar="DIR",
                     help="output directory (default: hotato-tests)")
    gen.add_argument("--force", action="store_true",
                     help="overwrite files already in --out")
    gen.add_argument("--judge-provider", default=None,
                     choices=["ollama", "openai", "hosted", "anthropic", "gemini"],
                     help="write scenarios with this model provider (default: "
                          "none, the offline template expansion)")
    gen.add_argument("--judge-model", default=None, metavar="ID",
                     help="the model id (default: the provider's default)")
    gen.add_argument("--judge-endpoint", default=None, metavar="URL",
                     help="the provider endpoint")
    gen.add_argument("--judge-egress-opt-in", action="store_true",
                     help="allow the prompt to be sent to an off-machine "
                          "model provider")
    _add_format_arg(gen, choices=("text", "json"))
    gen.set_defaults(func=_cmd_generate)

    # --- import: a vendor's test library into hotato's native files --------
    imp = sub.add_parser(
        "import",
        help="import a voice-agent test library from Bluejay, Roark, Coval, "
             "Vapi, ElevenLabs or Cekura",
        description=(
            "Read a vendor's exported tests (a file or directory you already "
            "hold: the default, offline) or fetch them with --api using your "
            "own key from the vendor's environment variable, then write them "
            "as hotato's native files: one `hotato test run` case per test "
            "(persona, goal, success criteria, forbidden behaviour, expected "
            "tool calls) under scenarios/, exact-text and regex checks as an "
            "assert.v1 assertions.json, model-judged scoring rules as "
            "rubrics.json, and import-report.json. Every source field that "
            "has no hotato equivalent is listed in the report with its value; "
            "nothing is dropped silently. A test with no success condition is "
            "written under incomplete/ with the reason. Vendors and their "
            "inputs: bluejay (Bluejay as Code YAML), roark (Config as Code "
            "YAML), coval (test-set CSV/XLSX or API JSON), vapi (test suite "
            "/ simulation / eval JSON), elevenlabs (agent test JSON), cekura "
            "(scenario JSON from `cekura scenarios list --format json`). "
            "Full field maps: docs/IMPORT.md."
        ),
        epilog=(
            _exit_codes_epilog("import") + "\n\n"
            "Examples:\n"
            "  hotato import bluejay bluejay/ --out tests/hotato\n"
            "  hotato import coval test-set.csv\n"
            "  VAPI_API_KEY=... hotato import vapi --api --id SUITE_ID\n"
            "  hotato test run hotato-tests/bluejay/scenarios --agent chat:URL"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    imp.add_argument("vendor", choices=["bluejay", "roark", "coval", "vapi",
                                        "elevenlabs", "cekura"],
                     help="the tool the tests come from")
    imp.add_argument("file", nargs="?", default=None, metavar="FILE|DIR",
                     help="the vendor's export: a file, or a directory read "
                          "recursively")
    imp.add_argument("--api", action="store_true",
                     help="fetch with the vendor's documented read API, using "
                          "the key in its environment variable (see "
                          "docs/IMPORT.md); the key is sent only to the "
                          "vendor's API host")
    imp.add_argument("--id", dest="ids", action="append", default=None,
                     metavar="ID",
                     help="with --api: limit to this suite / simulation / "
                          "test set / test id (repeatable); default: every "
                          "one the key can list")
    imp.add_argument("--base-url", default=None, metavar="URL",
                     help="with --api: the vendor API base URL (a regional or "
                          "self-hosted endpoint); default: the vendor's "
                          "documented public API")
    imp.add_argument("--out", default=None, metavar="DIR",
                     help="output directory (default: hotato-tests/<vendor>)")
    imp.add_argument("--force", action="store_true",
                     help="overwrite files an earlier import wrote in --out")
    _add_format_arg(imp, choices=("text", "json"))
    imp.set_defaults(func=_cmd_import)

    # --- conversation: verify a conversation artifact -----------------------
    cvp = sub.add_parser(
        "conversation",
        help="verify a conversation artifact's bound evidence by digest",
        description=(
            "Operate on hotato.conversation.v1 artifacts. `verify` re-hashes "
            "every bound child and REFUSES on any tamper or missing file -- a "
            "tampered or absent artifact is refused, never silently accepted."
        ),
        epilog=_exit_codes_epilog("conversation"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cvsub = cvp.add_subparsers(dest="conversation_command", required=True,
                               metavar="verify")
    cvv = cvsub.add_parser(
        "verify",
        help="re-hash a conversation artifact's bound children; REFUSE on tamper",
        description=(
            "Digest-verify a conversation artifact directory (containing "
            "conversation.json): re-hash every bound child against its recorded "
            "sha256 and REFUSE (exit 2) on any mismatch or missing child. The "
            "evidence-kernel posture: refuse, never silently accept a tampered "
            "or absent artifact."
        ),
        epilog=(
            _exit_codes_epilog("conversation verify") + "\n\n"
            "Examples:\n"
            "  hotato conversation verify ./conv-artifact\n"
            "  hotato conversation verify ./conv-artifact --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cvv.add_argument("dir", metavar="DIR",
                     help="a conversation artifact directory (or a "
                          "conversation.json path)")
    _add_format_arg(cvv, choices=("text", "json"))
    cvv.set_defaults(func=_cmd_conversation_verify)

    # --- simulate: render a scenario into labelled origin=simulated calls ----
    sm = sub.add_parser(
        "simulate",
        help="render a scenario.v1 into deterministic origin=simulated "
             "conversation artifact(s) (a scripted caller; no live agent)",
        description=(
            "Render a hotato.scenario.v1 file with a DETERMINISTIC scripted "
            "caller into one or more hotato.conversation.v1 artifacts, each "
            "labelled origin=simulated (never real, never merged into a real "
            "bucket). The render path is offline: no live agent, no TTS, no "
            "network. A SEEDED "
            "REPLAY is byte-identical (the produced transcript is content-"
            "hashed); different seeds differ only where the scenario allows "
            "(probabilistic backchannels). Each produced conversation is checked "
            "for faithfulness to its scenario -- a bad rendering is reported as "
            "SIMULATOR_INVALID, NEVER scored as an agent PASS/FAIL. --repetitions "
            "expands the variation matrix and reports Reliability (pass@1 / "
            "pass@k / pass^k); pass^k == pass@1 for this deterministic caller "
            "(zero variance by construction). No overall_score anywhere. "
            "--chat URL drives the same scripted turn plan at YOUR live chat "
            "agent over HTTP (localhost by default; --egress-opt-in for a "
            "non-local URL) and writes the timestamped transcript `hotato "
            "investigate --transcript` scores."
        ),
        epilog=(
            _exit_codes_epilog("simulate") + "\n\n"
            "Quickstart (works from a bare pip install):\n"
            "  hotato simulate --init demo.scenario.json\n"
            "  hotato simulate demo.scenario.json --out ./sim\n"
            "  hotato simulate --example --out ./sim\n"
            "  Use --init to write a minimal scenario, or --example to run the "
            "bundled one.\n"
            "\n"
            "Curated pack (bundled, seeded, byte-reproducible test cases):\n"
            "  hotato simulate --list\n"
            "  hotato simulate barge-in-missed --out ./sim\n"
            "  Run a common voice-agent test case by NAME, no file authoring.\n"
            "\n"
            "Examples:\n"
            "  hotato simulate refund.scenario.yaml --out ./sim\n"
            "  hotato simulate refund.scenario.yaml --repetitions 5 --format json\n"
            "  hotato simulate --matrix refund.scenario.yaml --out ./matrix\n"
            "  hotato simulate --matrix refund.scenario.yaml "
            "--conversation-test refund.test.yaml --parallel 8 --format json\n"
            "\n"
            "Chat agent (drive the scripted caller at YOUR agent over HTTP):\n"
            "  hotato simulate refund.scenario.yaml "
            "--chat http://127.0.0.1:8080/chat\n"
            "  the contract: POST {\"conversation_id\", \"turn_index\", "
            "\"text\"} -> 200 {\"text\"}\n"
            "  then: hotato investigate --transcript "
            ".hotato/chat-transcript.json\n"
            "\n"
            "NOTE: a simulate scenario is a hotato.scenario.v1 doc (get one with "
            "--init),\n"
            "which is NOT the conversation-test file `hotato scenario init` writes "
            "for\n"
            "`hotato test run`. See docs/SIMULATE.md."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sm.add_argument("scenario", metavar="scenario.yaml", nargs="?", default=None,
                    help="the hotato.scenario.v1 file to render (single-run mode; "
                         "use --matrix to run the whole variation matrix), OR a "
                         "curated pack scenario NAME (see --list). Get a starter "
                         "with `hotato simulate --init`")
    sm.add_argument("--list", action="store_true", dest="list_pack",
                    help="list the curated, seeded persona/scenario pack (the "
                         "common voice-agent test cases bundled with the package) "
                         "and exit; run one with `hotato simulate <name>`")
    sm.add_argument("--init", nargs="?", const="demo.scenario.json", default=None,
                    metavar="PATH",
                    help="write a MINIMAL valid scenario.v1 (default "
                         "demo.scenario.json) that simulate accepts as-is, then "
                         "exit: `hotato simulate --init demo.scenario.json && "
                         "hotato simulate demo.scenario.json` runs end-to-end")
    sm.add_argument("--example", action="store_true",
                    help="render the minimal scenario BUNDLED with the package "
                         "(no scenario file needed) -- a runnable demo from a "
                         "bare pip install")
    sm.add_argument("--force", action="store_true",
                    help="(--init) overwrite an existing --init PATH")
    sm.add_argument("--matrix", default=None, metavar="scenario.yaml",
                    help="run the scenario's FULL variation matrix in parallel "
                         "(the 'simulate hundreds' exit): expand every cell, "
                         "render+validate each in a bounded pool, optionally score "
                         "against --conversation-test, and print an ATTRIBUTABLE "
                         "per-variation reliability summary (no blend, no "
                         "overall_score)")
    sm.add_argument("--conversation-test", default=None, metavar="TEST.yaml",
                    dest="conversation_test",
                    help="(--matrix) score each produced simulated conversation "
                         "against this conversation-test's DETERMINISTIC "
                         "assertions; SIMULATOR_INVALID runs are bucketed "
                         "separately, never an agent PASS/FAIL")
    sm.add_argument("--parallel", type=int, default=None, metavar="N",
                    help="(--matrix) max worker threads (default: a CPU-based "
                         "cap); the worker count NEVER changes the byte-identical "
                         "summary")
    sm.add_argument("--seed", type=int, default=None, metavar="N",
                    help="base seed (default: the scenario's seed, else 0); a "
                         "seeded replay is byte-identical")
    sm.add_argument("--repetitions", type=int, default=None, metavar="N",
                    help="override the variation matrix's repetition count "
                         "(drives Reliability pass^k)")
    sm.add_argument("--out", default=None, metavar="DIR",
                    help="write the simulated conversation artifact(s) here "
                         "(one dir for a single run, per-run subdirs otherwise); "
                         "each carries origin.kind=simulated")
    sm.add_argument("--agent", default="unbound", metavar="ID",
                    help="agent_id recorded on the artifact (default 'unbound': "
                         "the caller-side stimulus is not bound to an agent until "
                         "a later live-play slice)")
    sm.add_argument("--created-at", default=None, metavar="ISO8601",
                    help="the artifact's created_at (default: a reproducible "
                         "SOURCE_DATE_EPOCH-style instant, never the wall clock, "
                         "so a seeded run writes a byte-identical bundle every "
                         "time); set it (or $SOURCE_DATE_EPOCH) to pin the "
                         "manifest timestamp")
    sm.add_argument("--chat", default=None, metavar="URL",
                    help="drive the scenario's scripted caller turn plan at "
                         "YOUR chat agent over HTTP (POST {conversation_id, "
                         "turn_index, text} -> 200 {text}) and write the "
                         "timestamped transcript `hotato investigate "
                         "--transcript` scores (--out names its directory; "
                         "default .hotato). Reply latency is measured per "
                         "turn. localhost/127.0.0.1 only without "
                         "--egress-opt-in")
    sm.add_argument("--egress-opt-in", action="store_true",
                    help="(--chat) allow a NON-LOCAL chat URL; without it, a "
                         "host off localhost/127.0.0.1 is refused (exit 2) "
                         "before any request is sent")
    sm.add_argument("--audio", action="store_true",
                    help="also render each run's caller to caller.wav + "
                         "caller_audio.json in its --out folder: voice, DTMF/IVR "
                         "keypresses, persona.noise and persona.channel "
                         "(synthetic, labelled origin=simulated; needs --out)")
    sm.add_argument("--tts", default="tone", choices=("tone", "piper", "kokoro"),
                    help="(--audio) the caller's voice engine: tone (default, "
                         "stdlib, deterministic, speech-shaped without words), "
                         "piper (local Piper CLI + --piper-voices) or kokoro "
                         "(pip install 'hotato[kokoro]'); persona.voice.engine "
                         "overrides it per scenario")
    sm.add_argument("--piper-voices", default=None, metavar="DIR",
                    help="(--audio --tts piper) folder of <voice>.onnx + "
                         "<voice>.onnx.json Piper voices")
    sm.add_argument("--noise-dir", default=None, metavar="DIR",
                    help="(--audio) folder of WAV noise for persona.noise kind "
                         "'file' (e.g. MUSAN via corpus/noise/fetch_musan.py)")
    sm.add_argument("--audio-rate", type=int, default=16000, metavar="HZ",
                    help="(--audio) working sample rate before any "
                         "persona.channel resampling (default 16000)")
    sm.add_argument("--augment-backend", default="builtin",
                    choices=("builtin", "audiomentations"),
                    help="(--audio) render the background-noise stage with the "
                         "stdlib builtin (default, byte-deterministic) or "
                         "audiomentations (pip install 'hotato[augment]')")
    _add_format_arg(sm, choices=("text", "json"))
    sm.set_defaults(func=_cmd_simulate)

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
        aliases=["autopsy"],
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
            "markers + per-incident cards) under hotato-output/, named by "
            "the content-derived autopsy id. est. cost lines render only "
            "with --cost-config; hotato ships no default dollar figure. "
            "With --trace voice_trace.jsonl (the hotato.voice_trace.v1 file "
            "hotato trace attach takes) the report draws the trace as an "
            "extra row on the same time scale and each incident the spans "
            "fall near gets a trace_evidence sentence: when a TTS cancel was "
            "requested against the caller onset and how long audio took to "
            "stop, or the tool-call and first-token time inside a gap. Only "
            "what the spans show; no cause is named. "
            "Offline; no audio leaves the machine."
        ),
        epilog=(
            _exit_codes_epilog("check") + "\n\n"
            "Examples (--demo needs no recording; it reads the call "
            "bundled in this install):\n"
            "  hotato check call.wav\n"
            "  hotato check calls/\n"
            "  hotato check call.wav --fail-on critical\n"
            "  hotato check call.mp3\n"
            "  hotato check call.wav --cost-config costs.json\n"
            "  hotato check call.wav --otel\n"
            "  hotato check call.wav --trace voice_trace.jsonl\n"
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
                         "critical). Without it the exit code is 0 whenever "
                         "the recording was analyzed.")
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
                         "never audio. See docs/OTEL-EXPORT.md.")
    au.add_argument("--otel-endpoint", default=None, metavar="URL",
                    help="base OTLP/HTTP endpoint for --otel (overrides "
                         "OTEL_EXPORTER_OTLP_ENDPOINT; /v1/traces is appended)")
    au.add_argument("--trace", default=None, metavar="FILE",
                    help="a hotato.voice_trace.v1 JSONL (the file hotato "
                         "trace attach takes; times on the recording's own "
                         "clock): adds a trace row to the report, a trace "
                         "block to the JSON, and a trace_evidence sentence "
                         "to each incident the spans fall near. An invalid "
                         "file is refused (exit 2).")
    au.add_argument("--caller-channel", type=_channel_arg, default=0,
                    metavar="left|right",
                    help="which channel of the two-channel recording is the "
                         "caller: left (channel 0, the default), right "
                         "(channel 1) or a channel number. No platform "
                         "documents the order; the report says which one was "
                         "used and warns when the recording looks swapped.")
    au.add_argument("--agent-channel", type=_channel_arg, default=1,
                    metavar="left|right",
                    help="the agent's channel (default: the one the caller "
                         "is not on)")
    au.add_argument("--no-audio", action="store_true",
                    help="leave the audio clips out of the HTML report "
                         "(by default each problem carries a short clip, "
                         "2 MB in all at most).")
    au.add_argument("--stack", default=None,
                    choices=["generic", "vapi", "twilio", "livekit",
                             "pipecat", "retell"],
                    help="the voice platform the call came from, so the "
                         "report names that platform's own setting for each "
                         "fix (default: the generic setting).")
    _add_format_arg(au, choices=("text", "json"))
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
            "incident, or apx-<12hex> for the call's top critical incident. "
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
            "Examples (the bare ref pins the top critical incident; #N pins "
            "one specific incident; prove is the CI gate on the result):\n"
            "  hotato pin apx-cc33f46fad58\n"
            "  hotato pin apx-cc33f46fad58#1\n"
            "  hotato pin apx-cc33f46fad58#1 --expect hold --id mhm-was-fine-001\n"
            "  hotato prove --contracts contracts --replay-agent 'cmd:python replay_agent.py'"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pn.add_argument("ref", metavar="AUTOPSY_REF",
                    help="apx-<12hex>#<rank> for one incident, or apx-<12hex> "
                         "for the call's top critical incident (the ids "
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
    pn.set_defaults(func=_cmd_pin)

    # --- scan: candidate turn-taking moments across a whole call, or the
    # --- folder health report over a directory ------------------------------
    sc = sub.add_parser(
        "scan",
        help="one recording's candidate turn-taking moments (--stereo), or "
             "the folder health report over a directory of recordings",
        description=(
            "Two modes. hotato scan --stereo WAV walks the caller and agent "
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
            "run (--fail-on-worse exits 1 on any worse). Offline; "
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
                         "(channel 1) or a channel number. No platform "
                         "documents the order; the report says which one was "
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
                    help="write EVERY candidate as JSON here (--top caps only "
                         "the stdout listing)")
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
        hh.set_defaults(func=_cmd_platform_health, stack=_health_stack)

    # --- monitor: production call monitoring with alerts ---------------------
    mo = sub.add_parser(
        "monitor",
        help="score every new call on Vapi, Retell, Twilio, Telnyx, "
             "ElevenLabs, Cartesia, Bland, Synthflow, Millis, LiveKit or "
             "Pipecat as it arrives and alert Slack, PagerDuty, Teams, email "
             "or a webhook on your rules",
        description=(
            "Production call monitoring. `monitor run` lists new calls on a "
            "Vapi, Retell, Twilio, Telnyx, ElevenLabs, Cartesia, Bland, "
            "Synthflow or Millis account, or new finished "
            "sessions in the folder a LiveKit HotatoReporter or Pipecat "
            "HotatoObserver writes (--sessions), fetches each recording, "
            "checks it with "
            "the autopsy engine, writes one hotato.monitorevent.v1 file per "
            "call under STORE/events, and fires the alert rules in your "
            "rules file to Slack, PagerDuty, Microsoft Teams, a JSON webhook "
            "or email. A call is "
            "scored once; a restart resumes from the stored cursor. "
            "`monitor test-alert` sends a labelled test alert through every "
            "channel your rules name. `monitor pin` turns a monitored call "
            "into a failure contract through the existing pin path; `monitor "
            "promote` pins one contract per cluster of failing calls. "
            "`monitor trends` prints per-day trends and drift status, and "
            "`monitor alerts` the stored alert transitions. "
            "Destinations come from the flags or environment variables "
            "HOTATO_SLACK_WEBHOOK_URL, HOTATO_PAGERDUTY_ROUTING_KEY, "
            "HOTATO_MONITOR_WEBHOOK_URL, HOTATO_TEAMS_WEBHOOK_URL and "
            "HOTATO_ALERT_EMAIL_TO (email uses the HOTATO_SMTP_* relay "
            "settings); nothing is sent anywhere you did not "
            "name. Format and rules: docs/MONITOR.md."
        ),
        epilog=_exit_codes_epilog("monitor"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mosub = mo.add_subparsers(dest="monitor_command", required=True,
                              metavar="run|test-alert|pin|promote|trends|alerts")

    def _monitor_dest_args(p):
        p.add_argument("--slack-webhook-url", default=None, metavar="URL",
                       help="Slack incoming-webhook URL (else "
                            "HOTATO_SLACK_WEBHOOK_URL)")
        p.add_argument("--pagerduty-routing-key", default=None, metavar="KEY",
                       help="PagerDuty Events API v2 integration key (else "
                            "HOTATO_PAGERDUTY_ROUTING_KEY)")
        p.add_argument("--webhook-url", default=None, metavar="URL",
                       help="generic JSON webhook URL (else "
                            "HOTATO_MONITOR_WEBHOOK_URL)")
        p.add_argument("--teams-webhook-url", default=None, metavar="URL",
                       help="Microsoft Teams incoming-webhook URL (else "
                            "HOTATO_TEAMS_WEBHOOK_URL)")
        p.add_argument("--email-to", default=None, metavar="ADDRS",
                       help="email recipients, comma separated (else "
                            "HOTATO_ALERT_EMAIL_TO); sent through the SMTP relay "
                            "in HOTATO_SMTP_HOST / _PORT / _USER / _PASSWORD / "
                            "_FROM with STARTTLS")

    mr = mosub.add_parser(
        "run",
        help="score new calls and fire alert rules, once or every interval",
        description=(
            "Each cycle: list calls newer than the stored cursor, fetch each "
            "recording, score it, write STORE/events/<call>.json, evaluate "
            "the rules and send alerts. A mono recording needs --allow-mono "
            "and is then reported best-effort with a null score."
        ),
        epilog=(
            _exit_codes_epilog("monitor run") + "\n\n"
            "Examples:\n"
            "  hotato monitor run --stack vapi --once --rules rules.json\n"
            "  hotato monitor run --stack retell --every 5m --rules rules.json "
            "--store ./monitor\n"
            "  hotato monitor run --stack twilio --every 5m --rules rules.json\n"
            "  hotato monitor run --stack cartesia --agent-id AGENT_ID "
            "--allow-mono --once\n"
            "  hotato monitor run --stack livekit --sessions hotato-output "
            "--every 30s --rules rules.json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    from . import monitor as _monitor_mod

    mr.add_argument("--stack", required=True, choices=list(_monitor_mod.STACKS),
                    help="the voice platform to monitor (elevenlabs, "
                         "cartesia, bland, synthflow and millis need "
                         "--allow-mono: their audio is one combined channel; "
                         "livekit and pipecat need --sessions)")
    mr.add_argument("--sessions", default=None, metavar="DIR",
                    help="livekit/pipecat: the out_dir the HotatoReporter or "
                         "HotatoObserver writes one folder per finished "
                         "session into")
    mr.add_argument("--every", default="5m", metavar="INTERVAL",
                    help="time between cycles, e.g. 30s, 5m, 1h (default 5m)")
    mr.add_argument("--once", action="store_true",
                    help="run one cycle and exit")
    mr.add_argument("--rules", default=None, metavar="FILE",
                    help="alert rules JSON (see docs/MONITOR.md); without it "
                         "calls are scored and recorded but nothing is sent")
    mr.add_argument("--store", default="hotato-monitor", metavar="DIR",
                    help="state, event and recording directory "
                         "(default hotato-monitor)")
    mr.add_argument("--since", default="1h", metavar="WINDOW",
                    help="how far back the FIRST cycle looks when the store "
                         "has no cursor yet (default 1h)")
    mr.add_argument("--limit", type=int, default=50, metavar="N",
                    help="maximum calls listed per cycle (default 50)")
    mr.add_argument("--allow-mono", action="store_true",
                    help="also score a mono recording, best-effort (silence "
                         "timing only, no score)")
    mr.add_argument("--api-key", default=None,
                    help="vendor API key (else the connection store or the "
                         "stack's variable, e.g. VAPI_API_KEY)")
    mr.add_argument("--account-sid", default=None, metavar="SID",
                    help="twilio: account SID (else the connection store or "
                         "TWILIO_ACCOUNT_SID)")
    mr.add_argument("--auth-token", default=None, metavar="TOKEN",
                    help="twilio: auth token (else the connection store or "
                         "TWILIO_AUTH_TOKEN)")
    mr.add_argument("--agent-id", default=None, metavar="ID",
                    help="cartesia (required) / elevenlabs (optional): the "
                         "agent whose calls are listed (else the connection "
                         "store or CARTESIA_AGENT_ID / ELEVENLABS_AGENT_ID)")
    mr.add_argument("--model-id", default=None, metavar="ID",
                    help="synthflow: the model whose calls are listed (else "
                         "the connection store or SYNTHFLOW_MODEL_ID)")
    mr.add_argument("--report-url-base", default=None, metavar="URL",
                    help="alerts link to URL/<report file> instead of a "
                         "local path")
    _monitor_dest_args(mr)
    _add_format_arg(mr, choices=("text", "json"))
    mr.set_defaults(func=_cmd_monitor_run)

    mt = mosub.add_parser(
        "test-alert",
        help="send a labelled test alert through every channel the rules name",
        description=(
            "Posts one clearly marked TEST alert per rule and channel. "
            "PagerDuty receives a trigger and an immediate resolve of a "
            "test-only dedup key."
        ),
        epilog=_exit_codes_epilog("monitor test-alert"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mt.add_argument("--rules", required=True, metavar="FILE",
                    help="alert rules JSON")
    _monitor_dest_args(mt)
    _add_format_arg(mt, choices=("text", "json"))
    mt.set_defaults(func=_cmd_monitor_test_alert)

    mp = mosub.add_parser(
        "pin",
        help="turn one monitored call into a failure contract",
        description=(
            "Resolves CALL_ID in the monitor store and pins its top critical "
            "incident (or --incident N) through hotato pin."
        ),
        epilog=_exit_codes_epilog("monitor pin"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mp.add_argument("call_id", metavar="CALL_ID",
                    help="a call id from STORE/events")
    mp.add_argument("--store", default="hotato-monitor", metavar="DIR",
                    help="the monitor store (default hotato-monitor)")
    mp.add_argument("--incident", type=int, default=None, metavar="N",
                    help="1-based incident rank (default: top critical)")
    mp.add_argument("--out", default="contracts", metavar="DIR",
                    help="contract directory (default contracts)")
    mp.add_argument("--expect", choices=("yield", "hold"), default=None,
                    help="override the yield/hold decision (see hotato pin)")
    mp.add_argument("--id", dest="contract_id", default=None,
                    help="contract id")
    mp.add_argument("--reviewer", default=None,
                    help="accountable reviewer's name")
    mp.add_argument("--force", action="store_true",
                    help="overwrite an existing bundle with the same id")
    _add_format_arg(mp, choices=("text", "json"))
    mp.set_defaults(func=_cmd_monitor_pin)

    mpr = mosub.add_parser(
        "promote",
        help="pin one failure contract per cluster of failing monitored calls",
        description=(
            "Groups the failing calls in the monitor store by agent and top "
            "critical incident type and pins one contract per cluster from "
            "its worst call through monitor pin (every pin refusal holds; a "
            "refused call is skipped for the next-worst). STORE/"
            "monitor-promoted.json records what was pinned, so a rerun only "
            "pins new clusters. Mono and unindexed calls are listed as "
            "skipped."
        ),
        epilog=(
            _exit_codes_epilog("monitor promote") + "\n\n"
            "Examples:\n"
            "  hotato monitor promote --dry-run\n"
            "  hotato monitor promote --since 24h --out contracts\n"
            "  hotato monitor promote --call CALL_1 --call CALL_2"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mpr.add_argument("--store", default="hotato-monitor", metavar="DIR",
                     help="the monitor store (default hotato-monitor)")
    mpr.add_argument("--out", default="contracts", metavar="DIR",
                     help="contract directory (default contracts)")
    mpr.add_argument("--call", action="append", default=None, metavar="ID",
                     help="consider only this call id (repeatable)")
    mpr.add_argument("--since", default=None, metavar="WINDOW",
                     help="consider only calls scored within this window "
                          "(e.g. 24h, 7d)")
    mpr.add_argument("--dry-run", action="store_true",
                     help="list the clusters and the call each would pin; "
                          "write nothing")
    mpr.add_argument("--reviewer", default=None,
                     help="accountable reviewer's name")
    _add_format_arg(mpr, choices=("text", "json"))
    mpr.set_defaults(func=_cmd_monitor_promote)

    mtr = mosub.add_parser(
        "trends",
        help="per-day call counts, stability, incidents and drift status",
        description=(
            "Reads STORE/events and prints one row per day: calls scored, "
            "the Voice Stability Score over that day's dual-channel calls, "
            "critical incidents and mono calls, plus each drift rule's last "
            "status from the run state."
        ),
        epilog=_exit_codes_epilog("monitor trends"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mtr.add_argument("--store", default="hotato-monitor", metavar="DIR",
                     help="the monitor store (default hotato-monitor)")
    mtr.add_argument("--days", default=None, metavar="N",
                     help="days to show, ending today (default 14)")
    mtr.add_argument("--end", default=None, metavar="YYYY-MM-DD",
                     help="last day of the window (default today, UTC)")
    mtr.add_argument("--agent", default=None, metavar="ID",
                     help="only calls from this agent")
    _add_format_arg(mtr, choices=("text", "json"))
    mtr.set_defaults(func=_cmd_monitor_trends)

    mal = mosub.add_parser(
        "alerts",
        help="the alert transitions the monitor recorded, newest first",
        description=(
            "Reads STORE/alerts.jsonl: every time a rule fired or resolved, "
            "with the rule, the call that moved it and the channels sent. "
            "Rules still firing are listed first."
        ),
        epilog=_exit_codes_epilog("monitor alerts"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mal.add_argument("--store", default="hotato-monitor", metavar="DIR",
                     help="the monitor store (default hotato-monitor)")
    mal.add_argument("--limit", default=None, metavar="N",
                     help="most transitions to show (default 50)")
    mal.add_argument("--rule", default=None, metavar="NAME",
                     help="only this rule")
    mal.add_argument("--state", default=None, choices=("firing", "resolved"),
                     help="only fire or only resolve transitions")
    _add_format_arg(mal, choices=("text", "json"))
    mal.set_defaults(func=_cmd_monitor_alerts)

    syn = sub.add_parser(
        "synth",
        help="generate deterministic synthetic perturbations of a source recording "
             "(a separate synthetic axis; never blended with real evidence)",
        description=(
            "Apply the deterministic transform matrix (sample rate, gain, additive "
            "noise at a declared SNR, delayed cross-channel leakage, channel "
            "inversion, silence, onset offsets, clipping, backchannel/agent-gap/"
            "packet-gap sweeps) to a real fixture, writing derived clips that each "
            "carry parent hash, transform recipe, seed, tool+version, output hashes, "
            "and an explicit SYNTHETIC designation. A thousand synthetic clips never "
            "raise the evidence of one real recapture (plan section 11)."
        ),
        epilog=_exit_codes_epilog("synth"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    syn.add_argument("source", metavar="SOURCE_WAV",
                     help="the real recording to derive perturbations from")
    syn.add_argument("--out", required=True, metavar="DIR",
                     help="directory to write the synthetic-derived clips into")
    syn.add_argument("--seed", type=int, default=1, metavar="N",
                     help="deterministic seed (default 1)")
    _add_format_arg(syn, choices=("text", "json"))
    syn.set_defaults(func=_cmd_synth)

    # --- battery: staged degradation batteries over one recording ----------
    bat = sub.add_parser(
        "battery",
        help="staged degradation batteries over one recording "
             "(hotato battery robustness)",
        description=(
            "Battery runs: render a documented ladder of deterministic "
            "degradations over ONE recording and score every stage with the "
            "same scorer, so you can see where a verdict starts to move."
        ),
        epilog=_exit_codes_epilog("battery"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    batsub = bat.add_subparsers(dest="battery_command", required=True,
                                metavar="robustness")
    bro = batsub.add_parser(
        "robustness",
        help="degrade one recording in stages (noise SNR steps, hard clip, "
             "seeded dropouts, clock-skew resample) and table how the "
             "verdict moved",
        description=(
            "Render the staged degradation ladder over ONE recording -- clean "
            "baseline, additive noise at 20/10/5 dB SNR, hard clipping, "
            "seeded dropout gaps, and a constant clock-skew resample -- then "
            "score EVERY stage with the same scorer and labels, and emit a "
            "stability table: how did_yield, talk_over, and response_gap "
            "moved against the baseline. Byte-reproducible for a fixed "
            "--seed. Derived clips carry synthetic provenance on a SEPARATE "
            "axis; movement measures scorer stability under degradation, "
            "never agent intent."
        ),
        epilog=_exit_codes_epilog("battery robustness"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bro.add_argument("--wav", required=True, metavar="FILE",
                     help="the stereo recording to degrade and score")
    bro.add_argument("--out", required=True, metavar="DIR",
                     help="directory to write the derived stage clips into")
    bro.add_argument("--seed", type=int, default=1, metavar="N",
                     help="deterministic seed (default 1)")
    bro.add_argument("--onset", type=float, default=None, metavar="SEC",
                     help="caller onset label applied to every stage "
                          "(default: detect)")
    bro.add_argument("--expect", default="yield", choices=["yield", "hold"],
                     help="expected behavior at the onset (default yield)")
    _add_format_arg(bro, choices=("text", "json"))
    bro.set_defaults(func=_cmd_battery_robustness)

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
            "  hotato trust --stereo call.wav\n"
            "  hotato trust --stereo call.wav --format json\n"
            "  hotato trust --stereo call.wav && hotato scan --stereo call.wav"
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

    # --- ingest: the composable passive on-ramp (webhook -> candidates) ------
    ig = sub.add_parser(
        "ingest",
        help="wire a webhook to auto-scan every completed call for candidate "
             "moments (discovery, not a verdict)",
        description=(
            "The composable passive on-ramp: point a webhook at `hotato ingest` "
            "once and every completed call is scanned for CANDIDATE turn-taking "
            "moments automatically, so you never have to remember to run a CLI "
            "after a bad call. It COMPOSES existing primitives -- it parses the "
            "platform's webhook payload for the call id / recording locator, "
            "reuses the SAME per-stack fetch as `hotato capture` to pull the "
            "dual-channel recording, then runs `hotato scan` for candidates. "
            "Ingest is DISCOVERY, never a pass/fail and never an intent claim: "
            "it surfaces TIMING candidates only. You review them and promote one "
            "to a permanent regression test with `hotato pin` -- the "
            "human label step stays human; ingest never auto-labels, "
            "auto-fixtures, or auto-tunes. It is NOT a daemon: Hotato ships the "
            "command, YOU own the trigger (a webhook handler, a serverless "
            "function, a cron over your call log). The only network is the same "
            "recording fetch `capture` does; everything else is offline. A "
            "webhook payload is untrusted DATA and is never executed."
        ),
        epilog=(
            _exit_codes_epilog("ingest") + "\n\n"
            "Wire your webhook -> hotato ingest (see docs/INGEST.md):\n"
            "  # in your webhook handler, save the payload and call ingest\n"
            "  hotato ingest --stack vapi --event payload.json\n"
            "  hotato ingest --stack retell --event payload.json\n"
            "  hotato ingest --stack twilio --event payload.json\n"
            "  hotato ingest --stack livekit --event payload.json\n"
            "  hotato ingest --stack pipecat --event payload.json\n"
            "  hotato ingest --stack deepgram --event agent-events.jsonl "
            "--stereo session.wav --keep calls\n"
            "  vapi/retell/twilio read their API creds from the env; livekit "
            "uses the egress file locator and pipecat your own event; deepgram "
            "reads the agent's own event log and recording (its API keeps no "
            "call history).\n\n"
            "Or skip the payload with a direct id:\n"
            "  hotato ingest --stack vapi --call-id CALL_ID --out candidates.html\n"
            "  hotato ingest --stack twilio --recording-sid RE... --format json\n\n"
            "Then promote a candidate to a regression test:\n"
            "  hotato fixture create --stereo CALL.wav --onset 42.18 "
            "--expect yield --id found-moment-001 --out tests/hotato"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    from . import ingest as _ingest_mod

    ig.add_argument("--stack", required=True, choices=list(_ingest_mod.STACKS),
                    help="voice stack the webhook came from (deepgram: the "
                         "agent's own event log and recording)")
    ig.add_argument("--event", metavar="PAYLOAD.json",
                    help="the platform webhook payload (JSON, or a form-encoded "
                         "body for Twilio); untrusted DATA, never executed")
    ig.add_argument("--call-id", metavar="ID",
                    help="[vapi|retell] a call id directly, instead of --event")
    ig.add_argument("--recording-sid", metavar="RE...",
                    help="[twilio] a Recording SID directly, instead of --event")
    ig.add_argument("--allow-mono", action="store_true",
                    help="let the fetch pull a mono-only recording (retell/twilio); "
                         "discovery still needs 2 channels to attribute overlap, so "
                         "a mono mix is reported not-scorable (exit 2)")
    ig.add_argument("--caller-channel", type=_channel_arg, default=0)
    ig.add_argument("--agent-channel", type=_channel_arg, default=1)
    ig.add_argument("--top", type=int, default=20,
                    help="cap the listing by salience (longest overlap or gap "
                         "first); 0 shows all (default 20)")
    ig.add_argument("--min-gap", type=float, default=2.0,
                    help="minimum response gap in seconds to surface as a "
                         "candidate (default 2.0)")
    ig.add_argument("--format", default="text", choices=["text", "json"],
                    help="stdout format (default text); JSON is the candidate list")
    ig.add_argument("--out", default=None, metavar="report.html",
                    help="also write an HTML candidate report here (all candidates)")
    ig.add_argument("--stereo", default=None, metavar="FILE",
                    help="[deepgram] the session's two-channel WAV the agent "
                         "recorded (caller channel 0, agent channel 1)")
    ig.add_argument("--caller", default=None, metavar="FILE",
                    help="[deepgram] the caller's mono WAV (with --agent)")
    ig.add_argument("--agent", default=None, metavar="FILE",
                    help="[deepgram] the agent's mono WAV (with --caller)")
    ig.add_argument("--keep", default=None, metavar="DIR",
                    help="[deepgram] write deepgram__<id>.wav and its "
                         "deepgram__<id>.call.json call record into DIR")
    ig.set_defaults(func=_cmd_ingest)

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
            "  hotato analyze ./recordings --format json\n"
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
                         "with --format json, also writes the full ranked JSON here")
    an.add_argument("--no-open", action="store_true",
                    help="do not launch a browser for the HTML dashboard; just "
                         "write and print the path")
    an.set_defaults(func=_cmd_analyze)

    # --- patch: Level 3, turn a fix plan into a paste-ready patch ------------
    pt = sub.add_parser(
        "patch",
        help="render a fix plan into a literal, paste-ready patch per platform "
             "(produces the change; never applies it)",
        description=(
            "Read a fix plan (schema hotato.fixplan.v1, from hotato plan) and "
            "render its abstract {field, from, to} recommendation into a "
            "LITERAL, paste-ready artifact for the target stack: a JSON "
            "merge-patch body plus a ready curl against the platform's real "
            "config-update endpoint (Vapi, Retell), or the exact source edit "
            "when the config lives in agent code (LiveKit, Pipecat). Field names "
            "come straight from the plan (verified in fixmap's knob catalogue). "
            "patch ONLY handles the config-fixable classes: for a plan whose "
            "decision is do_not_tune_single_threshold (the genuine both-axes "
            "case) it emits NO config patch and prints the vendor-neutral, "
            "numbers-free engagement-control pointer instead. HONEST: patch "
            "PRODUCES the change; it NEVER applies it to your platform and makes "
            "no network call. You review it, apply it, then prove it with "
            "hotato verify."
        ),
        epilog=(
            _exit_codes_epilog("patch") + "\n\n"
            "Examples:\n"
            "  hotato plan result.json --stack vapi --assistant-id ASSISTANT_ID --out fixplan.json\n"
            "  hotato patch fixplan.json\n"
            "  hotato patch fixplan.json --format json --out patch.json\n"
            "\n"
            "hotato patch prints the curl + merge-patch for you to paste."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pt.add_argument("fixplan", metavar="FIXPLAN.json",
                    help="a fix plan JSON from hotato plan (schema "
                         "hotato.fixplan.v1)")
    pt.add_argument("--format", default="text", choices=["json", "text"],
                    help="output format (default text; json prints the full "
                         "patch artifact)")
    pt.add_argument("--out", default=None, metavar="PATH",
                    help="also write the patch artifact JSON here")
    pt.set_defaults(func=_cmd_patch)

    # --- apply: the guarded, CLONE-ONLY staged apply ------------------------
    ap = sub.add_parser(
        "apply",
        help="apply a patch to a fresh STAGING clone only (never the source); "
             "dry run by default, refuses the both-axes threshold funnel",
        description=(
            "The most conservative rung of the fix ladder, and the only command "
            "that can mutate external platform state. Read a hotato patch "
            "artifact and either PRINT the fresh staging clone it WOULD create "
            "(the default dry run, fully offline) or, only with --yes and "
            "credentials, create a NEW staging assistant that is the source "
            "config with the patch applied. Five hard rules hold by "
            "construction: (1) CLONE-ONLY -- there is no production-apply path; "
            "a non---clone invocation errors, and nothing here ever PUTs/PATCHes "
            "the source (the one writing call is a POST that creates a NEW "
            "assistant). (2) REFUSAL-FIRST -- a both-axes threshold-funnel patch "
            "(do_not_tune_single_threshold) is REFUSED before anything, with the "
            "exact vendor-neutral engagement-control recommendation, and a "
            "distinct exit code; the refusal is the feature. (3) OPPOSITE-RISK "
            "REQUIRED -- apply refuses unless --battery carries BOTH a yield and "
            "a hold fixture, so a fix is never applied blind. (4) GATED SIDE "
            "EFFECT -- the default dry run prints exactly the clone it would "
            "create and touches no network; only --yes with credentials calls "
            "the platform (create_clone is the only networked function: it reads "
            "the source, applies the patch to a copy, and creates a NEW "
            "assistant). (5) NAME REQUIRED -- the clone must be named explicitly. "
            "Clone-appliable stacks: vapi, retell (their config is a REST "
            "assistant); LiveKit/Pipecat keep config in source, so apply points "
            "you at the source edit from hotato patch instead."
        ),
        epilog=(
            _exit_codes_epilog("apply") + "\n\n"
            "Examples:\n"
            "  hotato patch fixplan.json --format json --out patch.json\n"
            "  # dry run: prints the clone it WOULD create, creates nothing\n"
            "  hotato apply patch.json --clone --name staging-refund-fix "
            "--battery tests/hotato\n"
            "  # actually create the staging clone (needs credentials)\n"
            "  hotato apply patch.json --clone --name staging-refund-fix "
            "--battery tests/hotato --yes\n\n"
            "Then re-capture the battery through the CLONE and prove it:\n"
            "  hotato verify --before before/ --after after/ --policy hotato.verify.yaml"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("patch_json", metavar="PATCH_JSON",
                    help="a hotato patch artifact written with "
                         "hotato patch --format json --out patch.json")
    ap.add_argument("--clone", action="store_true",
                    help="REQUIRED: apply to a fresh staging clone. There is no "
                         "production-apply path; without --clone this errors")
    ap.add_argument("--name", default=None, metavar="NAME",
                    help="name for the NEW staging assistant to create "
                         "(required)")
    ap.add_argument("--battery", default=None, metavar="DIR",
                    help="an opposite-risk battery (a fixtures dir with "
                         "scenarios/, or run-envelope/scenario JSONs) that "
                         "carries BOTH a yield and a hold fixture; apply refuses "
                         "without it so a fix is never applied blind")
    ap.add_argument("--yes", action="store_true",
                    help="actually create the staging clone through the "
                         "platform API (needs credentials); without it this is "
                         "a dry run that prints the clone it would create and "
                         "touches no network")
    ap.add_argument("--stack", default=None,
                    choices=["vapi", "retell"],
                    help="override the clone stack (default: the patch's stack); "
                         "used to resolve credentials under --yes")
    ap.add_argument("--api-key", default=None,
                    help="platform API key for --yes (else the connection or the "
                         "stack's env var, e.g. VAPI_API_KEY / RETELL_API_KEY)")
    _add_format_arg(ap)
    ap.set_defaults(func=_cmd_apply)

    # --- verify: battery-scale before/after proof a fix held ----------------
    vf = sub.add_parser(
        "verify",
        help="prove a fix across the whole battery: before/after run envelopes "
             "-> N of M failing fixtures now pass",
        description=(
            "After you apply a config change and RE-CAPTURE the previously "
            "failing fixtures, verify scores the old and new run envelopes "
            "against each other and reports what really moved across the whole "
            "battery: 'N of M fixtures that used to fail now pass, and K of L "
            "hold fixtures still pass'. It reuses the compare TAXONOMY (fixed, "
            "regressed, improved, worse, unchanged, still_pass, not_scorable) "
            "per fixture and aggregate's pooled-distribution definitions for the "
            "before/after talk-over and time-to-yield shift. It reports "
            "COINCIDENCE, never causation, and REFUSES a battery-scale claim "
            "when too few fixtures failed to characterize (--min-n): the "
            "per-fixture facts still print, but the headline proof is withheld "
            "and said so. An unjudgeable side is not_scorable, never an invented "
            "verdict; a fixture on only one side is reported unpaired, never "
            "silently dropped. Each side is a single run envelope JSON or a "
            "directory of them; fixtures pair by event_id then scenario_id."
        ),
        epilog=(
            _exit_codes_epilog("verify") + "\n\n"
            "Examples:\n"
            "  # score the same battery before and after the change\n"
            "  # (before.json is the failing take; after.json is after the "
            "patch + re-capture)\n"
            "  hotato run --scenarios tests/hotato/scenarios --audio tests/hotato/audio "
            "--format json > before.json\n"
            "  hotato run --scenarios tests/hotato/scenarios --audio tests/hotato/audio-new "
            "--format json > after.json\n"
            "  hotato verify --before before.json --after after.json\n"
            "  hotato verify --before before/ --after after/ --min-n 5 --fail-on-regression\n"
            "  hotato verify --before before.json --after after.json --out verify.html\n"
            "  hotato verify --before before.json --after after.json --policy hotato.verify.yaml"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    vf.add_argument("--before", required=True, metavar="RUN.json|DIR",
                    help="the OLD run envelope(s): a single hotato run JSON, or "
                         "a directory of them (the previously-failing take)")
    vf.add_argument("--after", required=True, metavar="RUN.json|DIR",
                    help="the NEW run envelope(s) after applying the change and "
                         "re-capturing the same fixtures")
    vf.add_argument("--min-n", type=int, default=3,
                    help="minimum number of previously-failing fixtures needed "
                         "to state a battery-scale proof; below it the headline "
                         "claim is refused honestly (default 3)")
    vf.add_argument("--fail-on-regression", action="store_true",
                    help="exit 1 if any fixture regressed or got worse (default: "
                         "exit 0; verify measures, it does not gate)")
    vf.add_argument("--policy", default=None, metavar="hotato.verify.yaml",
                    help="gate the run against a hotato.verify.yaml policy: "
                         "target.improve success criteria (e.g. talk_over_sec_p95 "
                         "-0.5, failed_count decrease) AND hard guardrails "
                         "(max_new_false_yields, max_not_scorable, "
                         "require_hold_fixture, require_yield_fixture). verify "
                         "exits 1 unless every guardrail holds and every target "
                         "is met, so a one-axis bandaid cannot pass")
    _add_format_arg(vf)
    vf.add_argument("--out", default=None, metavar="PATH",
                    help="also write the proof here: a .html/.htm path writes a "
                         "self-contained offline before/after report (headline "
                         "PASSED/FAILED, target talk-over shift, opposite-risk "
                         "false-yield check); any other path writes the full "
                         "proof JSON")
    vf.set_defaults(func=_cmd_verify)

    # --- fix: compose apply's gate + verify + contract verify + explain -----
    fxt = sub.add_parser(
        "fix",
        help="prove a candidate fix end to end, fail-closed (hotato fix "
             "trial)",
        description=(
            "Compose the shipped, already-guarded primitives into ONE "
            "before/after proof that a candidate change actually holds "
            "(see hotato fix trial --help)."
        ),
        epilog=_exit_codes_epilog("fix"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    fxtsub = fxt.add_subparsers(dest="fix_command", required=True,
                                metavar="trial")
    ft = fxtsub.add_parser(
        "trial",
        help="S4: apply's offline gate + verify's battery-scale rollup + "
             "contract verify + explain, one before/after report, "
             "fail-closed",
        description=(
            "hotato fix trial evaluates a hotato patch artifact through the "
            "EXACT SAME offline gate hotato apply --clone already enforces "
            "(refusal-first on the both-axes threshold funnel, "
            "opposite-risk-battery-required, clone-only -- it never creates "
            "a clone itself and never touches the network, the same "
            "guarantee apply's own dry run gives, by construction), then "
            "scores the previously-failing BEFORE run against the AFTER run "
            "you re-captured through the clone with hotato verify (every "
            "paired fixture in the battery, not just the target one -- the "
            "'neighbouring cases' check), re-verifies any --contracts "
            "directory against its own recorded policy, and folds in "
            "hotato explain's root-cause attribution for the ORIGINAL "
            "failure as the report's attribution section. It adds no new "
            "scoring engine: every number here is one apply/verify/contract "
            "verify/explain already measures. The verdict is FAIL-CLOSED: "
            "'improved' requires the verify claim to be supported (>= "
            "--min-n previously-failing fixtures), at least one to now "
            "pass, NO regression anywhere in the battery (including the "
            "hold/opposite-risk axis), no contract regression, and no "
            "--policy violation. A low-n or zero-improvement result is "
            "'inconclusive', not a soft pass; any regression is "
            "'regressed'. Both exit the same non-zero code, so CI never "
            "treats 'we could not tell' as green."
        ),
        epilog=(
            _exit_codes_epilog("fix trial") + "\n\n"
            "Examples:\n"
            "  hotato patch fixplan.json --format json --out patch.json\n"
            "  hotato apply patch.json --clone --name staging-refund-fix "
            "--battery tests/hotato\n"
            "  # ... re-capture the battery through the source (before/) and\n"
            "  # the clone (after/) ...\n"
            "  hotato fix trial patch.json --name staging-refund-fix "
            "--before before/ --after after/ --battery tests/hotato "
            "--policy hotato.verify.yaml --out fix-trial.json --html fix-trial.html\n"
            "  hotato fix trial patch.json --name staging-refund-fix "
            "--before before/ --after after/ --contracts contracts/"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ft.add_argument("patch_json", metavar="PATCH_JSON",
                    help="a hotato patch artifact from hotato patch "
                         "--format json --out patch.json")
    ft.add_argument("--name", default=None, metavar="NAME",
                    help="name of the staging clone this trial is proving "
                         "(required for a non-refused patch; same as hotato "
                         "apply --name -- fix trial evaluates the SAME "
                         "clone-only gate, it never creates a clone itself)")
    ft.add_argument("--before", required=True, metavar="RUN.json|DIR",
                    help="the OLD run envelope(s): the original failure "
                         "evidence, captured through the SOURCE (also the "
                         "default opposite-risk --battery, and the "
                         "attribution source, when those are omitted)")
    ft.add_argument("--after", required=True, metavar="RUN.json|DIR",
                    help="the NEW run envelope(s), re-captured through the "
                         "staging CLONE after the patch was applied there")
    ft.add_argument("--battery", default=None, metavar="DIR",
                    help="the opposite-risk battery apply's gate checks "
                         "(BOTH a yield and a hold fixture); defaults to "
                         "--before, which already carries the labels")
    ft.add_argument("--contracts", default=None, metavar="DIR",
                    help="also re-verify a directory of hotato contracts "
                         "(the neighbouring-cases check); any contract "
                         "regression fails the trial")
    ft.add_argument("--policy", default=None, metavar="hotato.verify.yaml",
                    help="gate verify's rollup against a hotato.verify.yaml "
                         "policy (target.improve + guardrails); a violation "
                         "fails the trial")
    ft.add_argument("--min-n", type=int, default=3,
                    help="minimum previously-failing fixtures needed to "
                         "support the claim (default 3); below it the "
                         "trial is inconclusive, not a pass")
    _add_format_arg(ft)
    ft.add_argument("--out", default=None, metavar="PATH",
                    help="also write the full proof JSON here")
    ft.add_argument("--html", default=None, metavar="PATH",
                    help="also write a self-contained before/after HTML "
                         "report (verdict, verify proof, contract check, "
                         "and the attribution section)")
    ft.set_defaults(func=_cmd_fix_trial)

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
                         "pipecat:ws://host:port or ws://host:port/path) and score the "
                         "new recording, exactly as hotato contract verify "
                         "--replay --agent TARGET does (docs/REPLAY.md)")
    pv.add_argument("--replay-out", default=None, metavar="DIR",
                    help="where replayed recordings are written (default "
                         "hotato-replay/)")
    pv.add_argument("--replay-pace", default=None, choices=["lockstep", "realtime"],
                    help="replay pacing (default lockstep)")
    pv.add_argument("--replay-allow-remote", action="store_true",
                    help="allow a non-loopback wss:// replay target")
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
                         "(default 'proof')")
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

    # --- loop: one-command orchestration of the closed loop, with memory ----
    lp = sub.add_parser(
        "loop",
        help="drive the closed fix loop (find -> label -> plan -> verify) and "
             "remember where it left off across runs",
        description=(
            "One command for the closed loop, with memory. First run over a "
            "FOLDER of calls runs discovery (analyze -> scan -> rank) and "
            "records the candidate moments in a small local state file "
            "(.hotato/loop-state.json by default): a second run then tells you "
            "what is waiting on YOU -- 'you have N candidate moments awaiting "
            "your label', or, once you have labeled fixtures with hotato fixture "
            "create, 'a fix plan is ready; apply it with hotato patch, then "
            "prove it with hotato verify'. It orchestrates and tracks state; the "
            "human keeps the two irreversible decisions. HARD rules: it NEVER "
            "auto-labels (you supply every yield/hold intent), NEVER auto-applies "
            "(it produces a plan and points at hotato patch; applying and "
            "verifying stay human), and mutates no platform."
        ),
        epilog=(
            _exit_codes_epilog("loop") + "\n\n"
            "Examples:\n"
            "  hotato loop ./recordings\n"
            "  hotato fixture create --stereo rec.wav --onset 12.4 "
            "--expect yield --id refund-001 --out tests/hotato\n"
            "  hotato loop ./recordings --fixtures tests/hotato\n"
            "  hotato loop ./recordings --format json\n"
            "  run 1 discovers (awaiting_label); run 2 plans (awaiting_verify); "
            "--format json prints the machine state.\n\n"
            + _LABEL_NOTE
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    lp.add_argument("folder", nargs="?", default=None, metavar="FOLDER",
                    help="a directory of dual-channel call recordings to "
                         "discover from (required on the first run)")
    lp.add_argument("--fixtures", default=None, metavar="DIR",
                    help="the fixture root you labeled with hotato fixture "
                         "create --out DIR (DIR/scenarios + DIR/audio); when it "
                         "has scenarios, loop plans a fix from them")
    lp.add_argument("--state", default=None, metavar="PATH",
                    help="loop state file (default .hotato/loop-state.json in "
                         "the current directory)")
    lp.add_argument("--rediscover", action="store_true",
                    help="re-run discovery over the folder even if state already "
                         "exists")
    lp.add_argument("--stack", default="generic",
                    choices=["generic", "vapi", "retell", "livekit", "pipecat",
                             "twilio"],
                    help="stack to plan against when it reaches the planning "
                         "step (default generic)")
    lp.add_argument("--min-gap", type=float, default=2.0,
                    help="minimum response gap in seconds to surface as a "
                         "discovery candidate (default 2.0)")
    lp.add_argument("--top", type=int, default=10,
                    help="how many top candidate moments to record in state for "
                         "the label step (default 10)")
    _add_format_arg(lp)
    lp.set_defaults(func=_cmd_loop)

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
            "`hotato pull` uses), authenticates its capture origin (a "
            "previously-frozen fixture clip, a fetch from the stack's own "
            "API for a named call id, or an operator-asserted local file), "
            "runs the input-health / K6 verdict-eligibility gate (`hotato "
            "trust`, contract mode), and scans it for candidate moments "
            "(`hotato scan`). Discovery only: no intent is inferred and no "
            "verdict or label is ever fabricated here -- a suspected channel "
            "swap or crosstalk REFUSES the verdict path (advisory candidates "
            "are still shown) until you confirm the mapping or fix it. State "
            "persists to .hotato/investigate-state.json (also a valid "
            "FILE#N candidate ref for `hotato fixture promote` / `hotato "
            "contract create --from-candidate`)."
        ),
        epilog=(
            _exit_codes_epilog("investigate") + "\n\n" + _LABEL_NOTE + "\n\n"
            "Examples:\n"
            "  hotato investigate --demo\n"
            "  hotato investigate call.wav\n"
            "  hotato investigate --stack vapi --call-id abc123\n"
            "  hotato investigate --transcript chat.json   (score a text "
            "transcript, no audio)\n"
            "  hotato investigate label .hotato/investigate-state.json#1 "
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
                    help="show every candidate moment in the human report "
                         "(default: only the top-ranked one plus its label "
                         "command; the machine JSON always lists all)")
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

    ivl = sub.add_parser(
        "investigate label",
        help="label one hotato investigate candidate into a signed, "
             "CI-ready contract (this IS the human yield/hold decision)",
        description=(
            "The human's yield/hold decision for one `hotato investigate` "
            "candidate ref. Wraps `hotato contract create --from-candidate` "
            "exactly (same round-trip scorability guarantee, same signed "
            "label-record when a signing key is configured): nothing here "
            "fabricates a label or a verdict."
        ),
        epilog=(
            _exit_codes_epilog("investigate label") + "\n\n" + _LABEL_NOTE
            + "\n\n"
            "Examples:\n"
            "  hotato investigate label .hotato/investigate-state.json#1 "
            "--expect yield\n"
            "  hotato investigate label .hotato/investigate-state.json#2 "
            "--expect hold --id refund-backchannel-002 --out contracts"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ivl.add_argument("ref", metavar="CANDIDATE_REF",
                     help="a candidate ref printed by hotato investigate "
                          "(STATE_FILE#N)")
    ivl.add_argument("--expect", required=True, choices=["yield", "hold"],
                     help="YOUR label for the event: 'yield' (the agent "
                          "should stop for the caller) or 'hold' (the agent "
                          "should keep speaking)")
    ivl.add_argument("--id", default=None,
                     help="contract id slug (default: derived from the "
                          "candidate's source, onset, and label)")
    ivl.add_argument("--out", default="contracts", metavar="DIR",
                     help="contract root; writes DIR/<id>.hotato/ (default "
                          "contracts)")
    ivl.add_argument("--folder", default=None, metavar="DIR",
                     help="folder holding the investigated recording, when "
                          "the path recorded in the state file does not "
                          "resolve from here")
    ivl.add_argument("--stack", default="generic",
                     choices=["generic", "vapi", "twilio", "livekit",
                              "pipecat", "retell"],
                     help="voice stack the recording came from")
    ivl.add_argument("--max-talk-over", type=float, default=None,
                     help="[yield] the contract's policy fails if talk-over "
                          "exceeds this many seconds")
    ivl.add_argument("--max-time-to-yield", type=float, default=None,
                     help="[yield] the contract's policy fails if the yield "
                          "is slower than this many seconds")
    ivl.add_argument("--rationale", default=None,
                     help="optional free-text note on why you labeled the "
                          "event this way")
    ivl.add_argument("--reviewer", default=None, metavar="NAME",
                     help="your name/identity, bound into the signed "
                          "label-record and the contract's identity.reviewer "
                          "(default: HOTATO_REVIEWER env var, else "
                          "\"unsigned\"; the OS login is never used)")
    ivl.add_argument("--pre", type=float, default=2.0,
                     help="seconds of audio kept BEFORE the onset when "
                          "clipping (default 2.0)")
    ivl.add_argument("--post", type=float, default=6.0,
                     help="seconds of audio kept AFTER the onset when "
                          "clipping (default 6.0)")
    ivl.add_argument("--no-clip", action="store_true",
                     help="keep the full recording and the original onset "
                          "instead of clipping")
    ivl.add_argument("--force", action="store_true",
                     help="overwrite an existing contract with the same id")
    ivl.add_argument("--caller-channel", type=_channel_arg, default=0)
    ivl.add_argument("--agent-channel", type=_channel_arg, default=1)
    ivl.add_argument("--confirm-channels", action="store_true",
                     help="human confirmation that the caller/agent channel "
                          "mapping is correct despite a suspected swap or "
                          "crosstalk/leakage; without it the contract's "
                          "verdict is withheld and `contract verify` "
                          "REFUSES it")
    ivl.add_argument("--include-identifiers", action="store_true",
                     help="show the source recording's basename / candidate "
                          "ref in the bundle and the card instead of "
                          "redacting them (default: redacted)")
    _add_format_arg(ivl, choices=("text", "json"))
    ivl.set_defaults(func=_cmd_investigate_label)

    # --- describe: the generated capability manifest (machine-drivability) --
    ds = sub.add_parser(
        "describe",
        help="emit a generated capability manifest of the whole CLI (every "
             "subcommand, its args, and its exit codes)",
        description=(
            "Walk this CLI's own argparse structure and emit a generated "
            "CAPABILITY MANIFEST: every subcommand's name, purpose, argument "
            "list (name, type, required, default, help), and documented exit "
            "codes, plus the tool version and the two schema URLs (envelope, "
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

    # --- metrics: the metric catalog (hotato.catalog) ------------------------
    mt = sub.add_parser(
        "metrics",
        help="print the catalog of every metric hotato computes or judges "
             "(table or JSON), or measure the speech-quality proxy of a WAV",
        description=(
            "The metric catalog: every metric hotato computes or judges, with "
            "its family (timing and turn-taking, latency by stage, "
            "conversation and task, safety and compliance, speech and audio, "
            "custom), how it is measured (audio, trace, transcript, "
            "assertion, judge, human), its unit, and the command or config "
            "that produces it. Read from hotato's own registries, so it "
            "matches the installed version. --metrics PATH also lists your "
            "custom metric plugins (loading runs their code). See "
            "docs/metrics.md."
        ),
        epilog=(
            _exit_codes_epilog("metrics") + "\n\n"
            "Examples:\n"
            "  hotato metrics\n"
            "  hotato metrics --format json\n"
            "  hotato metrics --family \"Speech and audio\"\n"
            "  hotato metrics speech-quality call.wav"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mt.add_argument("--family", default=None, metavar="FAMILY",
                    help="only list one family (for example "
                         "\"Latency by stage\")")
    mt.add_argument("--metrics", action="append", default=None, metavar="PATH",
                    help="also load and list the custom metric plugins in this "
                         "file or folder (repeatable; ./hotato_metrics/ and "
                         "installed 'hotato.metrics' entry points are searched "
                         "too)")
    _add_format_arg(mt, choices=("text", "json"))
    mt.add_argument("--json", action="store_true",
                    help="shorthand for --format json")
    mt.set_defaults(func=_cmd_metrics)
    mtsub = mt.add_subparsers(dest="metrics_command", required=False,
                              metavar="speech-quality")
    msq = mtsub.add_parser(
        "speech-quality",
        help="measure the per-channel speech-quality proxy of a WAV "
             "(clipping, silence, active level, loudness range)",
        description=(
            "Measure each channel of a WAV with the scorer's own decoder, "
            "framing and energy VAD: clipping_ratio (samples at full scale), "
            "silence_ratio (frames below the energy gate), active_level_dbfs "
            "(median level of the frames at or above it) and "
            "loudness_range_db (their 95th minus 10th percentile level). "
            "Deterministic signal measures of capture quality; none of them "
            "measures intelligibility, word content, or a listener's opinion "
            "score."
        ),
        epilog=(
            _exit_codes_epilog("metrics speech-quality") + "\n\n"
            "Examples:\n"
            "  hotato metrics speech-quality call.wav\n"
            "  hotato metrics speech-quality call.wav --format json"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    msq.add_argument("recording", metavar="FILE",
                     help="a WAV recording (two-channel: caller and agent)")
    msq.add_argument("--caller-channel", type=_channel_arg, default=0, metavar="N",
                     help="the caller's channel index (default 0)")
    msq.add_argument("--agent-channel", type=_channel_arg, default=1, metavar="N",
                     help="the agent's channel index (default 1)")
    # SUPPRESS: the flag may sit before or after the subcommand; an unset
    # subparser default must not overwrite the value given to `metrics`.
    _add_format_arg(msq, choices=("text", "json"), default=argparse.SUPPRESS)
    msq.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                     help="shorthand for --format json")
    msq.set_defaults(func=_cmd_metrics_speech_quality)

    # --- init: scaffold a self-hostable integration (webhook worker) ---------
    from . import initcmd as _initcmd
    from . import initwire as _initwire
    from . import issuecmd as _issuecmd

    it = sub.add_parser(
        "init",
        help="wire talk-over, cut-off and dead-air checks into this repo "
             "(hotato init [--stack S] [--ci github] [--agents]), "
             "scaffold a hotato integration, a whole-repo starter kit, a "
             "CI gate config (hotato init webhook | starter | ci), "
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
            "pinned contracts, and with --agents an AGENTS.md section, fenced "
            "by begin/end markers so a re-run replaces only that section, "
            "telling coding agents how to run the checks and pin a failing "
            "call. The stack is detected read-only from pyproject.toml, "
            "requirements.txt or package.json when --stack is omitted. A "
            "file that exists is never overwritten: it is reported as "
            "skipped. Idempotent; --dry-run prints the file plan and writes "
            "nothing. Other modes: a "
            "passive webhook worker (see hotato init webhook --help), a "
            "whole-repo starter kit -- CI gate, hotato.yaml, fixtures/, "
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
            "a Claude Code skill (or CLAUDE.md section), a Cursor rule, and "
            "the .mcp.json server entry. Idempotent and additive: delimited "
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
        help="with --stack / --ci / --dry-run: append (or replace) the "
             "hotato section of AGENTS.md; on its own: register hotato with "
             "the agent config surfaces in the current directory (AGENTS.md, "
             "Claude Code skill, Cursor rule, .mcp.json)",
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
                              metavar="webhook|starter|ci")
    iw = itsub.add_parser(
        "webhook",
        help="generate a ready-to-deploy webhook worker that verifies the "
             "webhook, fetches the recording read-only, and scans for "
             "candidate moments",
        description=(
            "Generate a small, self-hostable webhook worker that turns a voice "
            "platform's call-ended webhook into a passive turn-taking "
            "regression monitor. The worker verifies the webhook secret, then "
            "hands the payload to `hotato monitor run --webhook` -- the same composable "
            "primitive -- which fetches the dual-channel recording READ-ONLY "
            "and scans it for CANDIDATE moments; it adds no vendor call of its "
            "own. It NEVER calls a platform config-mutation endpoint and NEVER "
            "labels intent or emits a verdict: discovery only. It writes a "
            "candidate report and, when configured, posts a Slack summary "
            "and/or a GitHub notification (both off by default; it opens no "
            "GitHub issue unless you explicitly turn that on). The scaffold "
            "writes README.md, hotato.yaml, app.py, requirements.txt, "
            "Dockerfile, .env.example, .github/workflows/deploy.yml, and "
            "tests/test_webhook_contract.py -- a contract test that pins the "
            "four invariants above. Offline scaffolding: no network, no "
            "credentials needed to generate."
        ),
        epilog=(
            _exit_codes_epilog("init webhook") + "\n\n"
            "Examples:\n"
            "  hotato init webhook --stack vapi   --target fastapi --out hotato-webhook\n"
            "  hotato init webhook --stack retell --target fastapi --out ./worker\n"
            "  hotato init webhook --stack twilio --target fastapi --out ./worker --force\n\n"
            "Then, in the generated project:\n"
            "  pytest -q tests/test_webhook_contract.py   # the four invariants\n"
            "  uvicorn app:app --reload                   # POST /webhook"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    iw.add_argument("--stack", required=True, choices=list(_initcmd.WEBHOOK_STACKS),
                    help="voice stack whose webhook the worker receives")
    iw.add_argument("--target", default="fastapi", choices=list(_initcmd.TARGETS),
                    help="worker framework to generate (default fastapi)")
    iw.add_argument("--out", required=True, metavar="DIR",
                    help="directory to scaffold the worker into")
    iw.add_argument("--force", action="store_true",
                    help="overwrite existing files in --out")
    _add_format_arg(iw, choices=("text", "json"))
    iw.set_defaults(func=_cmd_init_webhook)

    ist = itsub.add_parser(
        "starter",
        help="generate a whole-repo starter kit: CI gate, hotato.yaml, "
             "fixtures/, contracts/, reports/",
        description=(
            "Generate a whole-repo starter kit for adding hotato to an "
            "EXISTING voice-agent repository (pass --out .): a GitHub "
            "Actions workflow that verifies contracts/ and fixtures/ on "
            "push, pull request, and weekly (a no-op, never a failure, "
            "until you have added a first one); a hotato.yaml config "
            "skeleton tuned for the stack (credential env var names for an "
            "auto-pull stack, or a plain no-credentials-needed note for a "
            "capture-in-your-infra stack); fixtures/, contracts/, and "
            "reports/ directories with README stubs; and .gitignore entries "
            "that exclude local/pulled recordings while keeping pinned "
            "fixture and contract audio clips committed. Generated files "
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
            "  hotato contract verify contracts --junit hotato.xml\n"
            "  HOTATO.md lists what was added and the next steps; contract "
            "verify is the CI gate, run locally."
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
            "file), verifies contracts/ with `hotato contract verify`, "
            "re-scores fixtures/ with the scenario scorer, and publishes the JSON "
            "reports plus the JUnit file; a regression exits non-zero and "
            "fails the pipeline. Each gate is guarded, so an empty "
            "contracts/ or fixtures/ directory is a normal starting state, "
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
            "  hotato contract verify contracts --junit hotato.xml\n"
            "  Commit the config and the contract; the pipeline gates every "
            "push from here on."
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

    # --- issue: file a sweep's candidates as a GitHub issue -----------------
    iss = sub.add_parser(
        "issue",
        help="file a sweep's candidate moments as a GitHub issue "
             "(hotato issue create)",
        description=(
            "Turn a sweep result into a GitHub issue that asks a human to "
            "confirm or ignore each candidate (see hotato issue create "
            "--help)."
        ),
        epilog=_exit_codes_epilog("issue"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    isssub = iss.add_subparsers(dest="issue_command", required=True,
                                metavar="create")
    ic = isssub.add_parser(
        "create",
        help="render a GitHub issue from a sweep/analyze result: a worst-"
             "candidate block and a confirm-or-ignore promote command per "
             "top candidate (dry run by default; --yes creates it via gh)",
        description=(
            "Render a GitHub issue from a `hotato sweep --format json` (or "
            "`hotato analyze --format json`) result. The body carries a "
            "worst-candidate block (call id, time, kind, the measured number, "
            "the report it came from) and, for each of the top --top "
            "candidates, a confirm-or-ignore section with the exact `hotato "
            "fixture promote FILE#N` command for BOTH a yield and a hold label "
            "and a close-it line for when the moment is not a turn-taking "
            "failure. These are MEASURED CANDIDATE moments, never verdicts and "
            "never intent. The DEFAULT is a dry run: it prints the body and "
            "the exact `gh issue create` command and creates nothing. Only "
            "`--yes` with an explicit `--repo` actually opens the issue "
            "(through `gh`), mirroring the project default that Hotato never "
            "files an issue on your behalf unless you ask. Offline rendering; "
            "no audio and no network on the dry-run path."
        ),
        epilog=(
            _exit_codes_epilog("issue create") + "\n\n"
            "Examples:\n"
            "  hotato scan --from vapi --demo --format json > hotato-sweep.json\n"
            "  hotato issue create hotato-sweep.json --repo owner/repo --top 3\n"
            "  hotato issue create hotato-sweep.json --repo owner/repo "
            "--label turn-taking --label regression --yes\n\n"
            "Requires the GitHub CLI (`gh`) authenticated only for --yes."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ic.add_argument("sweep_json", metavar="SWEEP_JSON",
                    help="a hotato sweep/analyze result written with "
                         "--format json")
    ic.add_argument("--repo", default=None, metavar="OWNER/REPO",
                    help="the GitHub repository to file the issue in "
                         "(required)")
    ic.add_argument("--top", type=int, default=_issuecmd.DEFAULT_TOP,
                    metavar="N",
                    help="how many top-ranked candidates to include "
                         f"(default {_issuecmd.DEFAULT_TOP}; 0 for all)")
    ic.add_argument("--label", action="append", default=None, metavar="LABEL",
                    help="a GitHub label to apply (repeat for several)")
    ic.add_argument("--yes", action="store_true",
                    help="actually create the issue through gh; without it "
                         "this is a dry run that prints the body and the "
                         "command and creates nothing")
    _add_format_arg(ic, choices=("text", "json"))
    ic.set_defaults(func=_cmd_issue_create)

    # --- pr: open a pull request that adds promoted fixtures ----------------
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
                               metavar="create|comment")
    pc = prsub.add_parser(
        "create",
        help="render a pull request that adds a hotato fixtures directory or "
             "a .hotato contract bundle: a line per artifact and the command "
             "to score them (dry run by default; --yes cuts a branch, "
             "commits, pushes, and opens the PR via git and gh)",
        description=(
            "Render a GitHub pull request that adds hotato regression "
            "artifacts. --fixtures accepts BOTH shapes hotato produces, "
            "detected by shape: a fixtures directory (the --out DIR that "
            "`hotato fixture promote` wrote, with scenarios/ and audio/), or "
            "a <id>.hotato contract bundle that `hotato investigate label` / "
            "`hotato contract create` wrote (or a directory of them). For "
            "fixtures, the body lists each one (its id, the yield/hold label "
            "a maintainer chose, the call it was promoted from, and the "
            "onset) and carries the exact `hotato run` command that scores "
            "them; these are MEASURED CANDIDATE moments saved as tests, "
            "never verdicts and never intent. For contract bundles, the body "
            "lists each contract (its id, expected behavior, measured "
            "outcome, and replay command from its own contract.json) and "
            "carries the exact `hotato contract verify` command; each bundle "
            "is committed WHOLE under tests/hotato/contracts/, "
            "byte-identical, since the bundle is content-addressed and "
            "nothing inside it may be rewritten. The DEFAULT is a dry run: "
            "it prints the body and the exact steps and changes nothing. "
            "Only `--yes` with an explicit `--repo` actually cuts the "
            "branch, commits, pushes, and opens the PR. Two invariants hold "
            "even under --yes: the change lands on a NEW feature branch "
            "(never the default branch directly) and the push is never a "
            "force-push. Offline rendering; no audio and no network on the "
            "dry-run path."
        ),
        epilog=(
            _exit_codes_epilog("pr create") + "\n\n"
            "Examples:\n"
            "  hotato pr create --fixtures tests/hotato --repo owner/repo "
            "--title 'Add turn-taking regression fixtures'\n"
            "  hotato pr create --fixtures contracts/refund-42s-yield.hotato "
            "--repo owner/repo --title 'Add hotato contract "
            "refund-42s-yield'\n"
            "  hotato pr create --fixtures tests/hotato --repo owner/repo "
            "--title 'Add turn-taking regression fixtures' "
            "--branch hotato/turn-taking-fixtures --base main --yes\n\n"
            "Requires git and the GitHub CLI (`gh`) authenticated only for "
            "--yes."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pc.add_argument("--fixtures", default=None, metavar="DIR",
                    help="the artifacts to add: a hotato fixtures directory "
                         "(scenarios/ and audio/), e.g. tests/hotato, or a "
                         "<id>.hotato contract bundle (or a directory of "
                         "them) (required)")
    pc.add_argument("--repo", default=None, metavar="OWNER/REPO",
                    help="the GitHub repository to open the pull request in "
                         "(required)")
    pc.add_argument("--title", default=None, metavar="TITLE",
                    help="the pull request title (required)")
    pc.add_argument("--branch", default=None, metavar="NAME",
                    help="the feature branch to cut and push (default "
                         "hotato/<title slug>); never the default branch")
    pc.add_argument("--base", default=None, metavar="BRANCH",
                    help="the base branch the PR targets (default: the repo "
                         "default gh picks)")
    pc.add_argument("--yes", action="store_true",
                    help="actually cut the branch, commit the fixtures, push, "
                         "and open the PR through git and gh; without it this "
                         "is a dry run that prints the body and the exact "
                         "commands and changes nothing")
    _add_format_arg(pc, choices=("text", "json"))
    pc.set_defaults(func=_cmd_pr_create)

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
            "json), a conversation test run (hotato test run --format json), "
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
            "See docs/PR-COMMENT.md."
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
                     help="render one SVG evidence card (hotato card) per "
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

    fl = sub.add_parser(
        "fleet",
        help="the local Guardian control plane over the evidence kernel "
             "(hotato fleet init/agent/ingest/discover/review/label/status/"
             "experiment/canary/export/trend)",
        description=(
            "A private, self-hosted control plane that registers voice "
            "agents (no product-level cap), ingests completed calls, "
            "discovers candidate turn-taking failures, holds a human review "
            "queue, records human labels, and runs manifest-bound before/"
            "after experiments -- always RECOMMENDING, never auto-labeling "
            "and never auto-deploying in this release. Local mode is "
            "zero-dependency (a SQLite registry + a content-addressed "
            "artifact store under --home, default ~/.hotato/fleet). See "
            "plan section 16."
        ),
        epilog=_exit_codes_epilog("fleet"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    flsub = fl.add_subparsers(
        dest="fleet_command", required=True,
        metavar="init|agent|ingest|discover|review|label|status|experiment|canary|export|trend|run|contract|retention|delete|redact")

    fi = _fleet_parser(flsub, "init", "fleet init",
                       "create/ensure a workspace in the fleet home")
    _fleet_common(fi)
    fi.add_argument("--name", default=None, help="optional human name for the "
                                                 "workspace")
    fi.set_defaults(func=_cmd_fleet_init)

    fa = _fleet_parser(flsub, "agent", "fleet agent",
                       "register and list voice agents (hotato fleet agent "
                       "add/list)")
    fasub = fa.add_subparsers(dest="fleet_agent_command", required=True,
                              metavar="add|list")
    faa = _fleet_parser(fasub, "add", "fleet agent add",
                        "register a voice agent in the workspace")
    _fleet_common(faa)
    faa.add_argument("--agent-id", "--name", dest="agent_id", required=True,
                     metavar="ID", help="the agent id/name to register")
    faa.add_argument("--stack", required=True,
                     choices=["vapi", "retell", "livekit", "pipecat", "twilio"],
                     help="the voice stack this agent runs on")
    faa.add_argument("--connection", default=None, metavar="ID",
                     help="optional stored connection id for this stack")
    faa.add_argument("--external-ref", "--assistant-id", dest="external_ref",
                     default=None, metavar="REF",
                     help="the provider-side reference, e.g. a vapi assistant id")
    faa.set_defaults(func=_cmd_fleet_agent_add)
    fal = _fleet_parser(fasub, "list", "fleet agent list",
                        "list registered agents (agent_id, stack, external_ref)")
    _fleet_common(fal)
    fal.set_defaults(func=_cmd_fleet_agent_list)

    fin = _fleet_parser(flsub, "ingest", "fleet ingest",
                        "register a completed call's recording (idempotent on "
                        "call id)")
    _fleet_common(fin)
    fin.add_argument("--agent", required=True, metavar="ID",
                     help="the agent id the call belongs to")
    fin.add_argument("--call-id", default=None, metavar="ID",
                     help="optional stable call id (default derived from the "
                          "decoded PCM, so duplicate pulls dedupe)")
    fin.add_argument("call_wav", metavar="CALL_WAV",
                     help="two-channel recording (caller ch0, agent ch1)")
    fin.set_defaults(func=_cmd_fleet_ingest)

    fd = _fleet_parser(flsub, "discover", "fleet discover",
                       "scan a recording for candidate turn-taking moments")
    _fleet_common(fd)
    fd.add_argument("--agent", required=True, metavar="ID",
                    help="the agent id the recording belongs to")
    fd.add_argument("call_wav", metavar="CALL_WAV",
                    help="two-channel recording (caller ch0, agent ch1)")
    fd.set_defaults(func=_cmd_fleet_discover)

    fr = _fleet_parser(flsub, "review", "fleet review",
                       "list candidates awaiting a human label")
    _fleet_common(fr)
    fr.add_argument("--agent", default=None, metavar="ID",
                    help="only candidates for this agent")
    fr.add_argument("--limit", type=int, default=5, metavar="N",
                    help="max candidates to list (default 5)")
    fr.set_defaults(func=_cmd_fleet_review)

    flb = _fleet_parser(flsub, "label", "fleet label",
                        "record a HUMAN label on a candidate")
    _fleet_common(flb)
    flb.add_argument("candidate_id", metavar="CANDIDATE_ID",
                     help="the candidate to label")
    flb.add_argument("--decision", required=True,
                     choices=["yield", "hold", "not_a_useful_event", "bad_input"],
                     help="your decision for the candidate")
    flb.add_argument("--reviewer", required=True, metavar="NAME",
                     help="who is applying the label")
    flb.add_argument("--rationale", default=None,
                     help="optional free-text note on the label")
    flb.set_defaults(func=_cmd_fleet_label)

    fst = _fleet_parser(flsub, "status", "fleet status",
                        "workspace counts + job-queue stats")
    _fleet_common(fst)
    fst.set_defaults(func=_cmd_fleet_status)

    fbe = _fleet_parser(flsub, "benchmark", "fleet benchmark",
                        "private per-agent comparison in this workspace (not a public leaderboard)")
    _fleet_common(fbe)
    fbe.add_argument("--min-tier", type=int, default=None,
                     help="exclude trials below this evidence tier (0..4)")
    fbe.set_defaults(func=_cmd_fleet_benchmark)

    fe = _fleet_parser(flsub, "experiment", "fleet experiment",
                       "run a manifest-bound before/after trial (hotato fleet "
                       "experiment run)")
    fesub = fe.add_subparsers(dest="fleet_experiment_command", required=True,
                              metavar="create|run")
    fec = _fleet_parser(fesub, "create", "fleet experiment create",
                        "precommit the trial manifest from the COMPLETE battery "
                        "BEFORE any after-side capture, so the pinned fixture "
                        "universe cannot be cherry-picked to the results")
    _fleet_common(fec)
    fec.add_argument("--agent", required=True, metavar="ID",
                     help="the agent under test")
    fec.add_argument("--trial-id", required=True, metavar="ID",
                     help="a stable id for this trial")
    fec.add_argument("--battery", required=True, metavar="BATTERY_RUN.json",
                     help="the COMPLETE battery run.json to pin now (a hotato suite result)")
    fec.add_argument("--min-n", type=int, default=1, metavar="N",
                     help="minimum paired fixtures required (default 1)")
    fec.add_argument("--policy", default=None, metavar="POLICY.json",
                     help="optional JSON policy "
                          "{max_talk_over_sec, max_time_to_yield_sec}")
    fec.set_defaults(func=_cmd_fleet_experiment_create)

    fer = _fleet_parser(fesub, "run", "fleet experiment run",
                        "recompute a before/after battery under an immutable "
                        "manifest and record a recommendation (never deploys)")
    _fleet_common(fer)
    fer.add_argument("--agent", required=True, metavar="ID",
                     help="the agent under test")
    fer.add_argument("--trial-id", required=True, metavar="ID",
                     help="a stable id for this trial")
    fer.add_argument("--battery", default=None, metavar="BATTERY_RUN.json",
                     help="the battery run.json envelope (required unless --manifest is given)")
    fer.add_argument("--manifest", default=None, metavar="DIGEST",
                     help="consume a manifest precommitted by `experiment create` "
                          "(its digest); the pinned universe was fixed before capture")
    fer.add_argument("--before", required=True, metavar="BEFORE_DIR",
                     help="a directory holding the BEFORE run.json + its wavs")
    fer.add_argument("--after", required=True, metavar="AFTER_DIR",
                     help="a directory holding the AFTER run.json + its wavs")
    fer.add_argument("--min-n", type=int, default=1, metavar="N",
                     help="minimum paired fixtures required (default 1)")
    fer.add_argument("--policy", default=None, metavar="POLICY.json",
                     help="optional JSON policy "
                          "{max_talk_over_sec, max_time_to_yield_sec}")
    fer.set_defaults(func=_cmd_fleet_experiment_run)

    fep = _fleet_parser(fesub, "propose", "fleet experiment propose",
                        "generate a bounded set of config variants (baseline + "
                        "lower/higher/adjacent/two-param, capped ~6) from the typed "
                        "catalogue, each with an expected-effects block; runs nothing")
    _fleet_common(fep)
    fep.add_argument("--agent", required=True, metavar="ID", help="the agent under test")
    fep.add_argument("--intent", required=True, metavar="INTENT",
                     help="the fix intent (a catalogue key, e.g. more_sensitive)")
    fep.add_argument("--current-config", default=None, metavar="CONFIG.json",
                     help="optional current turn-taking config JSON (from hotato inspect)")
    fep.add_argument("--max-variants", type=int, default=6, metavar="N",
                     help="cap on proposed variants (default 6)")
    fep.set_defaults(func=_cmd_fleet_experiment_propose)

    fea = _fleet_parser(fesub, "approve", "fleet experiment approve",
                        "record a HUMAN approval decision on a trial recommendation "
                        "(recorded only; never deploys in this release)")
    _fleet_common(fea)
    fea.add_argument("--trial-id", required=True, metavar="ID", help="the trial to approve")
    fea.add_argument("--approver", required=True, metavar="WHO",
                     help="the human approving (recorded in the decision)")
    fea.add_argument("--note", default=None, metavar="TEXT", help="optional approval note")
    fea.set_defaults(func=_cmd_fleet_experiment_approve)

    frun = _fleet_parser(flsub, "run", "fleet run",
                         "batch discovery: ingest + discover a set of dual-channel "
                         "recordings, cluster candidates across calls, and surface the "
                         "top-5 review queue (plan §9.1/§16). Never auto-labels")
    _fleet_common(frun)
    frun.add_argument("--agent", required=True, metavar="ID", help="the agent id")
    frun.add_argument("--recordings", nargs="*", default=None, metavar="WAV",
                      help="dual-channel recordings to ingest+discover (offline; live "
                           "pull from a connection needs credentials)")
    frun.add_argument("--caller-channel", type=_channel_arg, default=0, metavar="N")
    frun.add_argument("--agent-channel", type=_channel_arg, default=1, metavar="N")
    frun.add_argument("--notify", action="append", default=None, metavar="URL",
                      help="POST a JSON summary (counts, top candidate timing, "
                           "local artifact paths -- no audio, no credentials, "
                           "no transcript) to this webhook URL when the run "
                           "finishes; repeatable. Off by default; fails open "
                           "(a down webhook never breaks the run). "
                           "See docs/EGRESS.md")
    frun.set_defaults(func=_cmd_fleet_run)

    fct = _fleet_parser(flsub, "contract", "fleet contract",
                        "create a failure contract from a reviewed candidate "
                        "(hotato fleet contract create)")
    fctsub = fct.add_subparsers(dest="fleet_contract_command", required=True,
                                metavar="create")
    fctc = _fleet_parser(fctsub, "create", "fleet contract create",
                         "one-click: label a reviewed candidate and mint + register a "
                         "real failure contract from its recording (plan §9.2/§14)")
    _fleet_common(fctc)
    fctc.add_argument("--from-candidate", required=True, metavar="ID",
                      help="the reviewed candidate id to build the contract from")
    fctc.add_argument("--decision", required=True, choices=["yield", "hold"],
                      help="the HUMAN label for the moment")
    fctc.add_argument("--reviewer", required=True, metavar="WHO", help="the human reviewer")
    fctc.add_argument("--contract-id", default=None, metavar="ID",
                      help="override the auto-derived contract id (a lowercase "
                           "slug); use it to recover after a prior collision. A "
                           "taken id is refused loudly rather than overwritten")
    fctc.add_argument("--high-stakes", action="store_true",
                      help="mark this a high-stakes contract (stricter gates apply)")
    fctc.add_argument("--rationale", default=None, metavar="TEXT")
    fctc.add_argument("--max-talk-over-sec", type=float, default=None, metavar="S")
    fctc.add_argument("--max-time-to-yield-sec", type=float, default=None, metavar="S")
    fctc.set_defaults(func=_cmd_fleet_contract_create)

    fret = _fleet_parser(flsub, "retention", "fleet retention",
                         "attach a retention/consent policy to a recording (plan §14)")
    _fleet_common(fret)
    fret.add_argument("--recording-id", required=True, metavar="ID")
    fret.add_argument("--consent-basis", required=True, metavar="BASIS",
                      help="the lawful/consent basis for retaining this recording")
    fret.add_argument("--purpose", nargs="*", default=None, metavar="P",
                      help="allowed purposes")
    fret.add_argument("--retention-days", type=int, default=None, metavar="N")
    fret.add_argument("--pii-class", default="unknown", choices=["none", "pii", "phi", "unknown"])
    fret.add_argument("--legal-hold", action="store_true",
                      help="block expiry/deletion until the hold is lifted")
    fret.set_defaults(func=_cmd_fleet_retention)

    fdel = _fleet_parser(flsub, "delete", "fleet delete",
                         "delete a recording's stored audio, leaving a durable "
                         "deletion receipt (plan §14). A legal hold blocks it")
    _fleet_common(fdel)
    fdel.add_argument("--recording-id", required=True, metavar="ID")
    fdel.add_argument("--reason", required=True, metavar="TEXT")
    fdel.add_argument("--actor", required=True, metavar="WHO")
    fdel.set_defaults(func=_cmd_fleet_delete)

    frd = _fleet_parser(flsub, "redact", "fleet redact",
                        "produce a DERIVED redacted copy (silenced spans) with new "
                        "PCM hash + parent lineage; never the original evidence (§14)")
    _fleet_common(frd)
    frd.add_argument("--recording-id", required=True, metavar="ID")
    frd.add_argument("--span", nargs="*", default=None, metavar="START:END",
                     help="second spans to silence, e.g. 3.2:4.0 7.1:7.5")
    frd.add_argument("--actor", required=True, metavar="WHO")
    frd.set_defaults(func=_cmd_fleet_redact)

    fca = _fleet_parser(flsub, "canary", "fleet canary",
                        "canary routing (recommendation-only in this release; "
                        "hotato fleet canary start/rollback)")
    fcasub = fca.add_subparsers(dest="fleet_canary_command", required=True,
                                metavar="start|rollback")
    fcas = _fleet_parser(fcasub, "start", "fleet canary start",
                         "(disabled) start a canary rollout")
    _fleet_common(fcas)
    fcas.set_defaults(func=_cmd_fleet_canary)
    fcar = _fleet_parser(fcasub, "rollback", "fleet canary rollback",
                         "(disabled) roll a canary back")
    _fleet_common(fcar)
    fcar.set_defaults(func=_cmd_fleet_canary)

    fx = _fleet_parser(flsub, "export", "fleet export",
                       "dump status + a manifest of registered agents/trials")
    _fleet_common(fx)
    fx.add_argument("--out", default=None, metavar="DIR",
                    help="write DIR/fleet-export.json (default: print json to "
                         "stdout)")
    fx.set_defaults(func=_cmd_fleet_export)

    ft = _fleet_parser(flsub, "trend", "fleet trend",
                       "a self-contained HTML page of turn-taking trend "
                       "lines across every agent in the workspace")
    _fleet_common(ft)
    ft.add_argument("--out", default=None, metavar="FILE",
                    help="where to write the dashboard (default "
                         "hotato-fleet-trend.html)")
    ft.set_defaults(func=_cmd_fleet_trend)

    srv = sub.add_parser(
        "serve",
        help="run the local team workspace: calls, suite health, failure clusters",
        description=(
            "Serve an authenticated local web app over the fleet registry + "
            "conversation artifacts: calls, suite health, failure clusters, "
            "failure records, release readiness, plus scenario-matrix and "
            "conversation-inspector drill-ins (each with a ?format=json "
            "mirror). Stdlib-only (http.server + sqlite3); binds 127.0.0.1 by "
            "default; a bearer token is generated + stored 0600 on first "
            "start if not supplied; every request is authenticated and "
            "audited; nothing leaves the machine. Every view reads with "
            "SELECTs; the two write routes are pin-to-contract on a call's "
            "candidate moments and a review label from the review queue "
            "(one JSON file per label); both CSRF-fenced, audited, and "
            "refuse with reason."),
        epilog=_exit_codes_epilog("serve"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_serve_args(srv)
    srv.set_defaults(func=_cmd_serve)

    # `hotato ui` is the dependency-free local viewer: the stdlib workspace
    # server `serve` has always been; the SQLite console with --demo, --watch,
    # --dir and import is `ui-console`, reached through `hotato ui <flags>`).
    uip = sub.add_parser(
        "ui",
        help="open the local viewer: your calls, incidents and checks in a browser tab",
        description=(
            "Open the local viewer on this machine. It opens on Your results: "
            "the calls, incidents and pinned contracts that hotato check, scan "
            "and pin wrote in this folder (hotato-output/ and contracts/; "
            "--results DIR for another folder). Its other views show production "
            "calls, suite health, failure clusters, failure records and release "
            "readiness. Standard library only, nothing to install. Binds 127.0.0.1 "
            "by default; a bearer token is generated and stored 0600 on first start "
            "and printed in the link; every request is authenticated and audited; "
            "nothing leaves the machine. It is the one local viewer: the server behind "
            "the old serve and console commands."),
        epilog=_exit_codes_epilog("serve") + "\n\nExamples:\n  hotato ui\n"
               "  hotato ui --port 8400 --no-open\n"
               "  hotato ui --production-db prod.sqlite3 --score-production\n"
               "\nThe console on this machine (SQLite, no account; needs the cloud extra):\n"
               "  hotato ui --demo                       fill the demo workspace\n"
               "  hotato ui --watch ./calls-out          import reports from another folder\n"
               "  hotato ui --dir DIR                    workspace directory (default ~/.hotato/console)\n"
               "  hotato ui import hotato-output/        import reports once, without the server\n"
               "See docs/LOCAL-UI.md.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_serve_args(uip)
    uip.set_defaults(func=_cmd_serve)

    con = sub.add_parser(
        "console",
        help="browse and score your live calls in a local browser tab: the "
             "team workspace plus a worker that scores each call as it lands",
        description=(
            "One command, one process, one browser tab: run the workspace "
            "server with the production evidence database wired (read-only, "
            "mode=ro) and the score-on-arrival worker on, opening on the live "
            "call feed at /calls. Completed sessions are scored one at a time "
            "with the deterministic scorer into a console.sqlite3 sidecar "
            "beside the evidence database; SCORED, NOT_SCORABLE (with its "
            "reason), and ERROR are all first-class visible states. Every "
            "serve behavior is identical: loopback bind by default, "
            "bearer-token auth on every request, append-only audit, and a "
            "?format=json mirror on every view."),
        epilog=_exit_codes_epilog("console"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    con.add_argument(
        "--production-db",
        required=True,
        metavar="PATH",
        help=(
            "the production evidence SQLite database to read (mode=ro) and "
            "score; the console.sqlite3 sidecar of derived score records "
            "lives beside it"
        ),
    )
    con.add_argument("--workspace", "-w", default="default", metavar="ID",
                     help="workspace id to serve (default 'default')")
    con.add_argument("--host", default="127.0.0.1", metavar="HOST",
                     help="bind address (default 127.0.0.1; a non-loopback "
                          "host exposes the workspace to your network and "
                          "prints a warning)")
    con.add_argument("--port", type=int, default=8321, metavar="PORT",
                     help="listen port (default 8321)")
    con.add_argument("--registry", default=None, metavar="PATH",
                     help="registry home directory (default ~/.hotato/fleet)")
    con.add_argument("--token", default=None, metavar="TOKEN",
                     help="bearer token (default: reuse the stored one, else "
                          "generate + store 0600 under the workspace state dir)")
    con.add_argument("--token-file", default=None, metavar="PATH",
                     help="read the bearer token from PATH instead of --token")
    con.add_argument("--no-open", action="store_true",
                     help="do not open a browser on start (auto-open is also "
                          "skipped when stdout is not a TTY, in CI, or when "
                          "$HOTATO_NO_BROWSER is set)")
    con.add_argument("--monitor-store", default=None, metavar="DIR",
                     help="also show a hotato monitor store (the monitor run "
                          "--store directory): per-day trends and drift on "
                          "/monitor, its alert transitions on /alerts")
    con.set_defaults(func=_cmd_console)

    # Operational families live in a standalone registrar so this integration
    # remains a one-line semantic merge as the main CLI evolves.
    from . import ops_cli as _ops_cli

    _ops_cli.register(sub, epilog_factory=_exit_codes_epilog)

    from . import cloud_cli as _cloud_cli

    _cloud_cli.register(sub, _exit_codes_epilog)

    from . import localui as _localui

    _localui.register(sub, _exit_codes_epilog)

    from .optimize import cli as _optimize_cli

    _optimize_cli.register(sub, _exit_codes_epilog)

    from .leaderboard import __main__ as _leaderboard_cli

    _leaderboard_cli.register(sub, _exit_codes_epilog)

    # The lab listing (`hotato lab --help`) renders from the (name, help)
    # pairs the router collected while the commands above registered.
    p._lab_commands = tuple(sub.lab_commands)
    p._retired_help = dict(sub.retired_help)
    _retire.add_fold_flags(p, _exit_codes_epilog)
    _retire.hide_from_help(p)
    _retire.add_fold_epilogs(p)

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


def _route_investigate_label(argv) -> "list | None":
    """``hotato investigate label REF ...`` merges its first two tokens into
    the single subcommand name ``"investigate label"`` (registered with the
    literal space) before argparse ever sees them. ``investigate`` itself
    takes a positional SOURCE, and argparse cannot disambiguate an optional
    positional from a subparsers action sharing the same first token (both
    want it), so the merge happens here instead -- exactly the same
    argv-rewrite technique :func:`_route_bare_folder` already uses. Every
    other ``investigate ...`` invocation (including ``investigate --help``)
    is left untouched."""
    if len(argv) >= 2 and argv[0] == "investigate" and argv[1] == "label":
        return ["investigate label"] + list(argv[2:])
    return None


def _route_old_ui(argv) -> list:
    """``hotato ui`` with the local console's flags (--demo, --watch, --dir)
    or its ``import`` subcommand runs the SQLite console (registered as
    ``ui-console``). Plain ``hotato ui`` is the stdlib local viewer."""
    if argv[:1] == ["ui"] and not any(t in ("-h", "--help") for t in argv):
        rest = argv[1:]
        if "import" in rest or any(
                t in ("--demo", "--watch", "--dir") or t.startswith(("--watch=", "--dir="))
                for t in rest):
            return ["ui-console"] + rest
    return argv


def _route_lab(argv, parser) -> "list | int | None":
    """``hotato lab <cmd> ...``: the canonical spelling for every command the
    top-level help no longer lists. The ``lab`` prefix is pure dispatch --
    strip it and parse the remainder through the same registered command, so
    ``hotato lab simulate`` and the pre-1.17 ``hotato simulate`` run one
    parser and stay byte-identical (the same argv-rewrite technique
    :func:`_route_bare_folder` uses). Returns the rewritten argv; an int exit
    code when ``lab`` itself handled the invocation (its --help listing, or
    an unknown-command refusal); None to leave the argv untouched."""
    if not argv or argv[0] != "lab":
        return None
    rest = argv[1:]
    if not rest or rest[0] in ("-h", "--help"):
        print(_render_lab_help(parser), end="")
        return 0
    known = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            known = set(action.choices)
            break
    if rest[0] not in known:
        print(f"error: unknown lab command {rest[0]!r} "
              "(see: hotato lab --help)", file=sys.stderr)
        return 2
    return list(rest)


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
    parser = build_parser()
    lab = _route_lab(raw, parser)
    if isinstance(lab, int):
        return lab
    raw = lab if lab is not None else raw
    raw = _route_investigate_label(raw) or raw
    raw = _route_old_ui(raw)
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
    args = parser.parse_args(parsed_argv)
    _settle_channels(args, parsed_argv)
    # Bare `hotato` (no subcommand): the first-run screen (logo + the one
    # command to try). See hotato/intro.py.
    if getattr(args, "func", None) is None:
        from . import intro as _intro
        _intro.print_intro()
        return 0
    try:
        return args.func(args)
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
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
