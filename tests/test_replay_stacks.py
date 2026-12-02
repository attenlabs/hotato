"""LiveKit and Pipecat replay targets (``livekit:`` / ``pipecat:``, docs/REPLAY.md).

Everything runs in-process: a fake LiveKit driver (and a fake ``livekit.rtc``
module for the real driver), a fake Pipecat bot behind a fake WebSocket client
with a stand-in for Pipecat's protobuf schema, and a fake clock. No network, no
LiveKit server, no Pipecat. The two tests that check the real SDK surfaces skip
when the optional extras are not installed.

The promise under test is the same as for ``cmd:`` and ``ws://``: an agent
that still talks over the caller stays red, a fixed one goes green, and a call
that could not be completed (agent unreachable, absent, silent) is a
not-scorable failure, never a pass.
"""

from __future__ import annotations

import array
import base64
import hashlib
import hmac
import json
import math
import queue
import socket
import struct
import sys
import threading
import wave
from types import SimpleNamespace

import pytest

from hotato import cli, sdk
from hotato import replay as _replay
from hotato import replay_stacks as _stacks
from hotato._engine.vad import BackendUnavailable
from hotato.livekit_session import LiveKitCallerSession, LiveKitRTCDriver, LiveKitSessionError
from hotato.websocket_transport import WebSocketMessage

SR = 16000


# --- the pinned incident ------------------------------------------------------------

def _write_stereo(path, caller_segments, agent_segments, *, duration_sec=6.0, sr=SR):
    def _on(segments, t):
        return any(start <= t < end for start, end in segments)

    frames = bytearray()
    for i in range(int(duration_sec * sr)):
        t = i / sr
        c = int(0.35 * 32767 * math.sin(2 * math.pi * 220.0 * t)) if _on(caller_segments, t) else 0
        a = int(0.35 * 32767 * math.sin(2 * math.pi * 330.0 * t)) if _on(agent_segments, t) else 0
        frames += struct.pack("<hh", c, a)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(frames))
    return str(path)


@pytest.fixture(scope="module")
def pinned(tmp_path_factory):
    """The caller barges in at 2.0 s; the pinned agent talks over them to
    5.5 s. Labelled yield, so the frozen contract is red."""
    d = tmp_path_factory.mktemp("pinned-stacks")
    wav = _write_stereo(d / "incident.wav", [(2.0, 4.0)], [(0.3, 5.5)])
    out = d / "contracts"
    rc = cli.main(["contract", "create", "--stereo", wav, "--id", "barge-lk-001",
                   "--onset", "2.0", "--expect", "yield", "--out", str(out)])
    assert rc == 0
    return out


class _Agent:
    """The replay fake agent, in-process: talks (330 Hz) from 0.3 s to 5.5 s.
    buggy talks over the caller; fixed stops after 60 ms of caller speech;
    silent sends silence; mute sends nothing at all."""

    def __init__(self, mode):
        self.mode = mode
        self.heard = 0
        self.yielded = False
        self.t = 0

    def step(self, frame, rate):
        n = len(frame) // 2
        caller = array.array("h", frame)
        rms = math.sqrt(sum(x * x for x in caller) / max(1, n))
        self.heard = self.heard + 1 if rms > 1000 else 0
        if self.mode == "fixed" and self.heard >= 3:
            self.yielded = True
        out = array.array("h", bytes(len(frame)))
        if self.mode in ("buggy", "fixed") and not self.yielded:
            for i in range(n):
                t = (self.t + i) / rate
                if 0.3 <= t < 5.5:
                    out[i] = int(0.35 * 32767 * math.sin(2 * math.pi * 330.0 * t))
        self.t += n
        return None if self.mode == "mute" else out.tobytes()


class _Clock:
    """A fake monotonic clock; ``sleep`` advances it after ``settle``."""

    def __init__(self):
        self.now = 1000.0
        self.settle = lambda: None

    def clock(self):
        return self.now

    def sleep(self, dt):
        self.settle()
        self.now += max(0.0, dt)


@pytest.fixture
def fake_clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(_stacks, "_clock", c.clock)
    monkeypatch.setattr(_stacks, "_sleep", c.sleep)
    return c


@pytest.fixture
def have_extras(monkeypatch):
    monkeypatch.setattr(_stacks, "_have_module", lambda name: True)
    monkeypatch.setenv("LIVEKIT_API_KEY", "devkey")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "devsecret-not-real")
    monkeypatch.delenv("LIVEKIT_URL", raising=False)


