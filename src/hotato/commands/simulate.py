"""``hotato simulate``: place simulated callers against your agent (restored from 1.27.0).

Registered through the command seam; the body lives in ``hotato.sim.simcli`` and is
imported only when the command runs.
"""

from __future__ import annotations

from hotato.commands import Command

EXIT_CODES = (
    'Exit codes: 0 = every produced conversation is labelled origin=simulated and validated as a faithful rendering of its scenario, and any inline assertions and scored aggregates passed; with --chat, every scripted turn was driven and the transcript was written, 1 = at least one produced simulation was SIMULATOR_INVALID (a broken fixture, never an agent PASS/FAIL) or an assertion or scored aggregate FAILed, 2 = a usage error, a refused egress, a scored INCONCLUSIVE withheld under inconclusive_policy refuse, or a missing extra.'
)

DESCRIPTION = (
            "Render a hotato.scenario.v1 file with a DETERMINISTIC scripted "
            "caller into one or more hotato.conversation.v1 artifacts, each "
            "labelled origin=simulated (never real, never merged into a real "
            "bucket). The render path is offline: no live agent, no TTS, no "
            "network. A SEEDED "
            "REPLAY is byte-identical (the produced transcript is content-"
            "hashed); different seeds differ only where the scenario allows "
            "(probabilistic backchannels). Each produced conversation is checked "
            "for faithfulness to its scenario -- a bad rendering is reported as "
            "SIMULATOR_INVALID, NEVER scored as an agent PASS/FAIL. Offline "
            "scenarios may declare tool_call and state assertions, measured "
            "from the simulated trace and mock_backend. --repetitions "
            "expands the variation matrix and reports Reliability (pass@1 / "
            "pass@k / pass^k); pass^k == pass@1 for this deterministic caller "
            "(zero variance by construction). No overall_score anywhere. "
            "--chat URL drives the same scripted turn plan at YOUR live chat "
            "agent over HTTP (localhost by default; --egress-opt-in for a "
            "non-local URL) and writes the timestamped transcript."
)

EPILOG = (
            EXIT_CODES + "\n\n"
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
            "  the transcript is written to .hotato/chat-transcript.json\n"
            "\n"
            "NOTE: a simulate scenario is a hotato.scenario.v1 doc (get one with "
            "--init),\n"
            "which is NOT a hotato.conversation-test.v1 file. See docs/SIMULATE.md."
)


