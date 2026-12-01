# AGENTS.md

<!-- hotato:init:begin -->
## hotato: voice-call turn-taking checks

This repo checks its voice agent's recorded calls with hotato (stack: livekit).

- Run the checks: `pytest -q tests/test_hotato_turn_taking.py`. Offline, no API key. It fails on talk-over, cut-off and dead air past the limits in `hotato.checks.json`.
- Recordings checked: `hotato-output/livekit-*.wav` (two channels: caller 0, agent 1); with none, the sample call bundled with hotato.
- Look at one call: `hotato check path/to/call.wav` prints what broke, when, and an `apx-` id.
- Pin a failing call: `hotato pin apx-<id>` writes it to `contracts/`; `hotato prove --contracts contracts` exits 1 while it still fails. Commit `contracts/`; CI stays red until the fix lands.
- Exit codes: 0 pass, 1 fail, 2 refused (for example a one-channel recording). Gate on the exit code, not on stdout.
- Every command and flag: `hotato describe --format json`.
<!-- hotato:init:end -->
