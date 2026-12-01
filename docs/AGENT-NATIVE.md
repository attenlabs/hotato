# Agent-native: hotato for coding agents

This page covers the parts of hotato built for coding agents (Claude Code,
Cursor, Codex, Copilot and other MCP clients): the skills, the Claude Code
plugin, the MCP server and the machine-readable docs. With them, an agent
can test a voice agent, find the setting behind a turn-taking failure, and
add the CI gate without a person typing the commands. Every piece calls the
same CLI, so its JSON and exit codes (0 pass, 1 fail, 2 refused) are the
ones `hotato describe --format json` lists.

## Install for an agent

| Surface | Command | What it adds |
|---|---|---|
| Claude Code plugin | `/plugin marketplace add attenlabs/hotato` then `/plugin install hotato@hotato` | the MCP server and every skill below |
| Agent Skills | `npx skills add attenlabs/hotato` | the skills in `skills/`, for any agent that reads Agent Skills |
| MCP server | `uvx --from "hotato[mcp]" hotato-mcp` | the tools below, for any MCP client ([`MCP.md`](MCP.md) has each client's config) |
| A repo's own agent files | `hotato lab init --agents` | an AGENTS.md section, a Claude Code skill or CLAUDE.md section, a Cursor rule and the `.mcp.json` entry, refreshed in place on re-run |

The `hotato-mcp` distribution in `packages/hotato-mcp` starts the same
server under its own name (`hotato-mcp`, or `python -m hotato_mcp`); build it
with `pip install ./packages/hotato-mcp`.

## Skills

Each skill is a short `SKILL.md` with the exact commands and the JSON fields
to read. The canonical copy is `skills/<name>/`; the plugin carries a
byte-identical copy under `plugins/hotato/skills/<name>/`.

| Skill | Use it when | Commands it runs |
|---|---|---|
| `test-my-voice-agent` | testing a deployed agent on its own recent calls | `connect`, `lab pull`, `<stack> health`, `scan`, `check`, `pin`, `prove` |
| `turn-taking-debug` | mapping an incident to the platform setting to change | `check`, `lab trust`, `lab run`, `lab diagnose`, `lab plan`, `lab inspect` |
| `add-voice-ci` | adding the CI gate to a voice-agent repo | `lab init --ci github`, `lab init ci --system gitlab`, `prove --junit`, `contract verify` |
| `red-team-my-agent` | probing an agent with adversarial callers | `lab simulate --list`, `lab simulate --chat`, `lab assert run --pack` |
| `generate-scenarios` | writing scenarios from an agent's system prompt | `lab scenario generate`, `lab scenario validate`, `lab simulate`, `test from-call` |
| `hotato` (plugin only) | the five-step core loop | `check`, `scan`, `vapi health`, `pin`, `prove` |

Two skills ship helper scripts (stdlib only; they read hotato's JSON and
write nothing):

- `test-my-voice-agent/scripts/pin_candidates.py` lists stored incidents and
  prints `hotato pin` for each one `pin` accepts.
- `turn-taking-debug/scripts/map_fixes.py` joins `check`, `lab run` and
  `lab plan` output into one table: incident, setting, direction, trade-off,
  plan decision.

## MCP tools

The core-loop tools run one CLI command each and return the JSON that command
prints with `--format json`, plus the control keys every hotato MCP response
carries, `exit_code` and `cli_command`:

`check`, `scan`, `pull`, `health`, `pin`, `prove`, `run_scenarios`,
`list_scenarios`, `generate_scenarios`, `describe_metrics`, `describe`,
`list_incidents`.

The server also carries `voice_eval_run`, the counterexample tools and the
fleet tools. The full table is in [`MCP.md`](MCP.md). `pull` and `health` are
the only tools that use the network: they download recordings from the
stack's own API with the credentials `hotato connect` stored; no tool accepts
an API key as an argument.

## Machine-readable docs

- `AGENTS.md` (repository root): how an agent uses hotato in a repo, written
  to be executed top to bottom.
- `llms.txt` and `llms-full.txt`: the index and the single-fetch dump of
  every doc.
- `hotato describe --format json`: every command, flag and exit code of the
  installed version, generated from the CLI's own parser.

## Registry listings

`packages/hotato-mcp/registry/` holds the listing files for Glama
(`glama.json`), Smithery (`smithery.yaml`) and mcp.so (`mcp-so.json`); the
official MCP registry entry is `server.json` at the repository root. They
are source files for a submission and are not submitted automatically.

## Keeping it in lockstep

`tests/test_agent_native.py` fails when:

- a `SKILL.md` has invalid frontmatter, or its `name` differs from its folder;
- a skill names a command, subcommand or flag the installed CLI doesn't have
  (checked against `hotato --help`, `hotato lab --help` and the `describe`
  manifest);
- the plugin's copy of a skill differs from `skills/` (fix with
  `python3 scripts/sync_skills.py`);
- an MCP core tool emits a flag its CLI command doesn't take, or a core-loop
  command from `describe` has no tool;
- a tool's JSON differs from the CLI's JSON for the same command;
- the version in the plugin manifest, the marketplace entry, the
  `hotato-mcp` package or a registry listing differs from `pyproject.toml`.

A release bumps these version sites with the others in
[`RELEASE-CHECKLIST.md`](RELEASE-CHECKLIST.md):
`packages/hotato-mcp/pyproject.toml`,
`packages/hotato-mcp/src/hotato_mcp/__init__.py`,
`plugins/hotato/.claude-plugin/plugin.json`,
`.claude-plugin/marketplace.json`,
`packages/hotato-mcp/registry/smithery.yaml` and
`packages/hotato-mcp/registry/mcp-so.json`.
