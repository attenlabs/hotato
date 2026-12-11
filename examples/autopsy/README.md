# Three bad calls, one failure each

Three rendered two-channel calls, one for each failure pattern `hotato check`
reports: an agent that does not stop when the caller barges in, dead air after
the caller finishes, and an agent that starts talking over the caller. Use them
to see what each incident looks like before you check a call of your own.

| File | What happens | `hotato check` reports |
|---|---|---|
| `audio/autopsy-01-barge-in-say-do.example.wav` | the caller takes the floor; the agent keeps talking | `BARGE-IN`, critical |
| `audio/autopsy-02-latency-dead-air.example.wav` | the caller finishes; the agent waits over five seconds | `DEAD AIR`, critical |
| `audio/autopsy-03-talk-over.example.wav` | the agent starts while the caller still has the floor | `TALK-OVER`, critical |

Each `.example.wav` is stereo (caller on channel 0, agent on channel 1); the
`.caller.wav` beside it is the caller channel alone. `scenarios/` holds the
script each call was rendered from. The audio is synthetic speech rendered by
`examples/render_examples.py` (seed `sha256(id)`, byte-identical on any
machine); see [`../speech/README.md`](../speech/README.md).

## Try it offline

The WAVs are committed, so you need a checkout of this repository. Run from an
empty working directory, with `EX` pointing at this folder:

```bash
EX=/path/to/hotato/examples/autopsy
hotato check "$EX/audio/autopsy-01-barge-in-say-do.example.wav"
hotato check "$EX/audio/autopsy-02-latency-dead-air.example.wav"
hotato check "$EX/audio/autopsy-03-talk-over.example.wav"
```

Each command prints one incident, writes a self-contained HTML report under
`hotato-output/`, and exits 0 (add `--fail-on critical` to exit 1 instead):

```
hotato check: autopsy-01-barge-in-say-do.example.wav  (12.0s, 2 channels, stereo)
  channels: caller = left (channel 0), agent = right (channel 1); the default; no voice platform documents the order, so check it once
  [CRITICAL] BARGE-IN       t=2.99s  overlap=1.80s  agent did not go silent within 3.0s
      the caller took the floor and the agent kept talking over them for 1.80 s without going quiet within 3.0 s
  1 incident: 1 critical, 0 warning
  report: hotato-output/autopsy-apx-8f8488837a95.html
  pin: apx-8f8488837a95  (incidents apx-8f8488837a95#1..#1)
```

```
hotato check: autopsy-02-latency-dead-air.example.wav  (14.0s, 2 channels, stereo)
  channels: caller = left (channel 0), agent = right (channel 1); the default; no voice platform documents the order, so check it once
  [CRITICAL] DEAD AIR       t=4.19s  gap=5.30s  next agent onset 9.49s
      the caller finished and waited 5.30 s of dead air before the agent responded
      atlas: VFA-2026-0006  https://hotato.dev/atlas/dead-air-after-caller/
  1 incident: 1 critical, 0 warning
  report: hotato-output/autopsy-apx-4111ee9922dd.html
  pin: apx-4111ee9922dd  (incidents apx-4111ee9922dd#1..#1)
```

```
hotato check: autopsy-03-talk-over.example.wav  (10.0s, 2 channels, stereo)
  channels: caller = left (channel 0), agent = right (channel 1); the default; no voice platform documents the order, so check it once
  [CRITICAL] TALK-OVER      t=2.79s  overlap=1.70s  caller kept talking 1.85s
      the agent started talking while the caller still had the floor, overlapping them for 1.70 s
      atlas: VFA-2026-0004  https://hotato.dev/atlas/agent-interrupts-caller/
  1 incident: 1 critical, 0 warning
  report: hotato-output/autopsy-apx-4e792b5c8d42.html
  pin: apx-4e792b5c8d42  (incidents apx-4e792b5c8d42#1..#1)
```

To turn one into a check you commit, pin the id it printed and gate CI on it:

```bash
hotato pin apx-8f8488837a95
hotato prove --contracts contracts
```

The full guide to `check` and `scan` is [`docs/AUTOPSY.md`](../../docs/AUTOPSY.md).