def _jwt_claims(token, secret="devsecret-not-real"):
    head, body, sig = token.split(".")
    want = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    assert base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4)) == want
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


# --- LiveKit: target parsing ------------------------------------------------------------

def test_livekit_target_parses_with_defaults(have_extras):
    t = _replay.parse_target("livekit:ws://127.0.0.1:7880")
    assert t["kind"] == "livekit" and t["url"] == "ws://127.0.0.1:7880"
    assert t["agent"] == "agent-*" and t["room"] is None and t["agent_name"] is None
    assert t["allow_remote"] is False and len(t["endpoint_sha256"]) == 64
    assert "devsecret" not in json.dumps(t)
    t = _replay.parse_target("livekit:ws://localhost:7880?room=r-1&agent=support-bot&agent_name=support")
    assert (t["room"], t["agent"], t["agent_name"]) == ("r-1", "support-bot", "support")
    assert t["display"].startswith("livekit:ws://localhost:7880?")


def test_livekit_url_can_come_from_the_environment(have_extras, monkeypatch):
    monkeypatch.setenv("LIVEKIT_URL", "ws://127.0.0.1:7880")
    t = _replay.parse_target("livekit:?room=demo")
    assert t["url"] == "ws://127.0.0.1:7880" and t["room"] == "demo"


@pytest.mark.parametrize("spec, match", [
    ("livekit:", "needs the LiveKit server URL"),
    ("livekit:http://127.0.0.1:7880", "ws:// or wss://"),
    ("livekit:ws://127.0.0.1:7880?token=abc", "unknown option 'token'"),
    ("livekit:ws://127.0.0.1:7880?room=a/b", "room="),
    ("livekit:ws://127.0.0.1:7880?agent=*", "agent="),
    ("livekit:ws://user:pw@127.0.0.1:7880", "credentials"),
    ("livekit:wss://lk.example.com", "--replay-allow-remote"),
])
def test_livekit_target_refuses(have_extras, spec, match):
    with pytest.raises(ValueError, match=match):
        _replay.parse_target(spec)


def test_livekit_remote_needs_opt_in_and_wss(have_extras):
    t = _replay.parse_target("livekit:wss://lk.example.com", allow_remote=True)
    assert t["allow_remote"] is True
    with pytest.raises(ValueError, match="wss://"):
        _replay.parse_target("livekit:ws://lk.example.com", allow_remote=True)


def test_livekit_needs_api_credentials(have_extras, monkeypatch):
    monkeypatch.delenv("LIVEKIT_API_SECRET")
    with pytest.raises(ValueError, match="LIVEKIT_API_SECRET"):
        _replay.parse_target("livekit:ws://127.0.0.1:7880")


def test_missing_extra_is_backend_unavailable_and_exit_2(pinned, monkeypatch, capsys):
    monkeypatch.setattr(_stacks, "_have_module", lambda name: False)
    monkeypatch.setenv("LIVEKIT_API_KEY", "k")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "s")
    with pytest.raises(BackendUnavailable, match=r"hotato\[livekit\]"):
        _replay.parse_target("livekit:ws://127.0.0.1:7880")
    with pytest.raises(BackendUnavailable, match=r"hotato\[pipecat\]"):
        sdk.replay(pinned, "pipecat:ws://127.0.0.1:8765")
    rc = cli.main(["contract", "verify", str(pinned), "--replay",
                   "--agent", "livekit:ws://127.0.0.1:7880"])
    assert rc == 2
    assert "hotato[livekit]" in capsys.readouterr().err


def test_minted_token_is_a_signed_room_grant():
    token = _stacks.mint_livekit_token("devkey", "devsecret-not-real", room="r1",
                                       identity="hotato-caller", agent_name="support",
                                       now=1_700_000_000)
    claims = _jwt_claims(token)
    assert claims["iss"] == "devkey" and claims["sub"] == "hotato-caller"
    assert claims["video"] == {"room": "r1", "roomJoin": True, "canPublish": True,
                               "canSubscribe": True, "canPublishData": True}
    assert claims["roomConfig"] == {"agents": [{"agentName": "support"}]}
    assert claims["nbf"] < 1_700_000_000 < claims["exp"]


# --- LiveKit: the call ------------------------------------------------------------------

