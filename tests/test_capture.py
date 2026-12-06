"""S1/S2: the real out-of-box capture path -- offline, no stack SDKs, no network.

These exercise `hotato capture` / `hotato setup` (and the underlying
`hotato.capture` module) entirely against the bundled two-channel references and
stdlib WAV I/O. Nothing here touches the network or imports any stack SDK, so the
suite stays hermetic. The honesty invariants (no accuracy claim, energy is not
intent) are re-checked on the capture path too.
"""

from importlib import resources

import pytest

from hotato import capture as cap
from hotato import cli
from hotato._engine.audio import read_wav, write_wav

STACKS = ("vapi", "twilio", "livekit", "pipecat", "retell")


def _bundled(sid):
    return str(
        resources.files("hotato").joinpath("data", "audio", sid + ".example.wav")
    )


# --- the --demo fixture fallback (offline, zero deps) ---------------------

@pytest.mark.parametrize("stack", STACKS)
def test_cli_capture_demo_exits_zero(stack, capsys):
    """`hotato capture --stack X --demo` runs end-to-end offline and prints a
    scored verdict, exit 0, for every stack."""
    rc = cli.main(["capture", "--stack", stack, "--demo"])
    assert rc == 0, stack
    out = capsys.readouterr().out
    assert "did_yield=" in out and ("PASS" in out or "FAIL" in out), stack


@pytest.mark.parametrize("stack", STACKS)
def test_module_demo_exits_zero(stack):
    assert cap.demo(stack) == 0, stack


def test_capture_demo_json_format(capsys):
    rc = cli.main(["capture", "--stack", "vapi", "--demo", "--format", "json"])
    assert rc == 0
    import json

    # the JSON envelope must be the standard hotato shape
    env = json.loads(capsys.readouterr().out)
    assert env["tool"] == "hotato"
    assert env["limits"]["accuracy_claim"] is None


def test_capture_demo_json_stdout_is_pure_json(capsys):
    """--format json puts NOTHING but the envelope on stdout: json.loads(stdout)
    parses the whole stream. The human '[demo]' progress lines are logging, so
    they go to stderr (like the live vapi/retell/twilio '[stack] downloaded'
    lines already do), never contaminating the machine surface."""
    import json

    rc = cli.main(["capture", "--stack", "vapi", "--demo", "--format", "json"])
    assert rc == 0
    captured = capsys.readouterr()
    # whole stdout is one JSON object, with no '[demo]' prefix ahead of the '{'
    env = json.loads(captured.out)
    assert env["tool"] == "hotato"
    assert "[demo]" not in captured.out
    # progress is not dropped -- it is just routed to stderr
    assert "[demo]" in captured.err


# --- scoring an already-captured file (the universal escape hatch) --------

def test_cli_capture_stereo_scores_bundled(capsys):
    rc = cli.main(["capture", "--stack", "twilio", "--stereo",
                   _bundled("01-hard-interruption")])
    assert rc == 0
    assert "PASS" in capsys.readouterr().out


def test_cli_capture_caller_agent_two_mono(tmp_path, capsys):
    """`--caller a.wav --agent b.wav` (two mono tracks, e.g. LiveKit egress)."""
    sig = read_wav(_bundled("01-hard-interruption"))
    caller = tmp_path / "caller.wav"
    agent = tmp_path / "agent.wav"
    write_wav(str(caller), sig.sample_rate, [sig.get(0)])
    write_wav(str(agent), sig.sample_rate, [sig.get(1)])
    rc = cli.main(["capture", "--stack", "livekit",
                   "--caller", str(caller), "--agent", str(agent),
                   "--onset", "2.4"])
    assert rc == 0
    assert "PASS" in capsys.readouterr().out


def test_score_returns_hotato_envelope():
    env = cap.score(_bundled("01-hard-interruption"), stack="vapi")
    assert env["tool"] == "hotato"
    assert env["mode"] == "single"
    assert "exit_code" in env
    # honesty invariant holds on the capture path too
    assert env["limits"]["accuracy_claim"] is None


# --- exit-code contract for missing input / bad usage ---------------------

def test_capture_vapi_without_creds_exits_2():
    assert cli.main(["capture", "--stack", "vapi"]) == 2


