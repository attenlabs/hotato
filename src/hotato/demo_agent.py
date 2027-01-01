"""A tiny stand-in voice agent for trying replay without your own agent.

Run it as the replay target of a pinned contract::

    hotato prove --contracts contracts \\
        --replay-agent 'cmd:python -m hotato.demo_agent --fixed'

It speaks ``hotato.replay.v1`` on stdin and stdout (docs/REPLAY.md): for every
caller frame it reads, it writes one frame of agent audio back. It "talks" (a
330 Hz tone) from 0.3 s to 5.5 s of the call.

``--buggy`` (the default) keeps talking whatever the caller does, so the
pinned talk-over still fails. ``--fixed`` stops talking once it has heard 60 ms
of caller speech, so the same contract passes. It only ever hears caller audio
up to the current frame. It is a stand-in, not your agent: put your own
agent's command in its place for your own check. Standard library only.
"""

from __future__ import annotations

import array
import math
import os
import shlex
import sys

__all__ = ["demo_replay_target", "main"]

_TALK_START_SEC = 0.3
_TALK_END_SEC = 5.5
_CALLER_RMS_FLOOR = 1000
_YIELD_AFTER_FRAMES = 3  # three 20 ms frames of caller speech: 60 ms


def demo_replay_target(mode: str = "--fixed") -> str:
    """The exact ``--replay-agent`` value that runs this agent with the
    interpreter that is running hotato now."""
    from .replay import _quote_path

    return f"cmd:{_quote_path(sys.executable)} -m hotato.demo_agent {shlex.quote(mode)}"


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    mode = args[0] if args else "--buggy"
    if mode not in ("--buggy", "--fixed"):
        sys.stderr.write("usage: python -m hotato.demo_agent [--buggy|--fixed]\n")
        return 2
    try:
        rate = int(os.environ["HOTATO_REPLAY_SAMPLE_RATE"])
        frame_bytes = int(os.environ["HOTATO_REPLAY_FRAME_BYTES"])
    except KeyError:
        sys.stderr.write(
            "hotato.demo_agent is a replay target: run it through "
            "hotato prove --replay-agent (docs/REPLAY.md).\n")
        return 2
    n = frame_bytes // 2
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    heard_frames = 0
    yielded = False
    t0 = 0
    while True:
        frame = stdin.read(frame_bytes)
        if not frame:
            break
        if len(frame) < frame_bytes:
            return 3
        caller = array.array("h", frame)
        rms = math.sqrt(sum(x * x for x in caller) / n)
        heard_frames = heard_frames + 1 if rms > _CALLER_RMS_FLOOR else 0
        if mode == "--fixed" and heard_frames >= _YIELD_AFTER_FRAMES:
            yielded = True
        out = array.array("h", bytes(frame_bytes))
        if not yielded:
            for i in range(n):
                t = (t0 + i) / rate
                if _TALK_START_SEC <= t < _TALK_END_SEC:
                    out[i] = int(0.35 * 32767 * math.sin(2 * math.pi * 330.0 * (t0 + i) / rate))
        t0 += n
        stdout.write(out.tobytes())
        stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
