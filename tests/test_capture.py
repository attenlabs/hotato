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

STACKS = ("vapi", "twilio", "livekit", "pipecat", "retell")


def _bundled(sid):
    return str(
        resources.files("hotato").joinpath("data", "audio", sid + ".example.wav")
    )


# --- the --demo fixture fallback (offline, zero deps) ---------------------


@pytest.mark.parametrize("stack", STACKS)
def test_module_demo_exits_zero(stack):
    assert cap.demo(stack) == 0, stack


# --- scoring an already-captured file (the universal escape hatch) --------


def test_score_returns_hotato_envelope():
    env = cap.score(_bundled("01-hard-interruption"), stack="vapi")
    assert env["tool"] == "hotato"
    assert env["mode"] == "single"
    assert "exit_code" in env
    # honesty invariant holds on the capture path too
    assert env["limits"]["accuracy_claim"] is None


# --- exit-code contract for missing input / bad usage ---------------------


def test_capture_unknown_stack_is_argparse_error():
    with pytest.raises(SystemExit) as exc:
        cli._dispatch(["capture", "--stack", "bogus"])
    assert exc.value.code == 2


# --- setup scaffolds ------------------------------------------------------

@pytest.mark.parametrize("stack", cap.SETUP_STACKS)
def test_cli_setup_exits_zero_and_prints(stack, capsys):
    rc = cli._dispatch(["setup", "--stack", stack])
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


def test_setup_telnyx_names_dual_wav_and_the_pull_command(capsys):
    """Telnyx setup names the documented dual-channel WAV options and the pull
    that fetches them; `connect --setup telnyx` folds to the same text."""
    text = cap.setup_text("telnyx")
    assert '"channels": "dual"' in text and '"format": "wav"' in text
    assert '<Record channels="dual" format="wav"/>' in text
    assert "hotato scan --from telnyx" in text
    assert "--allow-mono" in text
    assert "telnyx" not in cap.STACKS  # setup only; capture stays the five
    assert cli._dispatch(["connect", "--setup", "telnyx"]) == 0
    assert capsys.readouterr().out.strip() == text.strip()


def test_setup_bland_names_record_true_mono_and_ends_with_the_pull(capsys):
    """Bland setup names the documented ``record: true`` Send Call option,
    says the recording is mono, and ends with the pull that fetches it;
    `connect --setup bland` folds to the same text."""
    text = cap.setup_text("bland")
    assert '"record": true' in text and "/v1/calls" in text
    assert "recording_url" in text
    assert "MONO" in text and "--allow-mono" in text
    assert text.strip().splitlines()[-1].strip().startswith("hotato scan --from bland")
    assert "bland" in cap.SETUP_STACKS
    assert "bland" not in cap.STACKS  # setup only; capture stays the five
    assert cli._dispatch(["connect", "--setup", "bland"]) == 0
    assert capsys.readouterr().out.strip() == text.strip()


def test_setup_cartesia_names_saved_recording_mono_and_ends_with_the_pull(capsys):
    """Cartesia setup names the documented saved-recording endpoints, says the
    recording is treated as mono because its channel layout is unconfirmed,
    names CARTESIA_AGENT_ID for listing, and ends with the pull that fetches
    it; `connect --setup cartesia` folds to the same text."""
    text = cap.setup_text("cartesia")
    assert "/agents/calls" in text and "/audio" in text
    assert "MONO" in text and "unconfirmed" in text and "--allow-mono" in text
    assert "CARTESIA_AGENT_ID" in text
    assert text.strip().splitlines()[-1].strip() == (
        "hotato scan --from cartesia --allow-mono")
    assert "cartesia" in cap.SETUP_STACKS
    assert "cartesia" not in cap.STACKS  # setup only; capture stays the five
    assert cli._dispatch(["connect", "--setup", "cartesia"]) == 0
    assert capsys.readouterr().out.strip() == text.strip()


def test_setup_elevenlabs_names_record_voice_mono_and_ends_with_the_pull(capsys):
    """ElevenLabs setup names the privacy setting that keeps call audio and the
    ones that remove it, says the recording is mono and that the transcript is
    fetched too, names the adapter's credential variables, and ends with the
    pull command; `connect --setup elevenlabs` folds to the same text."""
    assert "elevenlabs" in cap.SETUP_STACKS
    assert "elevenlabs" not in cap.STACKS  # setup only; capture stays the five
    text = cap.setup_text("elevenlabs")
    assert "transcript and metadata" in text and "<audio>.call.json" in text
    for env_name in cap.CONNECT_SPECS["elevenlabs"]["env"].values():
        assert env_name in text
    assert "/v1/convai/agents/" in text
    assert '{"platform_settings": {"privacy": {"record_voice": true}}}' in text
    for setting in ("delete_audio", "retention_days", "zero_retention_mode"):
        assert setting in text
    assert "MONO" in text and "cannot attribute talk-over" in text
    assert "--allow-mono" in text and "HOTATO_ALLOW_MONO=1" in text
    assert "indicative" in text
    assert text.strip().splitlines()[-1].strip() == (
        "hotato scan --from elevenlabs --allow-mono")
    assert cli._dispatch(["connect", "--setup", "elevenlabs"]) == 0
    assert capsys.readouterr().out.strip() == text.strip()


