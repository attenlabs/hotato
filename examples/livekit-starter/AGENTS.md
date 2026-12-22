# AGENTS.md

<!-- hotato:init:begin -->
<!-- hotato:agents-block v1 -->
## hotato: voice-call turn-taking checks

This repo checks its voice agent's recorded calls with hotato (stack: livekit).

- Run the checks: `pytest -q tests/test_hotato_turn_taking.py`. Offline, no API key. It fails on talk-over, cut-off and dead air past the limits in `hotato.checks.json`.
- Recordings checked: `hotato-output/livekit-*.wav` (two channels: caller 0, agent 1); with none, the sample call bundled with hotato.
- Look at one call: `hotato check path/to/call.wav` prints what broke, when, and an `apx-` id.
- Pin a failing call: `hotato pin apx-<id>` writes it to `contracts/`; `hotato prove --contracts contracts` re-scores that stored clip and exits 1 while it fails; it does not run your agent. Add `--replay-agent` to test the agent. CI stays red until a replay passes. A contract contains call audio. Commit only a bundle approved for this repo.
- Exit codes: 0 pass, 1 fail, 2 refused (for example a one-channel recording). Gate on the exit code, not on stdout.

### Beyond the core loop

- Before a release: `hotato scenario generate --prompt PROMPT.txt --out scenarios`, then `hotato simulate scenarios/<file> --chat URL` (or `--audio`), `hotato judge run --pack task-completion --transcript T.json`, `hotato redteam --chat URL`. Skill: simulate-before-release.
- Compare two agent versions on the pinned calls: `hotato ab --contracts contracts --agent-a A --agent-b B`. Load test: `hotato load caller run PLAN.json --out DIR --target-ws URL`.
- In production: `hotato monitor run --stack livekit --sessions hotato-output --once`, `hotato monitor trends`, `hotato monitor promote --dry-run`. Skill: watch-production-calls. Console for a person: `hotato ui`.
- Model-judged results (`judge run`, `redteam --judge llm`) come from a local model (Ollama or llama.cpp; `HOTATO_LLM_URL`) and are labelled non-deterministic. Gate on `hotato prove`, never on them.
- The same commands are MCP tools: `uvx --from hotato hotato-mcp`.

- Every command and flag: `hotato describe --format json`.
<!-- hotato:init:end -->
