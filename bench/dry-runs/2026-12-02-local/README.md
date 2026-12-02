# Local dry run, 2 December 2026

This is a local dry run of the runner, NOT the benchmark result.

- Services: faster-whisper base.en (STT), qwen2.5:3b on Ollama (LLM), Kokoro-82M (TTS), all on one busy workstation CPU/GPU.
- 3 calls per scenario per stack (the daily run makes 5), LiveKit Agents 1.9.0 and Pipecat 1.17.0 at their defaults.
- Response gaps are dominated by the local TTS speed; one Pipecat call ran up to 0.95 s behind real time.
- Written before the pass rate counted unscorable calls as failures and before the `complete` flag, so these files predate schema fields added since.

The benchmark's published results come only from the daily cloud run (`profile: google`), on the `bench-data` branch.
