"""A local replay agent gets extra time for its first answer, and only for that one."""

import sys

import pytest

from hotato import replay

AGENT = """
import sys, time
time.sleep(float(sys.argv[1]))
sys.stdout.buffer.write(sys.stdin.buffer.read(4)); sys.stdout.buffer.flush()
sys.stdin.buffer.read(4); time.sleep(60)
"""


def test_only_the_first_answer_may_be_slow():
    agent = replay._PipeAgent([sys.executable, "-c", AGENT, "1.5"], {}, 0.5, 60)
    try:
        assert agent.exchange(b"abcd") == b"abcd"
        with pytest.raises(replay.ReplayError, match="within 0.5 s"):
            agent.exchange(b"efgh")
    finally:
        agent.close()


def test_an_explicit_timeout_covers_the_first_answer_too():
    agent = replay._PipeAgent([sys.executable, "-c", AGENT, "30"], {}, 0.5)
    try:
        with pytest.raises(replay.ReplayError, match="within 0.5 s"):
            agent.exchange(b"abcd")
    finally:
        agent.close()


@pytest.mark.parametrize("given, first, later", [(None, 60.0, 10.0), (10.0, 10.0, 10.0), (3.0, 3.0, 3.0)])
def test_a_stated_timeout_is_never_extended(tmp_path, monkeypatch, given, first, later):
    """Stating the default value, 10, is still a stated limit."""
    import wave
    seen = []

    class Agent:
        def __init__(self, argv, env, timeout, start_timeout=None):
            seen.append((start_timeout, timeout))
            raise replay.ReplayError("stop here")

    monkeypatch.setattr(replay, "_PipeAgent", Agent)
    call = tmp_path / "call.wav"
    with wave.open(str(call), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(bytes(4 * 1600))
    with pytest.raises(replay.ReplayError, match="stop here"):
        replay.replay_call(str(call), replay.parse_target("cmd:" + replay._quote_path(sys.executable)),
                           out_wav=str(tmp_path / "out.wav"),
                           contract_id="c", expect="yield", timeout=given)
    assert seen == [(first, later)]