class _FakeLiveKitDriver:
    """Implements the LiveKitTransportDriver seam; the agent answers each
    published caller frame on the fake clock."""

    def __init__(self, agent, clock, *, join=True, subscribe=True, refuse=False,
                 leave_after=None, leave_on_join=False, identity="agent-AJ_x1"):
        self.agent, self.clock = agent, clock
        self.join, self.subscribe, self.refuse = join, subscribe, refuse
        self.leave_on_join = leave_on_join
        self.leave_after, self.identity = leave_after, identity
        self.connected = None
        self.closed = False

    def connect(self, *, event_sink, **kwargs):
        self.connected = kwargs
        if self.refuse:
            raise LiveKitSessionError("LiveKit connect failed (ConnectionRefusedError)")
        self.sink = event_sink
        event_sink({"transport_event": "lifecycle", "status": "connected",
                    "participant_identity": None})
        if self.join:
            event_sink({"transport_event": "lifecycle", "status": "target_present_at_connect",
                        "participant_identity": self.identity})
        if self.subscribe:
            event_sink({"transport_event": "lifecycle", "status": "caller_track_subscribed",
                        "participant_identity": None})
        if self.leave_on_join:
            event_sink({"transport_event": "lifecycle", "status": "target_disconnected",
                        "participant_identity": self.identity})

    def publish_audio(self, pcm, *, sample_rate_hz, frame_duration_ms, timeout_seconds):
        step = sample_rate_hz * frame_duration_ms // 1000 * 2
        for index, offset in enumerate(range(0, len(pcm), step)):
            self.clock.sleep(frame_duration_ms / 1000.0)
            out = self.agent.step(pcm[offset:offset + step], sample_rate_hz)
            if out is not None:
                self.sink({"transport_event": "audio_frame", "participant_identity": self.identity,
                           "pcm_s16le": out, "sample_rate_hz": sample_rate_hz, "channels": 1})
            if self.leave_after is not None and index == self.leave_after:
                self.sink({"transport_event": "lifecycle", "status": "target_disconnected",
                           "participant_identity": self.identity})

    def publish_data(self, *args, **kwargs):
        pass

    def publish_dtmf(self, *args, **kwargs):
        pass

    def close(self, *, timeout_seconds):
        self.closed = True


def _use_livekit(monkeypatch, fake_clock, mode, **kw):
    driver = _FakeLiveKitDriver(_Agent(mode), fake_clock, **kw)
    monkeypatch.setattr(_stacks, "_driver_factory", lambda: driver)
    return driver


def test_livekit_replay_red_while_buggy_green_once_fixed(pinned, tmp_path, have_extras,
                                                         fake_clock, monkeypatch):
    driver = _use_livekit(monkeypatch, fake_clock, "buggy")
    red = sdk.replay(pinned, "livekit:ws://127.0.0.1:7880", out_dir=tmp_path / "red")
    assert red.passed is False and red.lane == "replay"
    assert red.replay["target_kind"] == "livekit" and red.replay["pace"] == "realtime"
    c = red.results[0]
    assert c.scorable is True and c.passed is False
    assert c.replay["target_kind"] == "livekit" and c.replay["pace"] == "realtime"
    assert c.replay["room"].startswith("hotato-replay-barge-lk-001-")
    assert c.replay["agent_identity"] == "agent-AJ_x1"
    assert driver.closed is True
    kw = driver.connected
    assert kw["target_identity"] == "agent-*" and kw["sample_rate_hz"] == SR
    assert kw["receive_sample_rate_hz"] == SR
    claims = _jwt_claims(kw["token"])
    assert claims["video"]["room"] == c.replay["room"] and claims["sub"] == "hotato-caller"

    _use_livekit(monkeypatch, fake_clock, "fixed")
    green = sdk.replay(pinned, "livekit:ws://127.0.0.1:7880?room=fixed-room",
                       out_dir=tmp_path / "green")
    assert green.passed is True, green.results[0]
    rec = green.results[0].replay
    assert rec["room"] == "fixed-room" and rec["agent_audio_changed"] is True
    with wave.open(str(tmp_path / "green" / "barge-lk-001.wav"), "rb") as w:
        assert (w.getnchannels(), w.getframerate()) == (2, SR)


