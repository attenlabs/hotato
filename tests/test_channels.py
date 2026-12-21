"""Which channel is the caller: stated in every report, settable, and a swap warning.

Pinned here:
  * ``--caller-channel left|right|0|1`` parses, and ``right`` puts the agent on
    the other channel unless ``--agent-channel`` says otherwise;
  * ``hotato check`` / folder ``scan`` / ``scan --stereo`` carry a
    ``channel_mapping`` block (JSON), a ``channels:`` line (terminal) and a
    "channel map" row (HTML) saying which side was taken as the caller and why;
  * reading a swapped recording with ``--caller-channel right`` gives the same
    incidents as the original order (a swap flips a barge-in into a talk-over);
  * the swap warning is warn-only, never auto-swaps, and does not fire on the
    bundled calls in their right order;
  * the id of a non-default mapping differs, and ``hotato pin`` follows it;
  * Vapi: separate customer and assistant recordings are merged with the
    customer on channel 0; the vendor stereo file is the fallback.
"""

import argparse
import array
import json
import os
import shutil
import wave

import pytest

from hotato import audioin, autopsy, cli, pincmd, scan
from hotato import capture as cap
from hotato.channels import parse_channel, settle_agent_channel, swap_check

from .test_capture_vendor_shapes import _install_urlopen, _urls

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUDIO = os.path.join(ROOT, "src", "hotato", "data", "audio")
CALLS = sorted(f for f in os.listdir(AUDIO) if f.endswith(".example.wav"))


def _swap_file(src, dst):
    with wave.open(src) as w:
        params = w.getparams()
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    b = array.array("h", a)
    b[0::2], b[1::2] = a[1::2], a[0::2]
    with wave.open(dst, "wb") as o:
        o.setparams(params)
        o.writeframes(b.tobytes())


@pytest.fixture(scope="module")
def calls(tmp_path_factory):
    d = tmp_path_factory.mktemp("swaps")
    out = {}
    for name in CALLS:
        src = os.path.join(AUDIO, name)
        dst = str(d / ("swapped-" + name))
        _swap_file(src, dst)
        out[name] = (src, dst)
    return out


def test_parse_channel_words_and_numbers():
    assert parse_channel("left") == 0 and parse_channel("RIGHT") == 1
    assert parse_channel("1") == 1 and parse_channel("0") == 0
    with pytest.raises(argparse.ArgumentTypeError):
        parse_channel("middle")
    assert parse_channel("-1") == -1  # refused later as an out-of-range usage error


def test_right_caller_puts_the_agent_on_the_other_channel():
    p = cli.build_parser()
    argv = ["check", "x.wav", "--caller-channel", "right"]
    a = p.parse_args(argv)
    settle_agent_channel(a, argv)
    assert (a.caller_channel, a.agent_channel, a.channel_explicit) == (1, 0, True)
    argv = ["check", "x.wav", "--caller-channel", "right", "--agent-channel", "1"]
    a = p.parse_args(argv)
    settle_agent_channel(a, argv)
    assert (a.caller_channel, a.agent_channel) == (1, 1)  # explicit: refused later
    argv = ["check", "x.wav"]
    a = p.parse_args(argv)
    settle_agent_channel(a, argv)
    assert (a.caller_channel, a.agent_channel, a.channel_explicit) == (0, 1, False)


def test_every_stereo_command_takes_the_flag_in_words():
    p = cli.build_parser()
    for argv in (["run", "--stereo", "x.wav", "--caller-channel", "right"],
                 ["scan", "calls", "--caller-channel", "right"],
                 ["trust", "--stereo", "x.wav", "--caller-channel", "left"]):
        a = p.parse_args(argv)
        assert a.caller_channel in (0, 1)


def test_report_states_the_mapping_in_json_text_and_html():
    src = os.path.join(AUDIO, CALLS[5])
    res, html = autopsy.run_autopsy(src, embed_audio=False)
    m = res["channel_mapping"]
    assert (m["caller_channel"], m["agent_channel"]) == (0, 1)
    assert (m["caller_side"], m["agent_side"], m["source"]) == ("left", "right", "default")
    assert "no voice platform documents the order" in m["why"]
    assert "channels: caller = left (channel 0), agent = right (channel 1)" in autopsy.render_text(res, verbose=True)
    assert "channel map" in html and "caller = left" in html


def test_flag_is_named_as_the_reason_when_given():
    src = os.path.join(AUDIO, CALLS[5])
    res, _ = autopsy.run_autopsy(src, embed_audio=False, caller_channel=1,
                                 channel_explicit=True)
    m = res["channel_mapping"]
    assert (m["caller_channel"], m["agent_channel"], m["source"]) == (1, 0, "flag")
    assert "--caller-channel" in m["why"]


