---
name: generate-scenarios
description: Use when a voice agent needs test scenarios and there is a system prompt but no test suite. Generates hotato scenario files from the agent's prompt (every stated capability crossed with turn-taking and conversation failure modes), and validates them. Offline and reproducible.
license: MIT
---

# Generate scenarios

`scenario generate` reads the agent's system prompt and writes one
`hotato.scenario.v1` file per (capability x failure mode) pair. The same prompt
always gives the same files. Treat them as a first draft to edit; they don't
cover everything.

## 1. Save the prompt to a file

The generator finds capabilities in sentences such as "You can ...",
"You help callers ...", "Your job is to ..." or "You handle ...". It reads
required data from "always ask for / collect / verify ..." and constraints
from "never / do not / must not ...". If it reports no capabilities, rewrite
the prompt's task sentences in that form.

## 2. Generate

```bash
hotato test generate --prompt agent-prompt.txt --out scenarios --max 20 --format json
```

The JSON lists `capabilities`, `required_data`, `constraints`,
`failure_modes`, and `scenarios[]` (each with `path`, `id`, `capability`,
`failure_mode`, `seed`). `--stack vapi` (or another stack) records the
stack on each scenario. `--max` keeps both axes covered when it truncates.

Product docs and real calls work as inputs too (any mix; at least one of
`--prompt`, `--doc`, `--from-calls`):

```bash
hotato test generate --doc help-center.md --doc faq.md --out scenarios --format json
hotato test generate --from-calls transcripts/ --out scenarios --format json
```

`--doc` reads "customers can ...", "the agent can ...", "lets you ...",
verb-led headings ("## Cancel an order") and stem-introduced bullet lists;
each scenario's `source_file` and `source_line` point at the doc line.
`--from-calls` turns each `*.json` / `*.txt` transcript into one replay
scenario (PII masked, caller timing kept), keeps one file per caller goal and
lists the rest in `duplicates_dropped`. A transcript with no caller turn exits 2.

## 3. Validate

```bash
hotato test validate scenarios --format json
```

Exit 2 names any malformed file.

## 4. From a real call instead

To turn one moment of a recorded call's transcript (a turn array or
`{segments}` JSON) into a conversation test, where the agent's reply at
`--at` seconds becomes the criterion:

```bash
hotato test from-call call.transcript.json --at 42.1 --name refund-interrupt --json
```

To write a blank one to fill in (`--json` writes the case as JSON):

```bash
hotato test new refund-flow --json
```

## Hand-written scenarios

```bash
hotato test new my-case
```

MCP: `generate_scenarios`, `run_scenarios` and `list_scenarios` are tools
of `hotato-mcp`.
