# ruff: noqa: F811  (fixtures imported from test_replay_elevenlabs are used by name)
"""Safety properties both hosted replay targets (``vapi:`` and ``elevenlabs:``) share, and the
ElevenLabs behaviours that came out of an independent check: the published client's interruption
rule, a greeting that arrives before the first caller frame, the client's first message, and a
queue notice. Everything runs against a stand-in on 127.0.0.1."""

from __future__ import annotations

import itertools
import struct
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hotato import cli
from hotato import replay as _replay
from hotato import replay_elevenlabs as _el
from hotato import replay_hosted as _hosted
from hotato import replay_vapi as _vapi

from .test_replay_elevenlabs import (  # noqa: F401  (fixtures used by name)
    AGENT,
    _expire_metadata,
    _result,
    _verify,
    el_env,
    pinned,
)
from .test_replay_vapi import ASSISTANT, SR, _write_pin

# --- the published client's rules --------------------------------------------------------------


def _agent_samples(tmp_path):
    out = _replay.read_caller_channel(str(tmp_path / "out" / "barge-el-001.wav"))
    return struct.unpack(f"<{len(out['agent']) // 2}h", out["agent"])


def test_the_published_clients_first_message_is_sent_first(pinned, tmp_path, el_env, capsys):
    fake = el_env("fixed")
    assert _verify(pinned, tmp_path) == 0
    assert fake.first_messages[0] == "conversation_initiation_client_data"
    assert set(fake.first_messages[1:]) <= {"audio", "pong"}


def test_a_queue_status_is_named_when_the_metadata_never_comes(pinned, tmp_path, el_env, capsys, monkeypatch, full_errors):
    _expire_metadata(monkeypatch, queued=True)
    el_env("queued")
    assert _verify(pinned, tmp_path) == 1
    reason = full_errors[0]
    assert "queue_status waiting" in reason and "no conversation_initiation_metadata" in reason


# --- the greeting that arrives before the first caller frame --------------------------------------

def test_agent_audio_that_arrives_before_the_first_caller_frame_is_played_from_zero(
        pinned, tmp_path, el_env, capsys, monkeypatch):
    el_env("greeting")
    ready = threading.Event()
    push = _hosted.Playout.push

    def received(play, chunk):
        push(play, chunk)
        if play.chunks == 5:
            ready.set()

    def wait_for_greeting():
        assert ready.wait(120), "hang guard: five greeting chunks did not arrive"

    # The fake agent sends one chunk for each caller frame it hears. A loaded
    # machine that falls behind sends its frames in a burst and would play the
    # queue dry before the answers arrive: a silence this agent never made. So
    # each frame's playout first waits for the chunk that is due by then.
    take = _hosted.Playout.take
    step = itertools.count()

    def take_when_arrived(play, n):
        due = 5 + min(max(next(step) - 10, 0), 80)  # the greeting, then frames 10..89
        for _ in range(12000):
            if play.chunks >= due:
                return take(play, n)
            threading.Event().wait(0.01)
        raise AssertionError(f"hang guard: agent chunk {due} did not arrive")

    monkeypatch.setattr(_hosted.Playout, "push", received)
    monkeypatch.setattr(_hosted.Playout, "take", take_when_arrived)
    monkeypatch.setattr(_el, "_after_metadata", wait_for_greeting)
    assert _verify(pinned, tmp_path) == 1  # it never yields: red, but the greeting is not lost
    rec = _result(capsys)["results"][0]["replay"]
    assert rec["audio_before_first_frame"] == 5
    ag = _agent_samples(tmp_path)
    loud = [i for i, x in enumerate(ag) if abs(x) > 3000]
    assert loud[0] < 0.05 * SR  # from t=0, not dropped
    assert max(abs(x) for x in ag[int(0.12 * SR):int(0.18 * SR)]) < 100  # five 20 ms chunks, then a gap


@pytest.mark.parametrize("pin_rate", [8000, 16000])
def test_the_pin_is_resampled_as_it_is_sent_to_the_same_samples_as_resampling_it_whole(
        tmp_path, el_env, pin_rate):
    from hotato.replay_stacks import _resample_pcm
    wav = _write_pin(tmp_path / "pin.wav", sr=pin_rate)
    fake = el_env("buggy", in_fmt="pcm_24000")
    target = _replay.parse_target(f"elevenlabs:{AGENT}", allow_remote=True)
    _replay.replay_call(wav, target, out_wav=str(tmp_path / "o.wav"), contract_id="c", expect="yield")
    caller = _replay.read_caller_channel(wav)["caller"]
    whole = _resample_pcm(caller, pin_rate, 24000)
    got = bytes(fake.received)
    assert len(got) == 2 * 24000 * 2
    assert got == (whole + bytes(len(got)))[:len(got)]


# --- a key that cannot be sent never reaches an error message --------------------------------------

_BAD_KEYS = ["SECRETpart\nINJECTED", "SECRETpart\x07tail", "SECRETpartéÿ", "SECRET part tail"]


@pytest.mark.parametrize("vendor,env_name,spec", [
    ("vapi", "VAPI_API_KEY", f"vapi:{ASSISTANT}"),
    ("elevenlabs", "ELEVENLABS_API_KEY", f"elevenlabs:{AGENT}")])