def test_capture_twilio_without_creds_exits_2():
    assert cli.main(["capture", "--stack", "twilio"]) == 2


def test_capture_livekit_without_input_exits_2():
    # no direct fetch: must be guided to setup / a captured file, not crash
    assert cli.main(["capture", "--stack", "livekit"]) == 2


def test_capture_unknown_stack_is_argparse_error():
    with pytest.raises(SystemExit) as exc:
        cli.main(["capture", "--stack", "bogus"])
    assert exc.value.code == 2


# --- setup scaffolds ------------------------------------------------------

@pytest.mark.parametrize("stack", STACKS)
def test_cli_setup_exits_zero_and_prints(stack, capsys):
    rc = cli.main(["setup", "--stack", stack])
    assert rc == 0, stack
    out = capsys.readouterr().out
    assert stack[:4].lower() in out.lower() or stack.capitalize() in out, stack
    assert len(out.strip()) > 0


def test_setup_livekit_prints_the_one_line_integration_not_egress():
    text = cap.setup_text("livekit")
    assert "HotatoReporter(out_dir=" in text and ".attach(session, ctx)" in text
    assert "assert_turn_taking(session" in text
    assert "--replay-agent" in text
    assert "TrackEgress" not in text and "ffmpeg" not in text


def test_setup_pipecat_prints_the_observer_not_a_buffer_processor():
    text = cap.setup_text("pipecat")
    assert "HotatoObserver(out_dir=" in text
    assert "turn_taking(" in text
    assert "--replay-agent" in text
    assert "AudioBufferProcessor" not in text


def test_setup_retell_names_multichannel_fields():
    """Retell setup is a real fetch path: it names the verified multi-channel
    fields and the explicit degraded-mono opt-in."""
    text = cap.setup_text("retell")
    assert "scrubbed_recording_multi_channel_url" in text
    assert "recording_multi_channel_url" in text
    assert "/v2/get-call/" in text
    assert "--allow-mono" in text


def test_capture_retell_without_creds_exits_2():
    assert cli.main(["capture", "--stack", "retell"]) == 2


def test_setup_unknown_stack_raises():
    with pytest.raises(ValueError):
        cap.setup_text("bogus")


# --- first-run guide leads with capture, labels the self-test -------------

def test_bare_hotato_shows_the_first_run_screen(capsys):
    # Bare `hotato` prints the first-run screen: the logo, the conversation-QA
    # one-liner, and the single command to try. Every command shown is
    # copy-paste-safe (no inline `#` comment that would break a paste).
    rc = cli.main([])
    assert rc == 0
    out = capsys.readouterr().out
    low = out.lower()
    assert "local-first testing and observability for ai agents" in low
    assert "hotato start --demo" in out
    assert "hotato serve" in out
    assert "hotato.dev" in low
    # no inline shell comment on any command line (the paste-breaking bug)
    for line in out.splitlines():
        if line.strip().startswith("hotato "):
            assert "#" not in line, f"command line has a paste-breaking comment: {line!r}"


# --- honesty: no accuracy claim anywhere on the capture surface -----------

def test_no_accuracy_claim_in_setup_scaffolds():
    for stack in STACKS:
        text = cap.setup_text(stack).lower()
        assert "accuracy" not in text or "no accuracy" in text, stack


def test_setup_check_paths_match_what_the_reporters_really_write(tmp_path):
    """The `hotato check` path each setup text prints matches the file name
    the LiveKit reporter and the Pipecat observer actually produce."""
    import fnmatch
    import re

    from hotato.integrations import livekit as lk

    src = tmp_path / "audio.ogg"
    src.write_bytes(b"x")
    real = f"livekit-{'0' * 12}"  # label prefix the reporter uses
    kept = lk._kept_name(str(src))
    live = re.search(r"hotato check (\S+)", cap.setup_text("livekit")).group(1)
    assert fnmatch.fnmatch(f"hotato-output/{real}-20261206T000000Z/{kept}", live)
    pipe = re.search(r"hotato check (\S+)", cap.setup_text("pipecat")).group(1)
    assert fnmatch.fnmatch("hotato-output/pipecat-20261206T000000Z/session.wav", pipe)
    for stack in ("livekit", "pipecat"):
        text = cap.setup_text(stack)
        assert "docs/REPLAY.md" in text and "cmd:python agent.py" not in text
