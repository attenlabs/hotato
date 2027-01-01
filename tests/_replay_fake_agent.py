"""A fake voice agent speaking hotato.replay.v1 on stdin/stdout, for the
replay tests (docs/REPLAY.md).

It "talks" (a 330 Hz tone) from 0.3 s to 5.5 s of the call. ``--buggy`` keeps
talking whatever the caller does (the pinned bug: it talks over the caller).
``--fixed`` stops talking once it has heard 60 ms of caller speech (it yields).
``--late`` yields only after 1.6 s of caller speech (a very late yield).
``--silent`` never speaks at all (the replayed call is not scorable).
``--double`` yields like ``--fixed``, but answers the first frame twice and the
last one not at all, so the number of bytes is right.
It only ever sees caller audio up to the current frame.
"""

import array
import math
import os
import sys


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "--buggy"
    rate = int(os.environ["HOTATO_REPLAY_SAMPLE_RATE"])
    frame_bytes = int(os.environ["HOTATO_REPLAY_FRAME_BYTES"])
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
        heard_frames = heard_frames + 1 if rms > 1000 else 0
        if mode in ("--fixed", "--double") and heard_frames >= 3:
            yielded = True
        if mode == "--late" and heard_frames >= 80:
            yielded = True
        if mode == "--silent":
            yielded = True
        out = array.array("h", bytes(frame_bytes))
        if not yielded:
            for i in range(n):
                t = (t0 + i) / rate
                if 0.3 <= t < 5.5:
                    out[i] = int(0.35 * 32767 * math.sin(2 * math.pi * 330.0 * (t0 + i) / rate))
        t0 += n
        if mode == "--die-early":
            # Close before acknowledging frame one: the next write must fail.
            os.close(0)
        answers = 1
        if mode == "--double":
            answers = {1: 2, int(os.environ["HOTATO_REPLAY_FRAMES"]): 0}.get(t0 // n, 1)
        stdout.write(out.tobytes() * answers)
        stdout.flush()
        if mode == "--die-early":
            sys.stderr.write("fake agent died early\n")
            return 1
        if mode == "--crash" and t0 > rate:
            sys.stderr.write("fake agent crashed\n")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
