# Voiced example clips

Every clip listed under "Clips it writes" is two-voice synthetic speech: a
caller and a voice agent saying lines that fit the scenario. This folder holds
what they are made from. Recorded calls are not made here and hold real voices:
`corpus/real/`, `corpus/vapi-defaults/`, and the `fd-02` call packaged for
`hotato check --demo`.

| File | What it is |
|---|---|
| `lines.json` | The spoken lines, one per segment of each scenario's `reference_render` timing |
| `stems/<scenario id>/<channel><k>.wav` | Line `k` of that channel, spoken and fitted to its segment (mono, 16-bit, the scenario's sample rate) |
| `voice_clips.py` | Speaks the lines into stems (`--synth`), then places the stems into every clip |

## Clips it writes

- `examples/audio/`, `examples/funnel-demo/audio/`, `examples/full-duplex/audio/`,
  `examples/autopsy/audio/`: `<id>.example.wav` (stereo) and `<id>.caller.wav` (mono)
- `src/hotato/data/audio/`: the 8-scenario bundled battery
- `src/hotato/data/demo/failing/audio/fd-01-missed-interruption.example.wav` (copy of the funnel-demo clip)
- `corpus/examples/sample-contribution.example.wav` (the 01-hard-interruption lines on its own timing)

Channel 0 is the caller, channel 1 the agent. File names, sample rates, channel
layout and durations are the same as the earlier shaped-noise renders. The
recorded-call fixtures (`corpus/real/`, `corpus/vapi-defaults/`) and the DTMF
tones are not touched.

## Regenerate

    python examples/speech/voice_clips.py --synth   # speak lines.json, then place
    python examples/speech/voice_clips.py           # place the committed stems only

Placement is stdlib-only and byte-deterministic: it is the same `build_scenario`
in `examples/render_examples.py` that the tests and CI run. Each stem starts on
its segment start and is cut at its segment end; each channel is then normalised
and given the same seeded noise floor as before. Speaking (`--synth`) is not
bit-reproducible across runs or machines, which is why the stems are committed.

Fitting, applied by `--synth`:

- edge silence is trimmed, so speech starts on the segment start;
- pauses inside a line are shortened to 80 ms, so a line reads as one turn (in a
  scenario marked `continuous`, removed, so each segment is one unbroken run);
- a `fill` line is re-spoken at a Kokoro speed (0.8 to 1.35, up to 2.2 for one-
  or two-word lines such as "Mhm.") that brings it near the segment length, and
  the remainder is resampled by at most 12%; anything still left fades out;
- a `cut` line is longer than its segment and stops there with a 5 ms fade:
  that speaker is interrupted or stops mid-sentence at that moment.

## Provenance

| | |
|---|---|
| Engine | Kokoro-82M (`hexgrad/Kokoro-82M`), Python package `kokoro` 0.9.4 with `misaki` 0.9.4 (English G2P), CPU |
| Agent voice | `af_heart` (American English, female) |
| Caller voice | `am_michael` (American English, male) |
| Licence | Kokoro-82M weights and voices: Apache-2.0. The generated audio carries no extra terms and is released with this repository under MIT |
| Post-processing | numpy / scipy: trim, pause shortening, resampling to 16 kHz (8 kHz for `05-telephony-8khz`, then a 300 to 3400 Hz telephone band-pass), levelling to -14 dBFS active RMS with a soft limiter (peaks at most 0.95) |

These clips are synthetic speech (text-to-speech), not recorded calls. Every
scenario that carries a `source_type` still says `synthetic`.
