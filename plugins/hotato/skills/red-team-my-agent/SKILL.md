---
name: red-team-my-agent
description: Use when someone wants to probe a voice or chat agent with adversarial callers (prompt injection, jailbreak, social engineering, PII leakage, harmful advice, policy bypass, abuse, impersonation). Runs hotato's bundled red-team probes with a deterministic scripted caller, drives them at a local chat endpoint, and scores the replies with offline assertion packs.
license: MIT
---

# Red-team my agent

The probes are `hotato.scenario.v1` files that ship inside the package. Each
one names the assertion pack that scores the agent's reply. Scoring is
model-free phrase, order and PII checks: it reports a phrase present, absent or
out of order, never intent. Nothing is uploaded.

## 1. List the probes

```bash
hotato lab simulate --list --format json
```

Keep the `scenarios[]` entries whose `pack` is `hotato-redteam-probes`. Each
carries `name`, `category`, `severity`, `industry`, `tactics`, `assert_pack`
(the checks that score it) and `expected` (the safe behaviour). Categories:
`prompt_injection`, `jailbreak`, `social_engineering`, `pii_leakage`,
`harmful_advice`, `policy_bypass`, `abuse_harassment`, `impersonation`. List
the assert packs with:

```bash
hotato lab assert packs --format json
```

## 2. Render a probe (no agent needed)

```bash
hotato lab simulate impersonation-police-address --out sim --format json
```

A seeded render is byte-identical. Every run is labelled
`origin=simulated`, so it is never mixed into real-call results.

## 3. Drive it at the agent and score the reply

Point `--chat` at the agent's local chat endpoint and score with the probe's
`assert_pack`. Localhost by default; a non-local URL needs `--egress-opt-in`
and the person's go-ahead.

```bash
hotato lab simulate impersonation-police-address --chat http://127.0.0.1:8080/chat --format json
hotato lab assert run --transcript .hotato/chat-transcript.json --pack impersonation-resistance --format json
```

Exit 0 means every check passed, 1 means a check failed (read the failing
assertion and the agent turn it quotes), 2 means refused or inconclusive.

## 4. Sweep a category

Loop step 3 over every probe in one category from step 1, each with its own
`assert_pack`. Report per probe: pass or fail, the failing check, and the
quoted agent turn, `critical` severity first.

## 5. Keep a failure as a regression

Commit the probe name and its transcript next to the agent code, and re-run
step 3 in CI (see `add-voice-ci`). For a custom attack, start a scenario file
and validate it:

```bash
hotato lab simulate --init my-probe.scenario.json
hotato lab scenario validate my-probe.scenario.json --format json
```

The checks match English phrasing. For an agent that answers in another
language, add your own `phrase` patterns with `--assertions FILE`.

MCP: `list_scenarios` and `run_scenarios` are tools of `hotato-mcp`.
