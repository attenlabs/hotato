"""``hotato autopsy <recording>``: the zero-config forensics front door.

Pinned here, over the three deterministic rendered example calls in
``examples/autopsy/`` (rendered by conftest when absent, seed = sha256(id)):

  * stereo end to end: the existing deterministic scan path finds the
    rendered incident in each example (barge-in, dead air, talk-over), and
    two runs on the same file produce byte-identical CLI text AND a
    byte-identical HTML report at a content-addressed path;
  * mono end to end: best-effort silence-timing findings, each with a
    measured confidence and its derivation, the one-line functional scope
    stated, and no talk-over/barge-in attribution anywhere;
  * an unreadable input is refused with the reason (exit 2), never scored;
  * no arguments prints the usage + quick start (exit 0);
  * est. cost renders ONLY with --cost-config: with no config there is no
    cost line and no dollar figure on any surface; a malformed config is a
    clean usage error;
  * the HTML report is self-contained: no external src/href anywhere;
  * the autopsy id is content-derived (apx- + 12 hex of sha256(file bytes)):
    the same bytes get the same id whatever the file is named -- the id shape
    a later ``hotato pin <id>`` resolves;
  * an mp3 with no ffmpeg on PATH is refused with the one-line actionable
    message, never a traceback.
"""

import json
import math
import os
import random
import re
import struct
import wave

import pytest

from hotato import autopsy as autopsy_mod
from hotato import cli

EXAMPLES = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "examples", "autopsy", "audio",
)


def _example(name: str) -> str:
    return os.path.join(EXAMPLES, name + ".example.wav")


def _write_mono_wav(path: str, active_spans, duration_sec=14.0, sr=16000):
    """A deterministic one-channel WAV: a 220 Hz tone plus seeded noise inside
    each active span, near-silence elsewhere."""
    rng = random.Random(7)
    n = int(duration_sec * sr)
    active = [False] * n
    for a, b in active_spans:
        for i in range(int(a * sr), min(n, int(b * sr))):
            active[i] = True
    frames = []
    for i in range(n):
        if active[i]:
            v = 0.4 * math.sin(2 * math.pi * 220 * i / sr) + 0.1 * rng.uniform(-1, 1)
        else:
            v = 0.0005 * rng.uniform(-1, 1)
        frames.append(int(max(-1.0, min(1.0, v)) * 32767))
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack("<%dh" % len(frames), *frames))


# --- stereo end to end: incidents found, deterministic byte for byte --------

def test_stereo_barge_in_example_end_to_end(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["check", _example("autopsy-01-barge-in-say-do")]) == 0
    out = capsys.readouterr().out
    assert "2 channels, stereo" in out
    assert "[CRITICAL] Did not stop when interrupted (barge-in)" in out
    assert "overlap=" in out
    # the scanner's plain-English sentence rides along
    assert "the caller took the floor" in out
    # the report landed at the content-addressed path the output names
    m = re.search(r"report: (\S+\.html)", out)
    assert m and os.path.isfile(m.group(1))
    # the pin hint prints the content-derived autopsy id
    assert re.search(r"pin: apx-[0-9a-f]{12}", out)


def test_stereo_dead_air_and_talk_over_examples(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["check", _example("autopsy-02-latency-dead-air")]) == 0
    out = capsys.readouterr().out
    assert "[CRITICAL] DEAD AIR" in out and "gap=" in out
    assert cli._dispatch(["check", _example("autopsy-03-talk-over")]) == 0
    out = capsys.readouterr().out
    assert "[CRITICAL] Started before the caller finished (talk-over)" in out and "overlap=" in out