def configure(parser):
    parser.add_argument("scenario", metavar="scenario.yaml", nargs="?", default=None,
                    help="the hotato.scenario.v1 file to render (single-run mode; "
                         "use --matrix to run the whole variation matrix), OR a "
                         "curated pack scenario NAME (see --list). Get a starter "
                         "with `hotato simulate --init`")
    parser.add_argument("--list", action="store_true", dest="list_pack",
                    help="list the curated, seeded persona/scenario pack (the "
                         "common voice-agent test cases bundled with the package) "
                         "and exit; run one with `hotato simulate <name>`")
    parser.add_argument("--init", nargs="?", const="demo.scenario.json", default=None,
                    metavar="PATH",
                    help="write a MINIMAL valid scenario.v1 (default "
                         "demo.scenario.json) that simulate accepts as-is, then "
                         "exit: `hotato simulate --init demo.scenario.json && "
                         "hotato simulate demo.scenario.json` runs end-to-end")
    parser.add_argument("--example", action="store_true",
                    help="render the minimal scenario BUNDLED with the package "
                         "(no scenario file needed) -- a runnable demo from a "
                         "bare pip install")
    parser.add_argument("--force", action="store_true",
                    help="(--init) overwrite an existing --init PATH")
    parser.add_argument("--matrix", default=None, metavar="scenario.yaml",
                    help="run the scenario's FULL variation matrix in parallel "
                         "(the 'simulate hundreds' exit): expand every cell, "
                         "render+validate each in a bounded pool, optionally score "
                         "against --conversation-test, and print an ATTRIBUTABLE "
                         "per-variation reliability summary (no blend, no "
                         "overall_score)")
    parser.add_argument("--conversation-test", default=None, metavar="TEST.yaml",
                    dest="conversation_test",
                    help="(--matrix) score each produced simulated conversation "
                         "against this conversation-test's DETERMINISTIC "
                         "assertions; SIMULATOR_INVALID runs are bucketed "
                         "separately, never an agent PASS/FAIL")
    parser.add_argument("--parallel", type=int, default=None, metavar="N",
                    help="(--matrix) max worker threads (default: a CPU-based "
                         "cap); the worker count NEVER changes the byte-identical "
                         "summary")
    parser.add_argument("--seed", type=int, default=None, metavar="N",
                    help="base seed (default: the scenario's seed, else 0); a "
                         "seeded replay is byte-identical")
    parser.add_argument("--repetitions", type=int, default=None, metavar="N",
                    help="override the variation matrix's repetition count "
                         "(drives Reliability pass^k)")
    parser.add_argument("--out", default=None, metavar="DIR",
                    help="write the simulated conversation artifact(s) here "
                         "(one dir for a single run, per-run subdirs otherwise); "
                         "each carries origin.kind=simulated")
    parser.add_argument("--agent", default="unbound", metavar="ID",
                    help="agent_id recorded on the artifact (default 'unbound': "
                         "the caller-side stimulus is not bound to an agent until "
                         "a later live-play slice)")
    parser.add_argument("--created-at", default=None, metavar="ISO8601",
                    help="the artifact's created_at (default: a reproducible "
                         "SOURCE_DATE_EPOCH-style instant, never the wall clock, "
                         "so a seeded run writes a byte-identical bundle every "
                         "time); set it (or $SOURCE_DATE_EPOCH) to pin the "
                         "manifest timestamp")
    parser.add_argument("--chat", default=None, metavar="URL",
                    help="drive the scenario's scripted caller turn plan at "
                         "YOUR chat agent over HTTP (POST {conversation_id, "
                         "turn_index, text} -> 200 {text}) and write the "
                         "timestamped transcript "
                         "(--out names its directory; "
                         "default .hotato). Reply latency is measured per "
                         "turn. localhost/127.0.0.1 only without "
                         "--egress-opt-in")
    parser.add_argument("--egress-opt-in", action="store_true",
                    help="(--chat) allow a NON-LOCAL chat URL; without it, a "
                         "host off localhost/127.0.0.1 is refused (exit 2) "
                         "before any request is sent")
    parser.add_argument("--audio", action="store_true",
                    help="also render each run's caller to caller.wav + "
                         "caller_audio.json in its --out folder: voice, DTMF/IVR "
                         "keypresses, persona.noise and persona.channel "
                         "(synthetic, labelled origin=simulated; needs --out)")
    parser.add_argument("--tts", default="tone", choices=("tone", "piper", "kokoro"),
                    help="(--audio) the caller's voice engine: tone (default, "
                         "stdlib, deterministic, speech-shaped without words), "
                         "piper (local Piper CLI + --piper-voices) or kokoro "
                         "(pip install 'hotato[kokoro]'); persona.voice.engine "
                         "overrides it per scenario")
    parser.add_argument("--piper-voices", default=None, metavar="DIR",
                    help="(--audio --tts piper) folder of Piper voice files "
                         "(one model and one config per voice)")
    parser.add_argument("--noise-dir", default=None, metavar="DIR",
                    help="(--audio) folder of WAV noise for persona.noise kind "
                         "'file' (e.g. MUSAN via corpus/noise/fetch_musan.py)")
    parser.add_argument("--audio-rate", type=int, default=16000, metavar="HZ",
                    help="(--audio) working sample rate before any "
                         "persona.channel resampling (default 16000)")
    parser.add_argument("--augment-backend", default="builtin",
                    choices=("builtin", "audiomentations"),
                    help="(--audio) render the background-noise stage with the "
                         "stdlib builtin (default, byte-deterministic) or "
                         "audiomentations (pip install 'hotato[augment]')")
    parser.add_argument("--record", action="store_true",
                        help="also write the run to the local results store ($HOTATO_STORE, else "
                             "~/.hotato/hotato.db), labelled simulated")
    parser.add_argument("--persona", default=None, metavar="FILE",
                        help="apply a persona written by `hotato persona build` (accent, "
                             "background noise, line, interruption style, emotion) to the "
                             "scenario; a scenario's own interruptions always win")
    parser.add_argument("--format", default="text", choices=["text", "json"],
                        help="output format (default text)")


def run(args) -> int:
    from hotato.sim import simcli

    return simcli._cmd_simulate(args)


COMMAND = Command(
    name="simulate",
    exit_codes=((0, "simulation validated or chat completed"),
                (1, "invalid simulation or scored matrix failure"),
                (2, "bad input, missing extra, refused egress or withheld verdict")),
    help="render a scenario.v1 into deterministic origin=simulated conversation "
         "artifact(s); with --audio a voiced caller (a scripted caller; no live agent)",
    configure=configure,
    run=run,
    description=DESCRIPTION,
    epilog=EPILOG,
)