def test_reading_a_swapped_file_with_the_flag_matches_the_original(calls):
    for name in CALLS:
        src, swapped = calls[name]
        base, _ = autopsy.run_autopsy(src, embed_audio=False)
        fixed, _ = autopsy.run_autopsy(swapped, embed_audio=False,
                                       caller_channel=1, channel_explicit=True)

        def sig(r):
            return [(i["kind_key"], i["severity"], i["t_sec"]) for i in r["incidents"]]

        assert sig(fixed) == sig(base), name


def test_a_swap_changes_the_verdict_without_the_flag(calls):
    # the failure the warning exists for: severities flip silently
    changed = 0
    for name in CALLS:
        src, swapped = calls[name]
        base, _ = autopsy.run_autopsy(src, embed_audio=False)
        wrong, _ = autopsy.run_autopsy(swapped, embed_audio=False)
        if [i["kind_key"] for i in base["incidents"]] != [i["kind_key"] for i in wrong["incidents"]]:
            changed += 1
    assert changed >= 3


def test_no_warning_on_the_bundled_calls_in_their_own_order():
    for name in CALLS:
        res, _ = autopsy.run_autopsy(os.path.join(AUDIO, name), embed_audio=False)
        assert res["channel_mapping"]["swap_check"]["suspected"] is False, name


def test_warning_fires_on_most_swapped_bundled_calls_and_never_swaps(calls):
    hits = 0
    for name in CALLS:
        _src, swapped = calls[name]
        res, html = autopsy.run_autopsy(swapped, embed_audio=False)
        sc = res["channel_mapping"]["swap_check"]
        # warn only: the mapping used is still the default
        assert res["channel_mapping"]["caller_channel"] == 0
        if sc["suspected"]:
            hits += 1
            assert "may be swapped" in sc["reason"]
            assert "WARNING" in autopsy.render_text(res)
            assert "Check the channels" in html
    assert hits >= len(CALLS) // 2


def test_swap_check_rule_edges():
    # caller channel first by >= 1 s AND longer overall
    assert swap_check(0.2, 3.0, 20.0, 10.0)["suspected"]
    assert swap_check(0.2, None, 5.0, 0.0)["suspected"]  # agent never speaks
    assert not swap_check(0.2, 0.9, 20.0, 10.0)["suspected"]  # not first by 1 s
    assert not swap_check(0.2, 3.0, 10.0, 20.0)["suspected"]  # talks less
    assert not swap_check(None, 1.0, 0.0, 10.0)["suspected"]
    assert not swap_check(2.0, 0.5, 20.0, 10.0)["suspected"]  # agent first: the usual call


def test_swap_check_talk_time_shape_rule_edges():
    two = {"turns": 2, "longest_sec": 2.0}
    long_ = {"turns": 2, "longest_sec": 6.0}
    one_long = {"turns": 1, "longest_sec": 6.0}
    # caller speaks second, but talks 1.5x as long in turns 1.5x as long
    sc = swap_check(2.0, 0.3, 9.0, 6.0, long_, two, 0, 1)
    assert sc["suspected"] and sc["fired"] == "talk-time-shape"
    assert sc["fix_flag"] == "--caller-channel right"
    assert "--caller-channel right" in sc["reason"]
    assert not swap_check(2.0, 0.3, 8.9, 6.0, long_, two)["suspected"]  # under 1.5x
    assert not swap_check(2.0, 0.3, 9.0, 6.0, {"turns": 2, "longest_sec": 2.9},
                          two)["suspected"]  # longest turn under 1.5x
    # a one-turn clip has no turn-taking shape to read
    assert not swap_check(2.0, 0.3, 9.0, 6.0, one_long, two)["suspected"]
    assert not swap_check(2.0, 0.3, 9.0, 6.0, long_, {"turns": 1, "longest_sec": 2.0})["suspected"]
    # without turn stats the rule stays off (the old two-fact rule only)
    assert not swap_check(2.0, 0.3, 9.0, 6.0)["suspected"]


