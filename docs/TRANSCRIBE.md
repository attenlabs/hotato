# Read a transcript next to the score: `hotato.run_single(..., transcribe=True)`

Hotato's gold reference is a deterministic **energy VAD**: `did_yield`,
`talk_over_sec`, and `seconds_to_yield` come from frame energy alone.
The opt-in `[transcribe]`
extra runs an off-the-shelf speech-to-text model over the same recording
and returns plain text with per-segment timestamps -- so a reader, human or
agent, sees WHAT was said next to WHEN the timing engine says it was said.

That is the entire feature: a transcript is attached as **context** beside
the score, computed strictly after scoring is final, and never feeds back
into it. It is reached from Python, through `hotato.run_single`.

## What stays unchanged

- **The timing score stays grounded in the audio.** `did_yield` /
  `talk_over_sec` / `seconds_to_yield` / every other field computes
  identically with or without `transcribe=True`; adding it produces
  byte-identical timing numbers, pinned by a test
  (`tests/test_transcribe.py`).
- **Plain text, not a quality judgment.** Attaching a transcript does not
  score it. If you have reference text, compare it with the saved JSON using
  [`hotato judge accuracy`](JUDGE.md#transcript-accuracy-wer-and-cer) to
  measure word and character error rates separately.
- **Timestamps only, no speaker attribution.** No caller/agent labels --
  anonymous speaker separation lives in the separate
  [`docs/DIARIZE.md`](DIARIZE.md) extra.

## Quickstart

```bash
# Install the opt-in extra (local, offline; no gated token, unlike [diarize]):
pip install 'hotato[transcribe]'
```

```python
import hotato

# Score a call and attach a transcript next to the verdict:
env = hotato.run_single(stereo="call.wav", transcribe=True)
print(env["transcript"]["text"])
```

With the extra absent, `transcribe=True` fails loud: it raises
`BackendUnavailable` naming `pip install 'hotato[transcribe]'`, never a
silent skip.

## Usage

```python
# base.en, device auto-detected:
env = hotato.run_single(stereo="call.wav", transcribe=True)

# pick a model + device:
env = hotato.run_single(stereo="call.wav", transcribe=True,
                        transcribe_model="small.en", transcribe_device="cpu")
```

`transcribe=True` needs a **single** audio file: a two-channel recording
(`stereo=`), or a mono file scored through the diarize front-end
(`mono=` with `diarize=True`; it transcribes the same mono file the
diarizer separated). Two separate `caller=`/`agent=` files raise a clean
`ValueError`, rather than guessing which channel to transcribe or silently
dropping one.

## Models and device

- Default model: `base.en` (English-only, the fastest useful size).
  Override with `transcribe_model=NAME` -- any name or local path
  `faster-whisper`/CTranslate2 accepts.
- Default device: `auto` -- `cuda` if CTranslate2 reports a CUDA device,
  else `cpu`. `compute_type` defaults to `float16` on GPU and `int8` on CPU
  (CTranslate2's documented fast defaults per device, not an accuracy
  claim); both overridable in `hotato.transcribe.transcribe()`.
- Every choice used is stamped in the output (`transcript.model` /
  `.device` / `.compute_type` / `.language`), so a report is reproducible.

## Backend and extra

- **`[transcribe]`**
  - Brings in: `faster-whisper` (a CTranslate2 re-implementation of
    OpenAI's Whisper).
  - Where it runs: local, CPU-viable, GPU-optional, fully offline once the
    model is cached.

```toml
transcribe = ["faster-whisper>=1.0"]
```

This extra keeps the core's Python floor at `>=3.9` (unlike `[diarize]`),
since `faster-whisper`/CTranslate2 support that range -- no model card to
accept, either.

### Model licenses (log per FTO note)

Using an off-the-shelf ASR model is integration, orthogonal to any Hotato
IP claim; licenses are logged here:

- `faster-whisper` -- **MIT** (code)
- `CTranslate2` -- **MIT** (the inference runtime `faster-whisper` runs on)
- Whisper model weights -- **MIT** (OpenAI)

## The invariant: context beside the score, grounded in the audio

A transcript is computed strictly **after** the score is final, over the
same audio the score already used, and attached on a new top-level key of
the envelope -- nothing already there is read or rewritten:

- `events`, `verdict`, `measurements`, and `signals` are the exact same
  values with or without `transcribe=True`.
- The energy VAD's frame-level activity stays the ground truth for timing.
  A transcript word boundary is a separate thing -- ASR timestamps are a
  model estimate, read alongside it, never substituted in.
- A missing/broken `[transcribe]` extra raises a clean, actionable error --
  exactly like the `[neural]` and `[diarize]` seams: never a bare
  `ImportError`, a silent skip, or a fallback to a different backend.
- `hotato.transcribe` and the vendored `_engine` import nothing from each
  other, keeping the transcript path fully separate from the scorer.

## JSON shape (agents)

A `transcribe=True` run is the same envelope as any single run, plus one
additive top-level `transcript` block. `events[0].verdict` is identical to
a run without it:

```json
{
  "mode": "single",
  "events": [{
    "verdict": {
      "did_yield": true,
      "seconds_to_yield": 0.42,
      "talk_over_sec": 0.18,
      "reasons": []
    }
  }],
  "transcript": {
    "text": "I need to check on my refund -- hold on, let me pull that up for you.",
    "segments": [
      {"start": 0.10, "end": 2.30, "text": "I need to check on my refund"},
      {"start": 2.60, "end": 4.95, "text": "hold on, let me pull that up for you."}
    ],
    "model": "base.en",
    "device": "cpu",
    "compute_type": "int8",
    "language": "en"
  }
}
```

Branch on the presence of `transcript`: present only when `transcribe=True`
was passed, additive only -- the meaning of everything under `events` stays
the same. On the diarized-mono path, `transcript` still attaches even when
the diarization confidence gate refuses or downgrades the verdict: ASR runs
independent of diarization.

## Egress

Fully local at inference time: once the named model is cached, transcribing
opens no socket. A model that is not cached stops the run with the line
`hotato models pull whisper:SIZE`; hotato does not download weights on its
own unless you set `HOTATO_ALLOW_MODEL_DOWNLOAD=1`. See [`docs/EGRESS.md`](EGRESS.md)
for the full per-command network table.
