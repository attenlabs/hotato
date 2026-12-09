# Local models: set up, check, pull

Some hotato commands use a language model or downloaded weights. A command
that needs a language model calls a local model server; Kokoro voices and
Whisper transcription use weights downloaded once. Everything runs on your
machine, and hotato calls no paid API.

## 1. Check what is ready

```bash
hotato doctor                 # everything, nothing binding
hotato doctor --for judge     # exit 1 if judge cannot run here, with the fix
hotato doctor --format json   # the same as JSON (schema hotato.doctor.v1)
```

`doctor` checks the Python version, where the results store lives, which
local model server answers and which model it uses, the extra each command
needs, the external tools some runs start (`piper`, `sipp`, `ffmpeg`), and
which Kokoro and Whisper weights are already cached. It reads and writes
nothing.

Each line is `ok`, `-` (not set up, not needed for what you asked) or
`MISSING` (needed for a `--for` command). A missing line prints the command
that fixes it. Exit codes: 0 ready, 1 something a `--for` command needs is
missing, 2 refuse (for example `--for` names no command).

## 2. Start a local model server

hotato talks to any server with the OpenAI-compatible chat API. With nothing
configured it tries Ollama on port 11434, then llama.cpp on port 8080.

```bash
ollama serve                       # Ollama (MIT)
hotato models pull qwen2.5:7b      # the same as `ollama pull qwen2.5:7b`
```

or

```bash
llama-server -m MODEL.gguf --port 8080   # llama.cpp (MIT): it serves the one file you give it
```

Point hotato elsewhere with `HOTATO_LLM_URL` (the server's `/v1` URL) and
`HOTATO_LLM_MODEL`, or the same keys in `~/.hotato/llm.json`. hotato refuses
a server off your machine or local network unless you set
`HOTATO_LLM_ALLOW_REMOTE=1`. When no server answers, a command that needs one
exits 2 with one line saying how to start it.

## 3. Pull weights before you go offline

```bash
hotato models pull kokoro          # Kokoro-82M voices (needs hotato[sim] or hotato[kokoro])
hotato models pull whisper:small   # Whisper: tiny, base, small, medium, large-v3
hotato models list                 # what the server has and what is cached
```

Kokoro and Whisper weights go into the Hugging Face cache (`HF_HUB_CACHE`,
else `HF_HOME/hub`, else `~/.cache/huggingface/hub`). After a pull, set
`HF_HUB_OFFLINE=1` and the runs need no network. A pull downloads only when
you run it. `docs/EGRESS.md` lists every outbound path.

