"""A second talk-over after a stop fails a live replay on every target.

The caller talks from 1.0 s to 4.0 s. Three agents stop as soon as they hear
them: one stays silent, one talks over the same turn again for 1.8 s, one
answers once the caller has finished. The vendors and SDKs are the stand-ins
of the other replay tests, on 127.0.0.1 or in-process. For livekit the whole
driver is one, for pipecat the socket and the schema: the real ones are not
tested here.
"""

from __future__ import annotations

import json
import re
import wave

import pytest

from hotato import cli
from hotato import replay_stacks as _stacks

from .test_contract_replay import _BridgeServer
from .test_replay_elevenlabs import AGENT, el_env  # noqa: F401 (fixture)
from .test_replay_stacks import (
    _PB2,
    _Agent,
    _FakeBot,
    _FakeLiveKitDriver,
    _write_stereo,
    fake_clock,  # noqa: F401 (fixture)
    have_extras,  # noqa: F401 (fixture)
)
from .test_replay_vapi import ASSISTANT, FakeVapi, _tone, vapi_env  # noqa: F401 (fixture)

# The 20 ms caller frames in which each agent talks again after it has stopped.
AFTER = {
    "stops": range(0),
    "talks_over_again": range(90, 180),  # 1.8 s to 3.6 s, the caller still talking
    "answers": range(225, 285),          # 4.5 s to 5.7 s, the caller done
}


def _talks(after):
    return lambda k, yielded: FakeVapi.talks(k, yielded) or k in after


class _Turns(_Agent):
    """The in-process agent of the stack tests, with the same timetable."""

    def __init__(self, after):
        super().__init__("fixed")
        self.talks = _talks(after)
        self.k = 0

    def step(self, frame, rate):
        super().step(frame, rate)  # sets self.yielded once it hears the caller
        k, self.k = self.k, self.k + 1
        n = len(frame) // 2
        return _tone(k * n, n) if self.talks(k, self.yielded) else bytes(n * 2)


def _agent_talks_after(folder, sec):
    """Does the agent's side of the one new recording hold sound after ``sec``?"""
    (path,) = folder.rglob("*.wav")
    with wave.open(str(path)) as w:
        assert (w.getnchannels(), w.getsampwidth()) == (2, 2)
        w.readframes(int(sec * w.getframerate()))
        rest = w.readframes(w.getnframes())
    return any(rest[2::4]) or any(rest[3::4])


@pytest.fixture(scope="module")
def pinned(tmp_path_factory):
    d = tmp_path_factory.mktemp("pinned-resumed")
    wav = _write_stereo(d / "incident.wav", [(1.0, 4.0)], [(0.2, 4.5)])
    out = d / "contracts"
    assert cli.main(["contract", "create", "--stereo", wav, "--id", "resumed-001",
                     "--onset", "1.0", "--expect", "yield", "--out", str(out)]) == 0
    return out


@pytest.fixture(params=["ws", "vapi", "elevenlabs", "livekit", "pipecat"])
def target(request, monkeypatch):
    """``agent name -> --replay-agent value`` for one kind of target."""
    kind = request.param
    servers = []
    if kind == "vapi":
        start = request.getfixturevalue("vapi_env")
    elif kind == "elevenlabs":
        start = request.getfixturevalue("el_env")
    elif kind != "ws":
        request.getfixturevalue("have_extras")
        clock = request.getfixturevalue("fake_clock")

    def make(name):
        after = AFTER[name]
        if kind in ("vapi", "elevenlabs"):
            start("fixed").talks = _talks(after)
            return f"vapi:{ASSISTANT}" if kind == "vapi" else f"elevenlabs:{AGENT}"
        if kind == "ws":
            servers.append(_BridgeServer(None, _Turns(after)))
            return f"ws://127.0.0.1:{servers[-1].port}/replay"
        if kind == "livekit":
            driver = _FakeLiveKitDriver(_Turns(after), clock)
            monkeypatch.setattr(_stacks, "_driver_factory", lambda: driver)
            return "livekit:ws://127.0.0.1:7880"
        bot = _FakeBot(_Turns(after))
        monkeypatch.setattr(_stacks, "_pipecat_pb2", _PB2)
        monkeypatch.setattr(_stacks, "_ws_connect", lambda url, **kw: bot)
        clock.settle = bot.settle
        return "pipecat:ws://127.0.0.1:8765"

    yield make
    for server in servers:
        server.close()


@pytest.mark.parametrize("agent", list(AFTER))
@pytest.mark.parametrize("command", ["prove", "verify"])
def test_only_talking_over_the_caller_again_fails(pinned, target, agent, command, tmp_path,
                                                  capsys):
    spec = target(agent)
    capsys.readouterr()
    out = str(tmp_path / "out")
    if command == "prove":
        rc = cli.main(["prove", "--contracts", str(pinned), "--replay-agent", spec,
                       "--replay-out", out, "--out", str(tmp_path / "proof"),
                       "--format", "json"])
    else:
        rc = cli.main(["contract", "verify", str(pinned), "--replay", "--agent", spec,
                       "--replay-out", out])
    said = capsys.readouterr().out
    failed = agent == "talks_over_again"
    assert rc == (1 if failed else 0), said
    again = re.search(r"talked over the caller again for (\d\.\d+)\s?s", said)
    assert bool(again) is failed, said
    if failed:  # 1.8 s; a slow machine hears a little less or more, never past the caller's end
        assert 1.4 < float(again.group(1)) < 2.2
    assert _agent_talks_after(tmp_path / "out", 4.5) is (agent == "answers")
    if command == "prove":
        lane = json.loads(said)["lanes"][0]
        assert lane["verdict"] == ("fail" if failed else "pass")
        assert lane["measurement"]["did_yield"]