def _stitched_caller_first(dst, swap):
    """A caller-first call built from the bundled demo calls: the caller's turn
    from 01-hard-interruption on its own, then 08-rapid-turn-taking, then
    02-backchannel-mhm. The caller speaks first, so the who-speaks-first rule
    cannot see a swap; only the talk-time shape can."""
    def read(name):
        with wave.open(os.path.join(AUDIO, name)) as w:
            a = array.array("h")
            a.frombytes(w.readframes(w.getnframes()))
            return w.getframerate(), a

    sr, a01 = read("01-hard-interruption.example.wav")
    _, a08 = read("08-rapid-turn-taking.example.wav")
    _, a02 = read("02-backchannel-mhm.example.wav")
    s, e = int(2.4 * sr), int(4.7 * sr)
    first = array.array("h", [0] * (2 * (e - s)))
    first[0::2] = a01[2 * s:2 * e:2]
    out = first + a08 + a02
    if swap:
        b = array.array("h", out)
        b[0::2], b[1::2] = out[1::2], out[0::2]
        out = b
    with wave.open(dst, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(out.tobytes())
    return dst


def test_caller_first_call_in_its_own_order_does_not_warn(tmp_path):
    p = _stitched_caller_first(str(tmp_path / "ok.wav"), swap=False)
    res, _ = autopsy.run_autopsy(p, embed_audio=False)
    sc = res["channel_mapping"]["swap_check"]
    assert sc["first_speech_sec"]["caller"] < sc["first_speech_sec"]["agent"]
    assert sc["suspected"] is False
    assert "WARNING" not in autopsy.render_text(res)


def test_caller_first_call_swapped_warns_by_talk_time_shape(tmp_path):
    p = _stitched_caller_first(str(tmp_path / "sw.wav"), swap=True)
    res, html = autopsy.run_autopsy(p, embed_audio=False)
    sc = res["channel_mapping"]["swap_check"]
    assert sc["suspected"] and sc["fired"] == "talk-time-shape"
    # warn only, never swap
    assert res["channel_mapping"]["caller_channel"] == 0
    text = autopsy.render_text(res)
    assert "WARNING" in text and "--caller-channel right" in text
    assert "Check the channels" in html
    # the stereo scanner (scan --stereo) carries the same warning
    sres = scan.scan_recording(p)
    assert sres["channel_mapping"]["swap_check"]["suspected"]
    # and the flag it names gives the original order's answer, with no warning
    fixed, _ = autopsy.run_autopsy(p, embed_audio=False, caller_channel=1,
                                   channel_explicit=True)
    assert fixed["channel_mapping"]["swap_check"]["suspected"] is False


def test_shape_rule_adds_no_warning_on_bundled_calls_in_order():
    for name in CALLS:
        res, _ = autopsy.run_autopsy(os.path.join(AUDIO, name), embed_audio=False)
        assert res["channel_mapping"]["swap_check"]["fired"] is None, name


def test_id_follows_the_mapping_and_pin_uses_it(tmp_path, calls, monkeypatch):
    _src, swapped = calls[CALLS[5]]
    a, _ = autopsy.run_autopsy(swapped, embed_audio=False)
    b, _ = autopsy.run_autopsy(swapped, embed_audio=False, caller_channel=1,
                               channel_explicit=True)
    assert a["id"] != b["id"]
    env_dir = tmp_path / "env"
    env_dir.mkdir()
    (env_dir / f"autopsy-{b['id']}.json").write_text(
        json.dumps(dict(autopsy.envelope_dict(b), source_path=b["source_path"])))
    out = pincmd.run_pin(f"{b['id']}#1", from_dir=str(env_dir),
                         out_dir=str(tmp_path / "contracts"))
    assert out["pin"]["autopsy_id"] == b["id"]


def test_folder_scan_carries_the_mapping_and_counts_swapped_calls(tmp_path, calls):
    from hotato import scanfolder

    d = tmp_path / "calls"
    d.mkdir()
    for name in CALLS[:4]:
        shutil.copy(calls[name][0], d / name)
        shutil.copy(calls[name][1], d / ("swapped-" + name))
    res, _raw = scanfolder.run_scan_folder(str(d))
    cm = res["channel_mapping"]
    assert cm["caller_side"] == "left" and cm["source"] == "default"
    assert cm["swap_suspected_calls"] == len(cm["swap_suspected_files"]) >= 1
    assert all(f.startswith("swapped-") for f in cm["swap_suspected_files"])
    assert "channels: caller = left" in scanfolder.render_text(res, [])
    flagged, _ = scanfolder.run_scan_folder(
        str(d), caller_channel=1, channel_explicit=True)
    assert flagged["channel_mapping"]["caller_side"] == "right"
    assert flagged["id"] != res["id"]


def test_scan_stereo_result_carries_the_mapping():
    r = scan.scan_recording(os.path.join(AUDIO, CALLS[0]))
    assert r["channel_mapping"]["caller_side"] == "left"
    assert "channel_mapping" in r  # the default line prints only when it matters
    r = scan.scan_recording(os.path.join(AUDIO, CALLS[0]),
                            caller_channel=1, agent_channel=0)
    assert r["channel_mapping"]["source"] == "flag"


# --- Vapi: build the two channels from the separate recordings ---------------

def _mono_wav(tmp_path, name, samples, rate=8000):
    p = tmp_path / name
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array.array("h", samples).tobytes())
    return p.read_bytes()