def test_setup_synthflow_names_save_recordings_mono_and_ends_with_the_pull(capsys):
    """Synthflow setup names the documented Save Recordings setting and its API
    field, says the recording is mono and that listing calls needs
    SYNTHFLOW_MODEL_ID, names the recording endpoint the pull uses (not the
    recording_url that stopped downloading), and ends with the pull command;
    `connect --setup synthflow` folds to the same text."""
    assert "synthflow" in cap.SETUP_STACKS
    assert "synthflow" not in cap.STACKS  # setup only; capture stays the five
    text = cap.setup_text("synthflow")
    assert "Save Recordings" in text
    assert "/v2/assistants/" in text and '{"is_recording": true}' in text
    assert "recording_url" not in text
    assert "/v2/calls/<call-id>/recording" in text
    for env_name in cap.CONNECT_SPECS["synthflow"]["env"].values():
        assert env_name in text
    assert "Listing calls needs SYNTHFLOW_MODEL_ID" in text
    assert "MONO" in text and "--allow-mono" in text
    assert "indicative" in text
    assert text.strip().splitlines()[-1].strip() == (
        "hotato scan --from synthflow --allow-mono")
    assert cli._dispatch(["connect", "--setup", "synthflow"]) == 0
    assert capsys.readouterr().out.strip() == text.strip()


def test_setup_plivo_names_record_session_mixed_and_ends_with_the_pull(capsys):
    """Plivo setup names the documented <Record recordSession="true"> element
    and its 60-second maxLength default, says the recording is read as mixed
    audio because the channel order is undocumented, names both credentials,
    and ends with the pull; `connect --setup plivo` folds to the same text."""
    assert "plivo" in cap.SETUP_STACKS
    assert "plivo" not in cap.STACKS  # setup only; capture stays the five
    text = cap.setup_text("plivo")
    assert '<Record recordSession="true"' in text
    assert "maxLength" in text and "defaults to 60" in text
    assert "does not document which" in text and "mixed audio" in text
    assert "indicative" in text
    for env_name in ("PLIVO_AUTH_ID", "PLIVO_AUTH_TOKEN"):
        assert env_name in text
    assert text.strip().splitlines()[-1].strip() == (
        "hotato scan --from plivo --allow-mono")
    assert cli._dispatch(["connect", "--setup", "plivo"]) == 0
    assert capsys.readouterr().out.strip() == text.strip()


def test_setup_daily_names_cloud_recording_mixed_and_ends_with_the_pull(capsys):
    """Daily setup names cloud recording and startRecording(), says the
    recording is mixed room audio, names DAILY_API_KEY, ffmpeg and the
    raw-tracks workaround, and ends with the pull;
    `connect --setup daily` folds to the same text."""
    assert "daily" in cap.SETUP_STACKS
    assert "daily" not in cap.STACKS  # setup only; capture stays the five
    text = cap.setup_text("daily")
    assert "cloud recording" in text
    assert "mixed audio of the room" in text
    assert "cannot tell who talked over whom" in text
    assert "startRecording()" in text
    assert "start_cloud_recording" in text
    assert "enable_recording" in text
    assert "DAILY_API_KEY" in text
    assert "ffmpeg" in text
    assert "raw-tracks" in text and "two-channel WAV" in text
    assert "hotato check call.wav" in text
    assert "--allow-mono" in text and "indicative" in text
    assert text.strip().splitlines()[-1].strip() == (
        "hotato scan --from daily --allow-mono")
    assert cli._dispatch(["connect", "--setup", "daily"]) == 0
    assert capsys.readouterr().out.strip() == text.strip()


def test_setup_kore_names_recording_mixed_and_ends_with_the_pull(capsys):
    """Kore.ai setup names Project -> Settings -> Recording / Enable call
    recording, names KORE_API_KEY, KORE_PROJECT_ID and optional KORE_BASE_URL,
    says hotato takes the mixed file (else the first file with an address) and
    cannot tell who talked over whom on mixed audio behind --allow-mono, and
    ends with the pull; `connect --setup kore` folds to the same text."""
    assert "kore" in cap.SETUP_STACKS
    assert "kore" not in cap.STACKS  # setup only; capture stays the five
    text = cap.setup_text("kore")
    assert "Enable call recording" in text
    assert "Project -> Settings -> Recording" in text
    assert "recordings.read" in text
    assert "mixed" in text and "first\nfile with an address" in text
    assert "cannot tell who talked over whom" in text
    assert "--allow-mono" in text and "HOTATO_ALLOW_MONO=1" in text
    assert "indicative" in text
    for env_name in ("KORE_API_KEY", "KORE_PROJECT_ID", "KORE_BASE_URL"):
        assert env_name in text
    assert text.strip().splitlines()[-1].strip() == (
        "hotato scan --from kore --allow-mono")
    assert cli._dispatch(["connect", "--setup", "kore"]) == 0
    assert capsys.readouterr().out.strip() == text.strip()


def test_setup_unknown_stack_raises():
    with pytest.raises(ValueError):
        cap.setup_text("bogus")


# --- first-run guide leads with capture, labels the self-test -------------

def test_bare_hotato_shows_the_first_run_screen(capsys):
    # Bare `hotato` prints the first-run screen: the logo, the conversation-QA
    # one-liner, and the single command to try. Every command shown is
    # copy-paste-safe (no inline `#` comment that would break a paste).
    rc = cli._dispatch([])
    assert rc == 0
    out = capsys.readouterr().out
    low = out.lower()
    assert "your voice agent talks over people." in low
    assert "hotato check --demo" in out
    assert "hotato serve" not in out
    assert "hotato.dev" in low
    # no inline shell comment on any command line (the paste-breaking bug)
    for line in out.splitlines():
        if line.strip().startswith("hotato "):
            assert "#" not in line, f"command line has a paste-breaking comment: {line!r}"


# --- honesty: no accuracy claim anywhere on the capture surface -----------

def test_no_accuracy_claim_in_setup_scaffolds():
    for stack in cap.SETUP_STACKS:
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
