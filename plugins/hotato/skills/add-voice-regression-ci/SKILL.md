---
name: add-voice-regression-ci
description: Use when the user wants voice regression tests in CI, a CI gate for a voice agent (talk-over, interruptions, dead air), or to set up hotato in a repo for GitHub Actions, GitLab CI, Jenkins, Azure Pipelines or CircleCI. Writes the config, a pytest test and the workflow; never overwrites a file.
license: MIT
---

# Add voice regression tests to CI

1. Preview, then write (stack detected from pyproject.toml, requirements.txt
   or package.json; `--stack vapi` to set it):

   ```bash
   hotato init --ci github --dry-run --format json
   hotato init --ci github --format json
   ```

   It writes `hotato.checks.json`, `tests/test_hotato_turn_taking.py`,
   `.github/workflows/hotato.yml` (that test plus `hotato prove` on
   `contracts/`) and a marked hotato section in AGENTS.md (and CLAUDE.md when
   it exists) so every agent in the repo runs the checks. A re-run refreshes
   only that section; `--no-agents-md` skips it.

2. Other CI systems:

   ```bash
   hotato init ci --system gitlab --format json    # or jenkins, azure, circleci
   ```

3. The gate command, for any CI:

   ```bash
   hotato prove --contracts contracts --junit hotato.xml --format json
   ```

Exit codes: 0 pass, 1 a pinned failure still fails, 2 refused (also when
`contracts/` holds no contract yet). Gate on the exit code. Add the first
contract with the `pin-and-prove-a-voice-fix` skill.
