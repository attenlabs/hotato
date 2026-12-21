"""One swap assessor, pinned by golden cases; unaligned pairs; mono; near-duplicates.

* ``spec/swap_check_vectors.json`` holds the inputs and exact ``swap_check``
  blocks. The browser page's port (``try/engine.js`` in the site repository) runs
  the same file, so the two cannot drift apart.
* ``hotato check`` and ``hotato scan --stereo`` share ``assess_mapping``.
* two separate recordings that differ in length by more than 0.5 s are refused
  unless the caller attests ``aligned``;
* a mono recording carries no attribution of any kind.
"""

import json
import math
import os
import random
import struct
import wave

import pytest

from hotato import audioin, cli, core, scan, trust
from hotato import channels as ch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VECTORS = os.path.join(ROOT, "spec", "swap_check_vectors.json")
AUDIO = os.path.join(ROOT, "src", "hotato", "data", "audio")


def _cases():
    with open(VECTORS, encoding="utf-8") as fh:
        return json.load(fh)["cases"]


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["name"])
def test_swap_check_golden_vectors(case):
    assert ch.swap_check(**case["input"]) == case["expected"]


def test_vectors_cover_the_named_edges():
    names = " ".join(c["name"] for c in _cases())
    for edge in ("exactly 1.0 s", "0.99 s", "exactly 1.5x", "one turn",
                 "null both", "no speech", "never speaks"):
        assert edge in names


def _tone_wav(path, channels, rate=16000, secs=12.0, gain=(1.0, 1.0),
              noise=0.0, delay_sec=0.0):
    """channels: list of span lists, one per channel; a tone inside spans."""
    rng = random.Random(3)
    n = int(secs * rate)
    cols = []
    for k, spans in enumerate(channels):
        col = []
        for i in range(n):
            t = i / rate
            on = any(a <= t - (delay_sec if k else 0) < b for a, b in spans)
            v = (0.4 * math.sin(2 * math.pi * (220 + 90 * k) * t)
                 + 0.05 * rng.uniform(-1, 1)) if on else 0.0005 * rng.uniform(-1, 1)
            col.append(int(max(-1, min(1, v * gain[min(k, len(gain) - 1)])) * 32767))
        cols.append(col)
    with wave.open(path, "wb") as w:
        w.setnchannels(len(cols))
        w.setsampwidth(2)
        w.setframerate(rate)
        data = [x for frame in zip(*cols) for x in frame]
        w.writeframes(struct.pack("<%dh" % len(data), *data))