@pytest.mark.parametrize("kw, mode, reason", [
    ({"refuse": True}, "buggy", "could not join LiveKit room"),
    ({"join": False}, "buggy", "no agent matching 'agent-*' joined"),
    ({"subscribe": False}, "buggy", "did not subscribe to the caller's audio"),
    ({}, "silent", "the agent sent only silence"),
    ({}, "mute", "the agent sent no audio"),
    ({"leave_after": 50}, "buggy", "left room"),
    ({"leave_on_join": True}, "buggy", "left room"),
])
def test_livekit_call_that_cannot_complete_is_red_not_scorable(
        pinned, tmp_path, have_extras, fake_clock, monkeypatch, kw, mode, reason):
    _use_livekit(monkeypatch, fake_clock, mode, **kw)
    result = sdk.replay(pinned, "livekit:ws://127.0.0.1:7880", out_dir=tmp_path,
                        timeout=0.2)
    c = result.results[0]
    assert result.passed is False and c.passed is False and c.scorable is False
    assert reason in c.not_scorable_reason
    assert c.replay["error"]


# --- LiveKit: the real driver's agent-identity prefix (fake rtc module) -------------------

class _RTC:
    class RoomOptions:
        def __init__(self, *, auto_subscribe=True):
            self.auto_subscribe = auto_subscribe

    class TrackSource:
        SOURCE_MICROPHONE = "microphone"

    class TrackKind:
        KIND_AUDIO = "audio"

    class TrackPublishOptions:
        source = None

    class ParticipantTrackPermission:
        def __init__(self, **kwargs):
            self.values = kwargs

    class LocalAudioTrack:
        @staticmethod
        def create_audio_track(name, source):
            return (name, source)

    class AudioSource:
        def __init__(self, *args, **kwargs):
            pass

        async def aclose(self):
            pass

    AudioFrame = AudioStream = object

    def __init__(self):
        self.room = None

    def Room(self):
        rtc = self

        class Participant:
            def __init__(self):
                self.permissions = []

            async def publish_track(self, track, options):
                pass

            def set_track_subscription_permissions(self, **kwargs):
                self.permissions.append(kwargs)

        class Room:
            def __init__(self):
                self.handlers = {}
                self.local_participant = Participant()
                self.remote_participants = {}

            def on(self, name):
                def decorate(callback):
                    self.handlers[name] = callback
                    return callback
                return decorate

            async def connect(self, url, token, *, options=None):
                pass

            async def disconnect(self):
                pass

        rtc.room = Room()
        return rtc.room


def test_real_driver_resolves_an_agent_identity_prefix():
    rtc = _RTC()
    driver = LiveKitRTCDriver(rtc_module=rtc)
    events = []
    driver.connect(url="ws://127.0.0.1:7880", token="t", target_identity="agent-*",
                   sample_rate_hz=SR, receive_sample_rate_hz=SR, audio_queue_ms=100,
                   max_remote_tracks=1, event_sink=events.append, timeout_seconds=5)
    try:
        room = rtc.room
        done = threading.Event()

        def fire():
            # A track event from a prefix match that never joined binds nothing.
            room.handlers["track_published"](
                SimpleNamespace(kind="audio", track=None, set_subscribed=lambda value: None),
                SimpleNamespace(identity="agent-early"))
            room.handlers["participant_connected"](SimpleNamespace(identity="hotato-other"))
            room.handlers["participant_connected"](SimpleNamespace(identity="agent-AJ_7"))
            room.handlers["participant_connected"](SimpleNamespace(identity="agent-AJ_8"))
            room.handlers["local_track_subscribed"](object())
            done.set()

        driver._loop.call_soon_threadsafe(fire)  # SDK callbacks run on the SDK loop
        assert done.wait(5)
    finally:
        driver.close(timeout_seconds=5)
    joined = [e for e in events if e.get("status") == "target_connected"]
    assert [e["participant_identity"] for e in joined] == ["agent-AJ_7"]
    assert any(e.get("status") == "caller_track_subscribed" for e in events)
    perms = room.local_participant.permissions
    assert perms[0]["participant_permissions"][0].values["participant_identity"] == "agent-*"
    assert perms[-1]["participant_permissions"][0].values["participant_identity"] == "agent-AJ_7"
    assert perms[-1]["allow_all_participants"] is False


def test_caller_session_refuses_an_identity_prefix():
    with pytest.raises(ValueError, match="exact identity"):
        LiveKitCallerSession("ws://127.0.0.1:7880", "t", target_identity="agent-*",
                             driver=object())


