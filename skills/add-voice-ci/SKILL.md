---
name: add-voice-ci
description: Use when a voice-agent repo needs a CI gate for turn-taking regressions (talk-over, missed interruptions, dead air). Wires hotato into GitHub Actions, GitLab CI, Jenkins, Azure Pipelines or CircleCI so pinned failures and recorded calls are re-measured on every push, with a stable 0/1/2 exit code. Offline; no account or key.
license: MIT
---

# Add voice CI

Two gates, use either or both:

- **Recordings check**: a pytest test re-scores the repo's captured calls
  against talk-over, cut-off and dead-air limits.
- **Contract gate**: `hotato prove` re-measures the failures pinned with
  `hotato pin` (see `test-my-voice-agent`).

Exit codes: 0 pass, 1 regression, 2 refused (unusable input). Gate on the
exit code; don't parse the output.

## GitHub Actions

Preview, then write. Nothing that already exists is overwritten:

```bash
hotato lab init --ci github --agents --dry-run
hotato lab init --ci github --agents
pytest -q tests/test_hotato_turn_taking.py
```

This writes `hotato.checks.json` (recordings and limits),
`tests/test_hotato_turn_taking.py`, `.github/workflows/hotato.yml` (that test
plus the hotato GitHub Action on `contracts/`), and an AGENTS.md section
fenced by `<!-- hotato:init:begin -->` / `<!-- hotato:init:end -->`. The stack
is read from pyproject.toml, requirements.txt or package.json; pass
`--stack vapi` (or `retell`, `twilio`, `livekit`, `pipecat`, ...) to set it.

## GitLab CI, Jenkins, Azure Pipelines, CircleCI

```bash
hotato lab init ci --system gitlab --format json
```

`--system` takes `gitlab` (`.gitlab-ci.yml`), `jenkins`, `azure` or
`circleci`. The JSON lists the files written and the hotato version pinned.

## The gate command (any CI)

```bash
hotato prove --contracts contracts --junit hotato.xml --format json
hotato contract verify contracts --junit hotato.xml
```

The JUnit file feeds the CI system's test report. A contract that pins a
known failure stays red until the agent is fixed and the call is recaptured.
Commit it anyway: that red is the regression check doing its job.

## Check the wiring

```bash
hotato describe --format json
```

The generated manifest lists every command, flag and exit code for the
installed version. Read it instead of hardcoding flags.