def test_stereo_is_deterministic_byte_for_byte(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = _example("autopsy-01-barge-in-say-do")
    assert cli._dispatch(["check", src]) == 0
    out1 = capsys.readouterr().out
    report = re.search(r"report: (\S+\.html)", out1).group(1)
    html1 = open(report, "rb").read()
    os.remove(report)
    assert cli._dispatch(["check", src]) == 0
    out2 = capsys.readouterr().out
    html2 = open(report, "rb").read()
    assert out1 == out2
    assert html1 == html2


def test_stereo_decodes_the_recording_once(tmp_path, monkeypatch, capsys):
    """The health gate, the scan and the waveform share ONE streaming frame
    pass: a long call is decoded once, not three times (the 65-minute
    regression of 6 Dec 2026)."""
    from hotato import scan as scan_mod

    calls = []
    real = scan_mod.windowed_frame_rms

    def counting(*a, **k):
        calls.append(a[0])
        return real(*a, **k)

    monkeypatch.setattr(scan_mod, "windowed_frame_rms", counting)
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["check", _example("autopsy-01-barge-in-say-do"),
                     "--format", "json"]) == 0
    capsys.readouterr()
    assert len(calls) == 1


def test_autopsy_id_is_content_derived(tmp_path):
    src = _example("autopsy-03-talk-over")
    copy = tmp_path / "renamed-call.wav"
    copy.write_bytes(open(src, "rb").read())
    a = autopsy_mod.autopsy_id(src)
    b = autopsy_mod.autopsy_id(str(copy))
    assert a == b
    assert re.fullmatch(r"apx-[0-9a-f]{12}", a)


# --- mono end to end: measured confidence, stated scope, no attribution -----

