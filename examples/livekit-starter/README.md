# LiveKit starter with hotato

A minimal LiveKit Agents repo with hotato's turn-taking checks wired in:
the output of `hotato init --stack livekit --ci github --agents`, committed.

```bash
pip install hotato pytest
pytest -q tests/test_hotato_turn_taking.py   # offline, no API key
```

Until a session is recorded the test checks the sample call bundled with hotato.
`await assert_turn_taking(session)` from `hotato.integrations.livekit` keeps each
session under `hotato-output/`, where the same test picks it up.
Limits: `hotato.checks.json`. CI: `.github/workflows/hotato.yml`. Coding agents: `AGENTS.md`.
