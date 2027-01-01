"""The stops a newcomer still met after the first round of first-run repairs:
each test runs the documented path, or reads the page beside its output."""
import math
import re
import shlex
import shutil
import struct
import wave
from pathlib import Path

import pytest

from hotato import cli

from ._one import only

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
GUIDE = ROOT / "docs" / "GETTING-STARTED.md"
OWN_CALL = ROOT / "src" / "hotato" / "data" / "audio" / "06-double-talk.example.wav"
REPLAY_URL = "https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md"


def _words(text):
    return " ".join(text.split())


def _readme():
    return _words(README.read_text(encoding="utf-8"))


def _guide():
    return _words(GUIDE.read_text(encoding="utf-8"))


def _demo(tmp_path, monkeypatch, capsys):
    """README steps 2 to 5: check the demo, pin it, replay, re-score."""
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", "--demo"]) == 0
    apx = re.search(r"pin: (apx-[0-9a-f]{12})", capsys.readouterr().out)[1]
    assert cli.main(["pin", apx]) == 0
    pin_out = capsys.readouterr().out
    assert cli.main(["prove", "--contracts", "contracts",
                     "--replay-agent", "demo"]) == 0
    capsys.readouterr()
    assert cli.main(["prove", "--contracts", "contracts"]) == 1
    return pin_out, capsys.readouterr().out


def test_every_folder_the_quickstart_writes_is_named_for_ignoring(
        tmp_path, monkeypatch, capsys):
    _demo(tmp_path, monkeypatch, capsys)
    written = {p.name + "/" for p in tmp_path.iterdir() if p.is_dir()}
    assert "hotato-replay/" in written
    readme = re.search(r"Ignore (.*?)To share a call", _readme())[1]
    guide = re.search(r"`check` writes (.*?)`\.gitignore`",
                      _words(GUIDE.read_text(encoding="utf-8")))[1]
    for name in written - {"contracts/"}:
        assert f"`{name}`" in readme, name
        assert f"`{name}`" in guide, name


def test_pin_prints_the_stand_in_as_the_readme_types_it(
        tmp_path, monkeypatch, capsys):
    pin_out, _ = _demo(tmp_path, monkeypatch, capsys)
    line = next(ln.strip() for ln in pin_out.splitlines()
                if ln.strip().startswith("hotato prove") and "cmd:" not in ln
                and "--replay-agent" in ln)
    assert shlex.split(line)[-2:] == ["--replay-agent", "demo"], line


def test_terminal_points_to_the_replay_guide_on_the_web(
        tmp_path, monkeypatch, capsys):
    for out in _demo(tmp_path, monkeypatch, capsys):
        assert REPLAY_URL in out
        assert "docs/REPLAY.md" not in out.replace(REPLAY_URL, "")


def test_own_call_output_is_what_the_walkthrough_describes(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    shutil.copy(OWN_CALL, "your-call.wav")
    assert cli.main(["check", "your-call.wav", "--platform", "vapi"]) == 0
    out = capsys.readouterr().out
    pin = re.search(r"^ *pin: (apx-[0-9a-f]{12}#1) \(barge-in\)", out, re.M)
    assert pin and "[WARNING]" in out
    assert cli.main(["pin", pin[1], "--out", "own"]) == 0
    assert "stored clip within limits: True" in capsys.readouterr().out
    assert cli.main(["prove", "--contracts", "own"]) == 0
    headline = capsys.readouterr().out.splitlines()[0]
    assert headline.startswith("RE-SCORED (FROZEN CLIP)")

    assert "without the words in brackets" in _readme()  # the pin: line's shape
    guide = _guide()
    assert "`apx-…#1`" in guide
    assert "`stored clip within limits: True`" in guide  # beside a warning
    assert "`RE-SCORED (FROZEN CLIP)`" in guide  # within limits, exit 0


def test_words_are_explained_where_they_first_appear():
    readme, guide = _readme(), _guide()
    assert "**The agent keeps talking when the caller cuts in** (barge-in)" in readme
    assert "Pinned tests in `contracts/`" in readme
    for column in ("lane", "tampered", "refused"):
        assert f"`{column}`" in guide, column
    assert "The setting shown is for agents on Vapi" in guide


def _tone_call(path, caller, agent, seconds, rate=16000):
    """A two-track call: a tone on each track inside its (start, end) spans."""
    frames = bytearray()
    for i in range(int(seconds * rate)):
        t = i / rate
        for spans, hz in ((caller, 220), (agent, 330)):
            on = any(a <= t < b for a, b in spans)
            frames += struct.pack(
                "<h", int(9000 * math.sin(2 * math.pi * hz * t)) if on else 0)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


def test_slow_reply_sentence_needs_a_reply(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    # the caller finishes at 4 s and the recording ends 3 s later, unanswered
    _tone_call("unanswered.wav", [(2.0, 4.0)], [(0.0, 1.0)], 7.0)
    assert cli.main(["check", "unanswered.wav"]) == 0
    out = capsys.readouterr().out
    assert "no reply was detected" in out, out
    assert "to respond" not in out and "slow reply" not in out, out
    page = only(tmp_path.glob("hotato-output/local/*.html")).read_text("utf-8")
    assert "the recording ended with no answer" in page  # the report's own headline
    # with a reply the sentence stands as before
    _tone_call("late.wav", [(2.0, 4.0)], [(0.0, 1.0), (6.5, 7.5)], 8.0)
    assert cli.main(["check", "late.wav"]) == 0
    assert "to respond: a slow reply" in capsys.readouterr().out


@pytest.mark.parametrize("caller, agent, seconds", [
    # the caller speaks again and nobody ever answers
    ([(2.0, 4.0), (7.0, 9.0)], [(0.0, 1.0)], 10.0),
    # the agent answers only after the caller's second turn
    ([(2.0, 4.0), (7.0, 9.0)], [(0.0, 1.0), (9.5, 10.5)], 11.0),
])
def test_wait_ended_by_the_caller_claims_no_reply_and_no_recording_end(
        tmp_path, monkeypatch, capsys, caller, agent, seconds):
    monkeypatch.chdir(tmp_path)
    _tone_call("resumes.wav", caller, agent, seconds)
    assert cli.main(["check", "resumes.wav"]) == 0
    out = capsys.readouterr().out
    assert "the caller finished and no reply was detected for" in out, out
    assert "recording ended, under" not in out, out
    assert "to respond" not in out, out


def test_a_reply_timed_from_the_agents_own_stop_is_still_a_reply(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    # the agent is still talking when the caller finishes, then answers later
    _tone_call("overlap.wav", [(2.0, 4.0)], [(3.9, 4.4), (7.4, 8.4)], 9.0)
    assert cli.main(["check", "overlap.wav"]) == 0
    assert "to respond: a slow reply" in capsys.readouterr().out


def test_no_page_promises_an_interpreter_path_that_is_not_printed():
    for page in (GUIDE, ROOT / "llms-full.txt"):
        text = _words(page.read_text(encoding="utf-8"))
        assert "interpreter path in the replay command" not in text, page.name


def test_refused_is_explained_as_the_program_counts_it():
    for name in ("docs/GETTING-STARTED.md", "llms-full.txt"):
        text = _words((ROOT / name).read_text(encoding="utf-8"))
        assert ("`refused` counts those whose two channels look swapped "
                "or mixed.") in text, name


def test_the_repository_ignores_the_replay_folder():
    if not (ROOT / ".gitignore").is_file():
        pytest.skip(".gitignore belongs to a git checkout, absent from the sdist tree")
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "hotato-replay/" in ignored