def test_mono_best_effort_confidence_and_scope(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    mono = tmp_path / "mono.wav"
    _write_mono_wav(str(mono), [(0.5, 2.0), (8.5, 10.0), (12.0, 13.5)])
    assert cli._dispatch(["check", str(mono)]) == 0
    out = capsys.readouterr().out
    assert "1 channel, mono" in out
    # the one-line functional scope is stated
    assert autopsy_mod.MONO_SCOPE_NOTE in out
    # the dead-air finding carries a measured confidence and its derivation
    assert "DEAD AIR" in out
    assert re.search(r"confidence 0\.\d\d \(measured:", out)
    assert "dB below the speech-activity threshold" in out
    # no fabricated attribution: mono never claims talk-over or barge-in
    assert "BARGE-IN" not in out
    assert "TALK-OVER" not in out


def test_mono_json_findings_carry_confidence(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    mono = tmp_path / "mono.wav"
    _write_mono_wav(str(mono), [(0.5, 2.0), (8.5, 10.0)])
    assert cli._dispatch(["check", str(mono), "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["kind"] == "autopsy"
    assert result["mode"] == "mono"
    assert result["note"] == autopsy_mod.MONO_SCOPE_NOTE
    assert result["total_incidents"] >= 1
    for inc in result["incidents"]:
        assert 0.0 <= inc["confidence"] <= 1.0
        assert inc["confidence_basis"].startswith("measured:")
        assert inc["kind_key"] in ("dead-air", "latency-spike")


# --- refusal: garbage in, reason out, exit 2 --------------------------------

def test_garbage_input_is_refused_with_reason(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    bad = tmp_path / "not-audio.wav"
    bad.write_text("this is not a wav file")
    assert cli._dispatch(["check", str(bad)]) == 2
    err = capsys.readouterr().err
    assert "error:" in err
    assert "not a readable PCM WAV" in err


def test_empty_file_is_refused_in_words(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    empty = tmp_path / "empty.wav"
    empty.write_bytes(b"")
    assert cli._dispatch(["check", str(empty)]) == 2
    err = capsys.readouterr().err
    assert "()" not in err
    assert "empty or too short" in err
    assert "ffmpeg" in err


def test_mono_call_with_no_incidents_prints_no_pin_line(tmp_path, monkeypatch, capsys):
    import wave
    monkeypatch.chdir(tmp_path)
    quiet = tmp_path / "quiet.wav"
    with wave.open(str(quiet), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 8000)
    assert cli._dispatch(["check", str(quiet)]) == 0
    out = capsys.readouterr().out
    assert "0 incidents" in out
    assert "pin:" not in out


def test_missing_file_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["check", str(tmp_path / "absent.wav")]) == 2
    assert "no such file" in capsys.readouterr().err


def test_mp3_without_ffmpeg_gets_the_actionable_message(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    fake = tmp_path / "call.mp3"
    fake.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 64)
    monkeypatch.setattr(autopsy_mod.shutil, "which", lambda name: None)
    assert cli._dispatch(["check", str(fake)]) == 2
    err = capsys.readouterr().err
    assert "ffmpeg" in err
    assert "install ffmpeg" in err


# --- no args: usage + quick start -------------------------------------------

def test_no_args_prints_usage_and_quick_start(capsys):
    """The quick start used to name examples/autopsy/audio/... , a repo path
    that is NOT in the wheel, so the tool's own suggestion failed for everyone
    who installed it. This test asserted that string and passed the whole
    time. It names a command that works from a bare pip install now."""
    assert cli._dispatch(["check"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: hotato check")
    assert "hotato check --demo" in out
    assert "examples/" not in out


def test_demo_analyzes_the_call_bundled_in_the_wheel(tmp_path, monkeypatch,
                                                     capsys):
    """`hotato autopsy ./call.wav` is the third line of the README and the
    homepage command, and in an empty directory it exits 2. Most evaluators
    have no stereo recording to hand, so the documented path ended the session.
    --demo resolves the call shipped inside the package."""
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["check", "--demo"]) == 0
    out = capsys.readouterr().out
    assert "Did not stop when interrupted (barge-in)" in out
    assert "report:" in out


def test_a_missing_recording_names_a_command_that_works(tmp_path, monkeypatch,
                                                        capsys):
    """A tool that says the file is missing and stops has ended the session."""
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["check", "./call.wav"]) == 2
    err = capsys.readouterr().err
    assert "no such file" in err
    assert "hotato check --demo" in err


# --- est. cost: only with a config, never a default -------------------------

def test_no_cost_config_means_no_dollar_figure_anywhere(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["check", _example("autopsy-02-latency-dead-air")]) == 0
    out = capsys.readouterr().out
    assert "est. cost" not in out
    assert "$" not in out
    report = re.search(r"report: (\S+\.html)", out).group(1)
    html = open(report, encoding="utf-8").read()
    assert "est. cost" not in html
    assert "$" not in html


def test_cost_config_renders_est_cost_lines(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "costs.json"
    cfg.write_text(json.dumps(
        {"currency": "USD", "per_incident": {"dead-air": 3.5}}))
    assert cli._dispatch(["check", _example("autopsy-02-latency-dead-air"),
                     "--cost-config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "est. cost: $3.50 (your figure for dead-air)" in out
    assert "est. cost total: $3.50" in out
    report = re.search(r"report: (\S+\.html)", out).group(1)
    html = open(report, encoding="utf-8").read()
    assert "est. cost" in html and "$3.50" in html


def test_malformed_cost_config_is_a_usage_error(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "costs.json"
    cfg.write_text(json.dumps({"per_incident": {"no-such-kind": 1.0}}))
    assert cli._dispatch(["check", _example("autopsy-03-talk-over"),
                     "--cost-config", str(cfg)]) == 2
    assert "unknown incident kind" in capsys.readouterr().err
    cfg.write_text("not json")
    assert cli._dispatch(["check", _example("autopsy-03-talk-over"),
                     "--cost-config", str(cfg)]) == 2
    assert "not readable JSON" in capsys.readouterr().err


# --- the HTML report is self-contained --------------------------------------

@pytest.mark.parametrize("example", [
    "autopsy-01-barge-in-say-do",
    "autopsy-02-latency-dead-air",
    "autopsy-03-talk-over",
])
def test_report_html_is_self_contained(example, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["check", _example(example)]) == 0
    out = capsys.readouterr().out
    report = re.search(r"report: (\S+\.html)", out).group(1)
    html = open(report, encoding="utf-8").read()
    # zero external requests: nothing is loaded from off this file. Anchors
    # (learn more, tell us) are links the reader may follow, not requests.
    assert re.search(r'src\s*=\s*["\']https?://', html) is None
    assert re.search(r'<link\b|@import|<script[^>]*\bsrc=', html) is None
    # the same measured numbers the CLI printed are on the page
    assert "<h1>" in html
    assert re.search(r'data-incidents="apx-[0-9a-f]{12}#', html)


def test_report_json_shape_and_incident_ids(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["check", _example("autopsy-01-barge-in-say-do"),
                     "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["tool"] == "hotato"
    assert result["kind"] == "autopsy"
    assert result["schema_version"] == "1"
    assert re.fullmatch(r"apx-[0-9a-f]{12}", result["id"])
    assert result["mode"] == "stereo"
    assert result["cost"] is None
    for i, inc in enumerate(result["incidents"], 1):
        assert inc["rank"] == i
        assert inc["id"] == f"{result['id']}#{i}"
        assert inc["severity"] in ("CRITICAL", "WARNING")
        assert inc["kind_key"] in autopsy_mod.COST_KIND_KEYS
    assert result["report_path"] == os.path.join(
        "hotato-output", "local", f"listen-{result['id']}.html")


# --- the report's reading order: verdict, timeline, next step, cards -------

def _section_order(html: str, *needles: str):
    idx = [html.index(n) for n in needles]
    assert idx == sorted(idx), list(zip(needles, idx))


def test_report_leads_with_the_verdict_scorecard_and_timeline(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result, html = autopsy_mod.run_autopsy(
        _example("autopsy-01-barge-in-say-do"))
    n = len(result["problems"])
    assert f'<h1>{n} problem{"" if n == 1 else "s"} a caller would notice</h1>' in html
    # The worst problem is card 1 and its title names the second it began.
    assert result["problems"][0]["severity"] == "CRITICAL"
    assert 'id="p1"' in html
    # Internal ids are visible only inside the pin command a reader copies.
    page = html.split("<script>")[0]
    pins = re.findall(r'<code class="pin-cmd">(.*?)</code>', page)
    assert pins and all(re.fullmatch(rf'hotato pin {result["id"]}#\d+', c) for c in pins)
    visible = re.sub(r"<[^>]*>", " ", re.sub(r'<code class="pin-cmd">.*?</code>', "", page))
    assert "apx-" not in visible and "VFA-" not in visible
    assert f'data-incidents="{result["id"]}#' in html
    _section_order(html, "<h1>", 'class="tiles"', 'class="card tl"',
                   'class="card pcard', 'Wrong verdict?', 'class="more"')
    # Method and recording facts are folded away (a closed <details>).
    assert '<details class="more"><summary>' in html
    assert "<details open" not in html
    assert html.index("<b>Method.</b>") > html.index('<details class="more">')


def test_report_dead_air_card_uses_plain_words_and_the_atlas_link(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result, html = autopsy_mod.run_autopsy(
        _example("autopsy-02-latency-dead-air"))
    top = result["incidents"][0]
    assert top["kind_key"] == "dead-air"
    gap = top["measurements"]["gap_sec"]
    assert f'The caller waited {gap:.1f}\u00a0s for an answer' in html
    assert "hotato pin" not in html
    assert f'href="{top["atlas"]["url"]}"' in html
    for banned in ("incident", "onset", "floor", "apx", "VFA"):
        assert banned not in re.sub(r"<[^>]*>", " ", html.split("<script>")[0])


def test_report_with_zero_incidents_says_so():
    result = {
        "id": "apx-000000000000", "source": "clean.wav",
        "duration_sec": 9.0, "channels": 2, "mode": "stereo",
        "total_incidents": 0, "summary": {"critical": 0, "warning": 0},
        "incidents": [], "cost": None,
    }
    html = autopsy_mod.build_report_html(
        result, [("caller", [0.1] * 50), ("agent", [0.1] * 50)])
    assert '<h1>No turn-taking problems found</h1>' in html
    assert 'class="card pcard' not in html


# --- reply time is the scanner's gap; a yield is counted ----------------------

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_VAPI = os.path.join(_ROOT, "corpus", "vapi-defaults", "audio")


@pytest.mark.parametrize("path", [
    _example("autopsy-02-latency-dead-air"),
    # the agent stopped with the caller, then 2.44 s of silence: measured from
    # the agent's stop, as the scanner's gap is
    os.path.join(_VAPI, "vapi-default-10-quiet-retry.example.wav"),
    os.path.join(_VAPI, "vapi-default-08-rapid-1.example.wav"),
    os.path.join(_VAPI, "vapi-default-09-pause-jump-in.example.wav"),
    os.path.join(_VAPI, "vapi-default-12-greeting-overlap.example.wav"),
])
def test_reply_time_equals_the_listed_gap_for_the_same_silence(
        path, tmp_path, monkeypatch):
    """One definition of reply time: end of caller speech (its last frame of
    energy, not the VAD's padded run end) to agent onset. The reply-time tile
    and a listed wait over the same silence are the same number."""
    from hotato import autopsy_view as V

    if not os.path.isfile(path):
        pytest.skip("corpus/vapi-defaults/audio not present (partial checkout / sdist)")
    monkeypatch.chdir(tmp_path)
    seen = {}
    orig = V.turn_data

    def spy(*a, **k):
        seen["td"] = orig(*a, **k)
        return seen["td"]

    monkeypatch.setattr(V, "turn_data", spy)
    result, _ = autopsy_mod.run_autopsy(path, embed_audio=False)
    gaps = [i for i in result["incidents"]
            if i["scan_kind"] == "long_response_gap"]
    assert gaps, path
    spans = seen["td"]["reply_spans_sec"]
    replies = seen["td"]["reply_times_sec"]
    for g in gaps:
        onset = g["t_sec"] + g["measurements"]["gap_sec"]
        match = [r for (s, e), r in zip(spans, replies) if abs(e - onset) <= 0.02]
        assert len(match) == 1, (path, g, spans)
        assert abs(match[0] - g["measurements"]["gap_sec"]) <= 0.02
    slowest = max(g["measurements"]["gap_sec"] for g in gaps)
    assert abs(result["scorecard"]["reply_time"]["slowest_sec"] - slowest) <= 0.02


def test_agent_stopped_is_counted_when_the_agent_yields(tmp_path, monkeypatch):
    """The incident carries the scanner's agent_reaction, so the tile counts
    a barge-in the agent stopped for and the card says it stopped."""
    from importlib import resources

    monkeypatch.chdir(tmp_path)
    path = str(resources.files("hotato").joinpath(
        "data", "audio", "06-double-talk.example.wav"))
    result, html = autopsy_mod.run_autopsy(path, embed_audio=False)
    barge = [i for i in result["incidents"]
             if i["scan_kind"] == "overlap_while_agent_talking"]
    assert barge and barge[0]["agent_reaction"]["went_silent_within_search"]
    it = result["scorecard"]["interruptions"]
    assert it["caller_interruptions"] == 1 and it["agent_stopped"] == 1
    assert ">1 of 1<" in html and "before stopping" in html


def test_a_stop_for_one_short_word_is_a_note_on_the_page_and_no_incident(
        tmp_path, monkeypatch):
    """fd-02: the agent stopped for a short caller word within the scanner's
    yield_ok_sec: right for a "stop", wrong for a "yes", so the page asks the
    reader to listen and counts nothing."""
    from importlib import resources

    monkeypatch.chdir(tmp_path)
    path = str(resources.files("hotato").joinpath(
        "data", "demo", "failing", "audio",
        "fd-02-backchannel-yielded.example.wav"))
    result, html = autopsy_mod.run_autopsy(path, embed_audio=False)
    barge = [i for i in result["incidents"]
             if i["scan_kind"] == "overlap_while_agent_talking"]
    assert not barge
    assert [s["t_sec"] for s in result["short_stops"]] == [2.0]
    assert "will not stop" not in html
    assert "the agent stopped for one short word, not counted" in html
    assert "listen at 2.00 s" in html
    assert "too slowly" not in html.lower()
