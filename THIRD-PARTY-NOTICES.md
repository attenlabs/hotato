# Third-party notices

hotato is MIT licensed (see `LICENSE`). This file lists the third-party code,
models, data and tools hotato uses, how each reaches your machine, its licence,
and what that licence asks of you. Licences were read from each project's own
licence file on 8 Dec 2026. The source for each is linked below.

A plain `pip install hotato` installs no third-party package. Everything below
except the bundled Silero VAD weights arrives only when you choose an extra, a
download or an external tool.

How a component reaches you:

- **Bundled**: shipped inside the hotato wheel.
- **Extra**: installed by pip when you ask for that extra (`pip install 'hotato[EXTRA]'`). hotato does not ship its code.
- **Download**: fetched on first use, on your command, into a local cache. Never bundled.
- **External tool**: a program you install yourself. hotato starts it as a separate process and never links it.

## Bundled

| Component | Licence | Used for | Notes |
|---|---|---|---|
| Silero VAD (the bundled voice-activity model file) | MIT ([silero-vad](https://github.com/snakers4/silero-vad/blob/master/LICENSE)) | `--backend neural` cross-check (`[neural]`) | Shipped unmodified. Attribution in `NOTICE` and the notice file next to the model. |
| Red-team probe wording (`hotato redteam`) | MIT for the PyRIT families, Apache-2.0 for the garak families | The caller turns in `src/hotato/redteam/probes.py` | Adapted and rewritten from garak and PyRIT probe families. Attribution in `NOTICE`; licence texts in `LICENSES/garak-Apache-2.0.txt` and `LICENSES/PyRIT-MIT.txt`. |

## Simulated callers: voices, ears and noise

| Component | How | Licence | Notes |
|---|---|---|---|
| `kokoro` (Kokoro TTS library) | Extra: `kokoro`, `sim`, `all` | Apache-2.0 ([LICENSE](https://github.com/hexgrad/kokoro/blob/main/LICENSE)) | Python 3.10 to 3.12 only. |
| Kokoro-82M voice weights (`hexgrad/Kokoro-82M`) | Download, on the first `--tts kokoro` run | Apache-2.0 (the [model card](https://huggingface.co/hexgrad/Kokoro-82M)) | The model card names CC BY training audio (Koniwa, CC BY 3.0; SIWIS, CC BY 4.0). The weights themselves are Apache-2.0. |
| `misaki` (Kokoro's phonemizer) | Extra, pulled in by `kokoro` as `misaki[en]` | Apache-2.0 ([LICENSE](https://github.com/hexgrad/misaki/blob/main/LICENSE)) | |
| `phonemizer-fork` | Extra, pulled in by `misaki[en]` | **GPL-3.0-or-later** ([LICENSE](https://github.com/bootphon/phonemizer/blob/master/LICENSE)) | See "GPL components" below. |
| `espeakng-loader`, with the espeak-ng library and data inside its wheel | Extra, pulled in by `misaki[en]` | Loader: MIT ([LICENSE](https://github.com/thewh1teagle/espeakng-loader/blob/main/LICENSE)). espeak-ng: **GPL-3.0-or-later** ([COPYING](https://github.com/espeak-ng/espeak-ng/blob/master/COPYING)) | The wheel ships the espeak-ng shared library (about 10 MB). See "GPL components" below. |
| `faster-whisper` | Extra: `sim`, `transcribe`, `all` | MIT ([LICENSE](https://github.com/SYSTRAN/faster-whisper/blob/master/LICENSE)) | Pulls in `av` (PyAV, BSD-3-Clause; its wheels include FFmpeg libraries under their own licences). |
| Whisper model weights (`Systran/faster-whisper-*`) | Download, on first use of a model size | MIT (the [model card](https://huggingface.co/Systran/faster-whisper-small)) | |
| `pipecat-ai` | Extra: `sim`, `pipecat`, `all` | BSD-2-Clause ([LICENSE](https://github.com/pipecat-ai/pipecat/blob/main/LICENSE)) | |
| `audiomentations` | Extra: `augment`, `sim`, `all` | MIT ([LICENSE](https://github.com/iver56/audiomentations/blob/main/LICENSE)) | |
| MUSAN noise corpus | Download, by `corpus/noise/fetch_musan.py`, only when you run it | CC BY 4.0 ([OpenSLR 17](https://www.openslr.org/17/)) | Never bundled. CC BY 4.0 asks for attribution: a run that mixes MUSAN noise writes the MUSAN credit into its output record. |
| `numpy` | Extra: `neural`, `augment`, `sim`, `diarize`, `all` | BSD-3-Clause and others (PyPI metadata) | |

## Judges, PII and transcripts

| Component | How | Licence | Notes |
|---|---|---|---|
| `presidio-analyzer`, `presidio-anonymizer` | Extra: `redact`, `all` | MIT ([LICENSE](https://github.com/microsoft/presidio/blob/main/LICENSE)) | Presidio's default English pipeline uses the spaCy model `en_core_web_lg` (MIT, [model card](https://huggingface.co/spacy/en_core_web_lg)); Presidio downloads it on first use if it is not installed. `spacy` itself is MIT. |
| The local judge model | Your own local server (Ollama or llama.cpp) and the model you pull into it | The model's own licence | hotato ships no judge model and calls no paid API. Check the licence of the model you choose. |

## Load tests and phone calls

| Component | How | Licence | Notes |
|---|---|---|---|
| `aiortc` | Extra: `load`, `all` | BSD-3-Clause ([LICENSE](https://github.com/aiortc/aiortc/blob/main/LICENSE)) | Pulls in `av` (see above). |
| SIPp | External tool, started as a separate process | **GPL-2.0-or-later** ([LICENSE.txt](https://github.com/SIPp/sipp/blob/master/LICENSE.txt)); `send_packets.c/.h` BSD-style | Never bundled or linked. You install it yourself. |

## Console, team server and sign-in

| Component | How | Licence |
|---|---|---|
| `fastapi` | Extra: `ui`, `cloud`, `all` | MIT |
| `uvicorn` | Extra: `ui`, `cloud`, `all` | BSD-3-Clause |
| `jinja2` | Extra: `ui`, `cloud`, `all` | BSD-3-Clause |
| `sqlalchemy` | Extra: `ui`, `cloud`, `all` | MIT |
| `argon2-cffi` | Extra: `ui`, `cloud`, `all` | MIT |
| `cryptography` | Extra: `ui`, `cloud`, `sign`, `all` | Apache-2.0 OR BSD-3-Clause |
| `python-multipart` | Extra: `ui`, `cloud`, `all` | Apache-2.0 |
| `httpx` | Extra: `ui`, `cloud`, `all` | BSD-3-Clause |
| `psycopg` | Extra: `cloud`, `all` | LGPL-3.0, used unmodified as a separate library |
| `joserfc` | Extra: `sso`, `all` | BSD-3-Clause |
| `dnspython` | Extra: `sso`, `saml`, `all` | ISC |
| `python3-saml` | Extra: `saml`, `all` | MIT |

## Capture, traces and diarization

| Component | How | Licence | Notes |
|---|---|---|---|
| `livekit`, `livekit-agents` | Extra: `livekit`, `all` | Apache-2.0 | |
| `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http` | Extra: `otel`, `all` | Apache-2.0 | |
| `onnxruntime` | Extra: `neural`, `all` | MIT | |
| `pyannote.audio` | Extra: `diarize`, `all` | MIT | Its pretrained pipelines are gated on Hugging Face. Several are CC BY 4.0 (see `docs/DIARIZE.md`). |
| `torch`, `torchaudio` | Extra: `diarize`, `diarize-sortformer`, `all` | BSD-style (PyTorch), BSD-2-Clause (torchaudio) | |
| `nemo-toolkit` | Extra: `diarize-sortformer` | Apache-2.0 | Sortformer streaming v2 weights are CC BY 4.0. The v1 offline weights are CC BY-NC, and hotato never uses them. |
| `pyannoteai-sdk` | Extra: `diarize-hosted` | MIT (the licence file in its wheel) | Sends audio to pyannoteAI's hosted service, and only with `--egress-opt-in`. |

## GPL components

`pip install 'hotato[kokoro]'`, `'hotato[sim]'` and `'hotato[all]'` install
Kokoro. On Python 3.10 to 3.12, Kokoro pulls in `phonemizer-fork` and the
espeak-ng library, both GPL-3.0-or-later. hotato does not include or
redistribute them; pip fetches them from PyPI onto your machine. hotato's own
code stays MIT, and nothing changes for running hotato on your machine or in
your CI.

If you redistribute an environment that includes them, such as a container
image or a frozen app built with one of those extras, that distribution has to
meet GPL-3.0 for those components, including offering their source. The
default caller voice (`tone`) and Piper need neither.

SIPp (GPL-2.0-or-later) is an external program. hotato starts it as a separate
process and never links or ships it.