def test_check_and_scan_agree_on_the_mapping(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = os.path.join(AUDIO, sorted(
        f for f in os.listdir(AUDIO) if f.endswith(".example.wav"))[0])
    with wave.open(src) as w:
        params, raw = w.getparams(), w.readframes(w.getnframes())
    swapped = tmp_path / "swapped.wav"
    import array
    arr = array.array("h")
    arr.frombytes(raw)
    arr[0::2], arr[1::2] = arr[1::2], arr[0::2]
    with wave.open(str(swapped), "wb") as w:
        w.setparams(params)
        w.writeframes(arr.tobytes())
    for path in (src, str(swapped)):
        assert cli._dispatch(["check", path, "--format", "json"]) == 0
        checked = json.loads(capsys.readouterr().out)
        scanned = scan.scan_recording(path)
        # the two commands read speech with different voice detectors, so
        # the seconds can differ by a frame; the rule and its verdict cannot
        c_sw = checked["channel_mapping"]["swap_check"]
        s_sw = scanned["channel_mapping"]["swap_check"]
        assert set(c_sw) == set(s_sw)
        assert c_sw["rule"] == s_sw["rule"]
        assert (c_sw["suspected"], c_sw["fired"]) == (s_sw["suspected"], s_sw["fired"])


def test_assess_mapping_matches_swap_check_on_tracks():
    hop = 0.01
    caller = [True] * 300 + [False] * 700
    agent = [False] * 300 + [True] * 200 + [False] * 500
    got = ch.assess_mapping(caller, agent, hop, 0, 1)
    assert got["suspected"] is True and got["fired"] == "first-speaker"
    assert got["first_speech_sec"] == {"caller": 0.0, "agent": 3.0}
    assert ch.assess_mapping(agent, caller, hop, 0, 1)["suspected"] is False


def test_channel_mapping_source_browser_toggle_is_documented():
    doc = open(os.path.join(ROOT, "docs", "CHANNELS.md"), encoding="utf-8").read()
    assert "browser-toggle" in doc and "suspected_under_default" in doc


# --- pairs: no shared clock, no precise timing -------------------------------

def _pair(tmp_path, agent_delay):
    c = str(tmp_path / "c.wav")
    a = str(tmp_path / "a.wav")
    _tone_wav(c, [[(0.5, 3.0), (6.0, 8.0)]], secs=12.0)
    _tone_wav(a, [[(3.4, 5.5), (8.4, 11.0)]], secs=12.0 + agent_delay,
              delay_sec=0.0)
    return c, a


def test_equal_length_pair_scores_as_before(tmp_path):
    c, a = _pair(tmp_path, 0.0)
    env = core.run_single(caller=c, agent=a, onset_sec=6.0)
    pa = env["events"][0]["pair_alignment"]
    assert pa["length_skew_sec"] == 0.0 and pa["alignment_source"] == "equal-length"


def test_pair_with_skewed_start_is_not_scored(tmp_path):
    c, a = _pair(tmp_path, 1.5)
    with pytest.raises(ValueError, match="differ in length by 1.5 s"):
        core.run_single(caller=c, agent=a, onset_sec=6.0)
    with pytest.raises(ValueError, match="no shared start time"):
        core.dump_frames_for_input(caller=c, agent=a)
    out = tmp_path / "x.wav"
    with pytest.raises(ValueError, match="--aligned"):
        audioin.interleave_mono_pair(c, a, str(out))
    env = core.run_single(caller=c, agent=a, onset_sec=6.0, aligned=True)
    pa = env["events"][0]["pair_alignment"]
    assert pa["alignment_source"] == "attested" and pa["length_skew_sec"] == 1.5
    audioin.interleave_mono_pair(c, a, str(out), aligned=True)


def test_skew_at_the_limit_is_accepted(tmp_path):
    c, a = _pair(tmp_path, 0.5)
    env = core.run_single(caller=c, agent=a, onset_sec=6.0)
    assert env["events"][0]["pair_alignment"]["length_skew_sec"] == 0.5


def test_cli_run_refuses_a_skewed_pair_and_takes_aligned(tmp_path, capsys):
    c, a = _pair(tmp_path, 1.5)
    assert cli._dispatch(["report", "--caller", c, "--agent", a,
                          "--onset", "6.0", "--out", str(tmp_path / "r.html")]) == 2
    assert "--aligned" in capsys.readouterr().err


# --- mono: silence timing only ----------------------------------------------

def test_mono_makes_no_attribution_claims(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    p = str(tmp_path / "m.wav")
    _tone_wav(p, [[(0.5, 2.0), (9.0, 10.5)]], secs=14.0)
    assert cli._dispatch(["check", p, "--format", "json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["mode"] == "mono" and r["incidents"]
    assert {i["kind_key"] for i in r["incidents"]} <= {"dead-air", "latency-spike"}
    cm = r["channel_mapping"]
    assert cm["caller_channel"] is None and cm["agent_channel"] is None
    assert cm["swap_check"] is None
    assert all("atlas" not in i for i in r["incidents"])
    blob = json.dumps({"incidents": r["incidents"],
                       "problems": r["problems"]}).lower()
    assert "dead-air-after-caller" not in blob
    assert "talk-over" not in blob and "barge-in" not in blob
    assert "dead-air-after-caller" not in json.dumps(r).lower()


# --- near-duplicate channels -------------------------------------------------

def test_near_duplicate_channels_are_warned_not_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    p = str(tmp_path / "d.wav")
    # one mono call written to both channels at different gains: not byte-equal
    spans = [(0.5, 3.0), (6.0, 8.0)]
    rng = random.Random(1)
    rate, n = 16000, 12 * 16000
    base = []
    for i in range(n):
        t = i / rate
        on = any(a <= t < b for a, b in spans)
        base.append((0.4 * math.sin(2 * math.pi * 220 * t) + 0.05 * rng.uniform(-1, 1))
                    if on else 0.0005 * rng.uniform(-1, 1))
    with wave.open(p, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        data = []
        for v in base:
            data += [int(v * 32767), int(v * 0.7 * 32767)]
        w.writeframes(struct.pack("<%dh" % len(data), *data))
    rep = trust.trust_report(p)
    assert rep["scorable"] is True
    assert any(w.startswith(trust.NEAR_DUPLICATE_WARNING_PREFIX)
               for w in rep["warnings"])
    assert cli._dispatch(["check", p]) == 0
    assert "almost the same signal" in capsys.readouterr().out


def test_two_real_parties_get_no_near_duplicate_warning(tmp_path):
    p = str(tmp_path / "t.wav")
    _tone_wav(p, [[(0.5, 3.0), (6.0, 8.0)], [(3.4, 5.5), (8.4, 11.0)]])
    rep = trust.trust_report(p)
    assert not any(w.startswith(trust.NEAR_DUPLICATE_WARNING_PREFIX)
                   for w in rep["warnings"])
