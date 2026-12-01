# Pipecat starter with hotato

A minimal Pipecat repo with hotato's turn-taking checks wired in:
the output of `hotato init --stack pipecat --ci github --agents`, committed.

```bash
pip install hotato pytest
pytest -q tests/test_hotato_turn_taking.py   # offline, no API key
```

Until a session is recorded the test checks the sample call bundled with hotato.
`bot.py` puts `hotato.integrations.pipecat.recorder` in the pipeline; it writes each
session as a two-channel WAV under `recordings/`, where the same test picks it up.
Limits: `hotato.checks.json`. CI: `.github/workflows/hotato.yml`. Coding agents: `AGENTS.md`.