def test_real_livekit_sdk_has_the_surface_replay_uses():
    rtc = pytest.importorskip("livekit.rtc")
    LiveKitRTCDriver(rtc_module=rtc)


# --- Pipecat ---------------------------------------------------------------------------

class _PB2:
    """Stand-in for pipecat.frames.protobufs.frames_pb2 (Frame with an
    ``audio`` member); the encoding is private to the test."""

    class Frame:
        def __init__(self):
            self.audio = SimpleNamespace(audio=b"", sample_rate=0, num_channels=0)
            self._which = "audio"

        def SerializeToString(self):
            a = self.audio
            return b"AUD" + struct.pack("<II", a.sample_rate, a.num_channels) + bytes(a.audio)

        def WhichOneof(self, name):
            assert name == "frame"
            return self._which

        @classmethod
        def FromString(cls, data):
            frame = cls()
            if data[:3] == b"AUD":
                rate, ch = struct.unpack("<II", data[3:11])
                frame.audio = SimpleNamespace(audio=data[11:], sample_rate=rate, num_channels=ch)
            elif data[:3] == b"TXT":
                frame._which = "text"
            else:
                raise ValueError("not a frame")
            return frame


class _FakeBot:
    """A Pipecat bot behind a fake WebSocket client: answers every caller
    audio frame at the rate it arrived."""

    def __init__(self, agent, *, close_after=None, garbage=False):
        self.agent = agent
        self.close_after, self.garbage = close_after, garbage
        self.q = queue.Queue()
        self.cond = threading.Condition()
        self.waiting = False
        self.received = []
        self.closed = False
        self.q.put(WebSocketMessage("text", '{"label": "rtvi-ai"}'))
        self.q.put(WebSocketMessage("binary", b"TXT hello"))

    def set_deadline(self, deadline):
        pass

    def set_timeout(self, timeout):
        pass

    def send_binary(self, payload):
        frame = _PB2.Frame.FromString(payload)
        self.received.append(frame.audio.sample_rate)
        out = self.agent.step(bytes(frame.audio.audio), frame.audio.sample_rate)
        if self.garbage:
            self.q.put(WebSocketMessage("binary", b"\x08\x01junk"))
        elif out is not None:
            reply = _PB2.Frame()
            reply.audio = SimpleNamespace(audio=out, sample_rate=frame.audio.sample_rate,
                                          num_channels=1)
            self.q.put(WebSocketMessage("binary", reply.SerializeToString()))
        if self.close_after is not None and len(self.received) == self.close_after:
            self.q.put(WebSocketMessage("close", b""))

    def receive(self):
        with self.cond:
            self.waiting = self.q.empty()
            self.cond.notify_all()
        msg = self.q.get()
        with self.cond:
            self.waiting = False
        return msg

    def settle(self):
        """Wait until the reader has handled everything sent so far."""
        with self.cond:
            self.cond.wait_for(lambda: self.closed or (self.waiting and self.q.empty()),
                               timeout=0.5)

    def close(self):
        self.closed = True
        self.q.put(WebSocketMessage("close", b""))

    def abort(self):
        self.close()


def _use_pipecat(monkeypatch, fake_clock, mode, **kw):
    bot = _FakeBot(_Agent(mode), **kw)
    dialled = {}

    def connect(url, **kwargs):
        dialled.update(kwargs, url=url)
        return bot

    monkeypatch.setattr(_stacks, "_pipecat_pb2", _PB2)
    monkeypatch.setattr(_stacks, "_ws_connect", connect)
    fake_clock.settle = bot.settle
    return bot, dialled


def test_pipecat_target_parses(have_extras):
    t = _replay.parse_target("pipecat:ws://127.0.0.1:8765/ws?rate=8000&session=abc")
    assert t["kind"] == "pipecat" and t["rate"] == 8000
    assert t["url"] == "ws://127.0.0.1:8765/ws?session=abc"
    assert "abc" not in t["display"] and "rate=8000" in t["display"]
    assert _replay.parse_target("pipecat:ws://localhost:8765")["rate"] is None


@pytest.mark.parametrize("spec, match", [
    ("pipecat:http://127.0.0.1:8765", "ws:// or wss://"),
    ("pipecat:ws://127.0.0.1:8765?rate=fast", "rate="),
    ("pipecat:ws://127.0.0.1:8765?rate=4000", "rate="),
    ("pipecat:wss://bot.example.com", "--replay-allow-remote"),
])
def test_pipecat_target_refuses(have_extras, spec, match):
    with pytest.raises(ValueError, match=match):
        _replay.parse_target(spec)