@pytest.mark.parametrize("bad", _BAD_KEYS)
def test_a_key_with_a_control_or_non_ascii_character_is_refused_before_any_request(
        pinned, tmp_path, monkeypatch, capsys, vendor, env_name, spec, bad):
    for name in ("VAPI_API_KEY", "ELEVENLABS_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(env_name, bad)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "h"))
    seen = []

    class H(BaseHTTPRequestHandler):  # records any request: there must be none
        def do_GET(self):
            seen.append(self.path)

        do_POST = do_GET

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv(f"HOTATO_{vendor.upper()}_API_BASE", f"http://127.0.0.1:{srv.server_address[1]}")
    try:
        rc = cli.main(["contract", "verify", str(pinned), "--replay", "--agent", spec,
                       "--replay-out", str(tmp_path / "o"), "--format", "json"])
    finally:
        srv.shutdown()
    cap = capsys.readouterr()
    assert rc == 2 and seen == []
    assert "cannot be used" in cap.out + cap.err
    for piece in ("SECRET", "INJECTED", "tail", "é"):
        assert piece not in cap.out + cap.err


@pytest.mark.parametrize("vendor,spec", [("vapi", f"vapi:{ASSISTANT}"),
                                         ("elevenlabs", f"elevenlabs:{AGENT}")])
def test_a_stored_key_with_a_control_character_is_refused_the_same_way(
        tmp_path, monkeypatch, vendor, spec):
    from hotato import connections
    for name in ("VAPI_API_KEY", "ELEVENLABS_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "h"))
    connections.save(vendor, {"api_key": "STOREDpart\nmore"})
    with pytest.raises(ValueError, match="cannot be used") as e:
        _replay.parse_target(spec, allow_remote=True)
    assert "STORED" not in str(e.value) and "more" not in str(e.value)


@pytest.mark.parametrize("vendor", ["Vapi", "ElevenLabs"])
def test_a_header_the_http_layer_rejects_is_never_repeated_in_the_error(vendor):
    secret = "SECRETpart\nINJECTED"
    for header in ({"authorization": "Bearer " + secret}, {"xi-api-key": secret}):
        with pytest.raises(_replay.ReplayError) as e:
            _hosted.http_json(vendor, "GET", "http://127.0.0.1:9/x", header, None, 2)
        assert "SECRET" not in str(e.value) and "INJECTED" not in str(e.value)
        assert "could not send" in str(e.value)


def test_a_key_that_changes_after_parsing_is_still_refused_without_being_shown(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "SECRETpart\nINJECTED")
    target = {"kind": "elevenlabs", "agent_id": AGENT, "api_base": "http://127.0.0.1:9",
              "allow_remote": False}
    with pytest.raises(_replay.ReplayError) as e:
        _el.run_elevenlabs_call(target, bytes(640), rate=16000, frame_ms=20, timeout=1, contract_id="c")
    assert "SECRET" not in str(e.value) and "cannot be used" in str(e.value)
    monkeypatch.setenv("VAPI_API_KEY", "SECRETpart\nINJECTED")
    vt = {"kind": "vapi", "assistant_id": ASSISTANT, "api_base": "http://127.0.0.1:9", "allow_remote": False}
    with pytest.raises(_replay.ReplayError) as e:
        _vapi.run_vapi_call(vt, bytes(640), rate=16000, frame_ms=20, timeout=1, contract_id="c")
    assert "SECRET" not in str(e.value) and "cannot be used" in str(e.value)


# --- the socket-URL check, both vendors --------------------------------------------------------------

def _checks():
    return [("vapi", _vapi._check_socket_url, "https://api.vapi.ai", "/x/transport"),
            ("elevenlabs", _el._check_socket_url, "https://api.elevenlabs.io", "/v1/convai/conversation")]


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
@pytest.mark.parametrize("scheme", ["ws", "wss"])
def test_loopback_hosts_are_accepted_when_the_base_is_loopback(host, scheme):
    for _name, check, _base, path in _checks():
        url = f"{scheme}://{host}:8123{path}?t=1"
        assert check(url, "http://127.0.0.1:1", True) == url


@pytest.mark.parametrize("url_host", ["evil.example.com", "api.vapi.ai", "api.elevenlabs.io",
                                      "127.0.0.1.evil.example.com", "10.0.0.5"])
def test_wss_to_any_other_host_is_refused_even_with_the_loopback_base_set(url_host):
    for _name, check, _base, path in _checks():
        with pytest.raises(_replay.ReplayError, match="off its API host") as e:
            check(f"wss://{url_host}{path}?token=SECRETTOKEN", "http://127.0.0.1:1", True)
        assert "SECRETTOKEN" not in str(e.value)


@pytest.mark.parametrize("bad_port", ["abc", "99999999", "-1"])
@pytest.mark.parametrize("loopback", [True, False])
def test_a_malformed_port_is_a_not_scorable_error_not_a_crash(bad_port, loopback):
    for _name, check, base, path in _checks():
        host = "127.0.0.1" if loopback else base.split("//")[1]
        with pytest.raises(_replay.ReplayError, match="malformed port"):
            check(f"wss://{host}:{bad_port}{path}", "http://127.0.0.1:1" if loopback else base, loopback)


def test_an_interruption_drops_the_half_sample_too():
    play = _hosted.Playout(SR)
    play.push(b"\x01\x02\x03")  # one sample and half of the next
    play.clear()
    play.push(b"\x04\x05\x06\x07")
    assert play.take(4) == b"\x04\x05\x06\x07"