def _routes(tmp_path, call, extra):
    routes = {"/call/": json.dumps(call).encode()}
    routes.update(extra)
    return routes


def test_vapi_builds_stereo_from_customer_and_assistant_recordings(tmp_path, monkeypatch):
    cust = _mono_wav(tmp_path, "c.wav", [100] * 800)
    asst = _mono_wav(tmp_path, "a.wav", [-200] * 1000)  # longer: padded on channel 0
    call = {"artifact": {
        "recording": {"stereoUrl": "https://media.test/vendor-stereo.wav",
                      "mono": {"customerUrl": "https://media.test/cust.wav",
                               "assistantUrl": "https://media.test/asst.wav"}}}}
    seen = []
    _install_urlopen(monkeypatch, _routes(tmp_path, call, {
        "cust.wav": cust, "asst.wav": asst}), seen)
    out = cap.capture_vapi(call_id="v1", api_key="k", out_path=str(tmp_path / "o.wav"))
    assert not any("vendor-stereo" in u for u in _urls(seen))
    with wave.open(out) as w:
        assert w.getnchannels() == 2 and w.getnframes() == 1000
        a = array.array("h")
        a.frombytes(w.readframes(1000))
    assert a[0] == 100 and a[1] == -200          # caller left, agent right
    assert a[2 * 900] == 0 and a[2 * 900 + 1] == -200  # shorter side padded


def test_vapi_presigned_pair_is_the_fallback_for_the_pair(tmp_path, monkeypatch):
    cust = _mono_wav(tmp_path, "c.wav", [7] * 400)
    asst = _mono_wav(tmp_path, "a.wav", [9] * 400)
    call = {"artifact": {"presignedCustomerUrl": "https://media.test/pc.wav",
                         "presignedAssistantUrl": "https://media.test/pa.wav"}}
    _install_urlopen(monkeypatch, _routes(tmp_path, call, {"pc.wav": cust, "pa.wav": asst}))
    out = cap.capture_vapi(call_id="v1", api_key="k", out_path=str(tmp_path / "o.wav"))
    with wave.open(out) as w:
        a = array.array("h")
        a.frombytes(w.readframes(1))
    assert (a[0], a[1]) == (7, 9)


def test_vapi_falls_back_to_the_stereo_file_when_the_pair_cannot_merge(
        tmp_path, monkeypatch, capsys):
    cust = _mono_wav(tmp_path, "c.wav", [1] * 400, rate=8000)
    asst = _mono_wav(tmp_path, "a.wav", [1] * 400, rate=16000)  # rates differ
    from .test_capture_vendor_shapes import _silent_wav_bytes

    stereo = _silent_wav_bytes(tmp_path, 2, "s.wav")
    call = {"artifact": {
        "recording": {"mono": {"customerUrl": "https://media.test/cust.wav",
                               "assistantUrl": "https://media.test/asst.wav"}},
        "presignedStereoUrl": "https://media.test/pre-stereo.wav"}}
    seen = []
    _install_urlopen(monkeypatch, _routes(tmp_path, call, {
        "cust.wav": cust, "asst.wav": asst, "pre-stereo.wav": stereo}), seen)
    out = cap.capture_vapi(call_id="v1", api_key="k", out_path=str(tmp_path / "o.wav"))
    assert any("pre-stereo.wav" in u for u in _urls(seen))
    assert audioin.open_audio(out).getnchannels() == 2
    # The fallback is never silent: one stderr line saying so, and why.
    lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]
    assert len(lines) == 1
    assert "could not build stereo" in lines[0]
    assert "using Vapi's stereo file instead" in lines[0]


def test_vapi_fallback_line_leaves_presigned_query_strings_out(tmp_path, capsys,
                                                                monkeypatch):
    def refuse(url, dest, timeout):
        raise ValueError(f"download refused: {url} (HTTP 403)")

    monkeypatch.setattr(cap, "_download", refuse)
    ok = cap._vapi_build_stereo(
        ("https://media.test/c.wav?X-Amz-Signature=SECRET1",
         "https://media.test/a.wav?X-Amz-Signature=SECRET2"),
        str(tmp_path / "o.wav"), timeout=5)
    err = capsys.readouterr().err
    assert ok is False
    assert "HTTP 403" in err and "https://media.test/c.wav?..." in err
    assert "SECRET" not in err


def test_interleave_rejects_stereo_inputs(tmp_path):
    p = tmp_path / "s.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(bytes(400))
    q = tmp_path / "m.wav"
    q.write_bytes(_mono_wav(tmp_path, "m0.wav", [0] * 100))
    with pytest.raises(ValueError, match="one channel"):
        audioin.interleave_mono_pair(str(p), str(q), str(tmp_path / "o.wav"))