def test_pipecat_replay_red_while_buggy_green_once_fixed(pinned, tmp_path, have_extras,
                                                         fake_clock, monkeypatch):
    bot, dialled = _use_pipecat(monkeypatch, fake_clock, "buggy")
    red = sdk.replay(pinned, "pipecat:ws://127.0.0.1:8765", out_dir=tmp_path / "red")
    c = red.results[0]
    assert red.passed is False and c.scorable is True and c.passed is False
    assert c.replay["target_kind"] == "pipecat" and c.replay["pace"] == "realtime"
    assert dialled["url"] == "ws://127.0.0.1:8765" and dialled["allow_remote"] is False
    assert len(bot.received) == 300 and set(bot.received) == {SR}

    _use_pipecat(monkeypatch, fake_clock, "fixed")
    green = sdk.replay(pinned, "pipecat:ws://127.0.0.1:8765", out_dir=tmp_path / "green")
    assert green.passed is True, green.results[0]
    assert green.results[0].replay["agent_audio_changed"] is True


def test_pipecat_bot_at_its_own_sample_rate(pinned, tmp_path, have_extras, fake_clock,
                                            monkeypatch):
    bot, _ = _use_pipecat(monkeypatch, fake_clock, "fixed")
    result = sdk.replay(pinned, "pipecat:ws://127.0.0.1:8765?rate=8000", out_dir=tmp_path)
    assert set(bot.received) == {8000}
    assert result.passed is True, result.results[0]
    assert result.results[0].replay["bot_sample_rate"] == 8000
    with wave.open(str(tmp_path / "barge-lk-001.wav"), "rb") as w:
        assert w.getframerate() == SR  # the recording stays at the contract's rate


@pytest.mark.parametrize("mode, kw, reason", [
    ("silent", {}, "the agent sent only silence"),
    ("mute", {}, "the agent sent no audio"),
    ("buggy", {"close_after": 40}, "closed the connection before the call ended"),
    ("buggy", {"garbage": True}, "ProtobufFrameSerializer"),
])
def test_pipecat_call_that_cannot_complete_is_red_not_scorable(
        pinned, tmp_path, have_extras, fake_clock, monkeypatch, mode, kw, reason):
    _use_pipecat(monkeypatch, fake_clock, mode, **kw)
    result = sdk.replay(pinned, "pipecat:ws://127.0.0.1:8765", out_dir=tmp_path)
    c = result.results[0]
    assert result.passed is False and c.passed is False and c.scorable is False
    assert reason in c.not_scorable_reason


def test_pipecat_bot_may_hang_up_once_the_caller_audio_is_out(
        pinned, tmp_path, have_extras, fake_clock, monkeypatch):
    _use_pipecat(monkeypatch, fake_clock, "fixed", close_after=300)
    result = sdk.replay(pinned, "pipecat:ws://127.0.0.1:8765", out_dir=tmp_path)
    assert result.passed is True, result.results[0]


def test_pipecat_connection_refused_is_red(pinned, tmp_path, have_extras, monkeypatch):
    monkeypatch.setattr(_stacks, "_pipecat_pb2", _PB2)
    with socket.socket() as s:  # a loopback port with nothing listening
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    result = sdk.replay(pinned, f"pipecat:ws://127.0.0.1:{port}", out_dir=tmp_path,
                        timeout=2)
    c = result.results[0]
    assert c.scorable is False and "could not connect to the Pipecat bot" in c.not_scorable_reason


def test_sdk_replay_validates_flags_before_running(pinned, tmp_path):
    with pytest.raises(ValueError, match="pace"):
        sdk.replay(pinned, f"cmd:{sys.executable}", pace="fast")
    with pytest.raises(ValueError, match="frame_ms"):
        sdk.replay(pinned, "ws://127.0.0.1:9/replay", frame_ms=25)
    with pytest.raises(ValueError, match="not a replay target"):
        sdk.replay(pinned, "sip:+15550100")


def test_real_pipecat_schema_round_trips_audio():
    pb2 = pytest.importorskip(_stacks.PIPECAT_PB2)
    pcm = struct.pack("<4h", 1, -2, 300, -32768)
    assert _stacks._decode_audio(pb2, _stacks._encode_audio(pb2, pcm, SR)) == (pcm, SR, 1)
