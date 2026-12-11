# Overlap, then yield: a pass and a fail

Two calls in which both voices are live at once: the caller barges in at 2.0 s
while the agent is still speaking. Both carry the same label (yield within
1.00 s, talk-over at most 1.00 s). They differ only in what the agent does
next.

| Scenario | What the agent does (measured) | Verdict |
|---|---|---|
| `fdx-01-barge-in-clean-yield` | stops 0.60 s after the caller takes the floor | PASS |
| `fdx-02-barge-in-talk-over` | talks over the caller for 2.60 s, then stops | FAIL, slow yield |

The passing call still has measured overlap: overlap itself is not the
failure, holding the floor through it is. `scenarios/` holds the labels;
`audio/` holds each call as a stereo `.example.wav` (caller on channel 0, agent
on channel 1) and the caller channel alone as `.caller.wav`. The audio is
synthetic speech rendered by `examples/render_examples.py`; the full write-up
is [`docs/FULL-DUPLEX.md`](../../docs/FULL-DUPLEX.md).

## Try it offline

The WAVs are committed, so you need a checkout of this repository. Run from an
empty working directory, with `EX` pointing at this folder:

```bash
EX=/path/to/hotato/examples/full-duplex
hotato check "$EX/audio/fdx-01-barge-in-clean-yield.example.wav" \
    --onset 2.0 --expect yield --max-time-to-yield 1.0 --max-talk-over 1.0   # exit 0
hotato check "$EX/audio/fdx-02-barge-in-talk-over.example.wav" \
    --onset 2.0 --expect yield --max-time-to-yield 1.0 --max-talk-over 1.0   # exit 1
```

```
hotato [single] stack=generic offline=True
  1/1 events pass  (failed=0)
  [PASS] fdx-01-barge-in-clean-yield.example.wav: did_yield=True seconds_to_yield=0.60s talk_over=0.60s
  exit_code=0
```

```
hotato [single] stack=generic offline=True
  0/1 events pass  (failed=1)
  [FAIL] fdx-02-barge-in-talk-over.example.wav: did_yield=True seconds_to_yield=2.60s talk_over=2.60s
         fix[config]: Slow yield: the agent stopped, but too late
            knob: end-of-turn delay (endpointing) / voice detection (VAD) minimum silence duration
            move: lower the minimum silence and hangover (the extra wait before speech counts as over) so the agent goes quiet sooner after the caller takes the floor
  exit_code=1
```

Scoring one moment with `--onset` prints to the terminal and writes no file.
`tests/test_examples_full_duplex.py` pins both verdicts and renders the pair
twice to prove the audio is byte-identical.
