# MCP: the hotato server

hotato ships an MCP server, `hotato-mcp`, over stdio, with 30 tools:
twelve core-loop tools that each run one CLI command (`check`, `scan`,
`pull`, `health`, `pin`, `prove`, ...) and return the JSON it prints with
`--format json`; one scoring tool, `voice_eval_run` (returns the identical
JSON envelope, `schema_version` "1", the CLI emits); three counterexample
tools that reduce a failing scenario to a smaller case that still fails, then
re-check it offline; eleven fleet tools -- eight that read and propose
over a local workspace, three that recompute inside a throwaway clone and hand
the deploy decision back to you; and three for the step after a fix:
`replay` re-runs each pinned caller against the current agent build, and
`monitor_sessions` / `monitor_once` read the sessions a LiveKit or Pipecat
app recorded. Everything, audio included, stays on your machine; `pull` and
`health` download recordings from your stack's own API.

Every tool response carries a uniform control envelope: four keys, pure
reads included, so an autonomous caller parses one shape: `evidence_status`
(or null for a pure read with no verdict), `refusal_reason` (or null),
`artifact_digests` (a list, or `[]`), and `pending_irreversible_action`
(the exact human-gated action still pending, e.g. deployment approval, or
null).

## Run it (zero-install)

```bash
uvx --from "hotato[mcp]" hotato-mcp
```

**Common mistake:** `uvx hotato-mcp` (no `--from`) FAILS -- uv looks for a
package literally named `hotato-mcp` on PyPI, which does not exist; the
console script lives inside the `hotato` distribution's `mcp` extra. Hit
that "package not found" error? Retry with `--from "hotato[mcp]"` exactly
as above. Already have hotato installed? `python -m hotato.mcp_server`
works too, no extra syntax needed.

## Protocol

The server is written against the standard library only; it does not need the
`mcp` package (the `hotato[mcp]` extra stays so the install line above keeps
working).

- **Versions.** It speaks MCP 2026-07-28, where every request carries its
  protocol version in `_meta` and there is no handshake (`server/discover`
  lists the versions, capabilities and instructions). A client that opens
  with `initialize` gets 2025-11-25, 2025-06-18, 2025-03-26 or 2024-11-05,
  whichever it asked for; an unknown version gets 2025-11-25. A request for a
  version the server does not know is refused with error -32022 and the list
  of versions it does know.
- **Tools.** Each tool has a `title`, `annotations` (read-only, may replace
  or delete, idempotent, reaches outside the machine) and an `outputSchema`.
  A result carries the JSON as `structuredContent` and as text, plus a
  `resource_link` for each file the tool wrote (a report, a replayed
  recording). A client on 2025-03-26 or older gets only the fields its version
  defines.
- **Bad input.** Arguments are checked against the tool's `inputSchema` first.
  A wrong type, a missing or unknown argument, or a refused path comes back
  as a tool result with `isError: true` and the `ok: false` error object
  below, so the calling model can correct the call. An unknown tool or method
  is a JSON-RPC error.
- **Errors from a tool.** Any result whose payload is `ok: false` is sent
  with `isError: true`, including control errors such as a missing folder;
  the payload itself is the same. Earlier servers sent those as plain
  results and ignored an argument the schema did not name, so a client that
  treats `isError` as an exception now sees both.
- **Progress.** Send `_meta.progressToken` with a call and the server sends
  `notifications/progress` when the tool starts, every 5 seconds while it
  runs, and when it ends, so a long `replay`, `scan` or `prove` does not hit a
  client timeout.
- **Resources.** Every JSON Schema in the package is a resource at
  `hotato://schema/<file>`. `resources/read` also serves the `file://` links
  tools return, inside the same read and write sandboxes as the tools.
- **Prompts.** `triage_recording` (check a recording, pin its worst incident,
  run the gate), `verify_fix_with_replay` (replay the pinned callers against
  the current agent) and `watch_live_sessions` (list and score LiveKit or
  Pipecat sessions).

## Every tool

| Tool | Title | Read-only | May replace or delete | Reaches outside the machine |
| --- | --- | --- | --- | --- |
| `voice_eval_run` | Score a call recording (turn-taking) | no | no | no |
| `counterexample_compile` | Compile a counterexample capsule | no | no | no |
| `counterexample_verify` | Verify a counterexample capsule | yes | no | no |
| `counterexample_reproduce` | Reproduce a counterexample capsule | yes | no | no |
| `fleet_status` | Fleet workspace status | yes | no | no |
| `candidate_list` | List candidate moments | yes | no | no |
| `candidate_inspect` | Inspect a candidate moment | yes | no | no |
| `contract_list` | List workspace contracts | yes | no | no |
| `trial_explain` | Explain a trial verdict | yes | no | no |
| `experiment_status` | Experiment status | yes | no | no |
| `artifact_verify` | Verify a contract bundle | yes | no | no |
| `experiment_propose` | Propose experiment variants | yes | no | no |
| `experiment_create` | Precommit an experiment manifest | no | no | no |
| `experiment_run` | Run a clone-scoped experiment | no | no | no |
| `clone_cleanup` | Delete a staging clone | no | yes | yes |
| `check` | Check one call recording | no | no | no |
| `scan` | Scan a folder of call recordings | no | no | no |
| `pull` | Pull recent call recordings | no | no | yes |
| `health` | Platform health report | no | no | yes |
| `pin` | Pin an incident as a contract | no | yes | no |
| `prove` | Prove (the CI gate) | no | no | no |
| `run_scenarios` | Run a simulated scenario | no | no | no |
| `list_scenarios` | List bundled scenarios | yes | no | no |
| `generate_scenarios` | Generate scenarios from a system prompt | no | no | no |
| `describe_metrics` | Describe the metric catalog | yes | no | no |
| `describe` | Describe the CLI | yes | no | no |
| `list_incidents` | List stored incidents | yes | no | no |
| `replay` | Replay pinned calls against the current agent | no | no | yes |
| `monitor_sessions` | List LiveKit or Pipecat sessions | yes | no | no |
| `monitor_once` | Score new LiveKit or Pipecat sessions | no | no | no |

## Add it to a client

In a project checkout, one command registers hotato with every agent config
surface the project already carries, including the `.mcp.json` server entry
when that file exists:

```bash
hotato init --agents
```

Every block below is copy-paste exact; only the outer key (client-specific)
differs -- every client uses the same command and args.

### Claude Code

One command, from any directory (user scope with `--scope user`, a shared
`.mcp.json` in the repo with `--scope project`):

```bash
claude mcp add hotato -- uvx --from "hotato[mcp]" hotato-mcp
```

Or commit a project `.mcp.json`:

```json
{
  "mcpServers": {
    "hotato": {
      "command": "uvx",
      "args": ["--from", "hotato[mcp]", "hotato-mcp"]
    }
  }
}
```

The repository also ships a Claude Code plugin (`/plugin marketplace add
attenlabs/hotato`, then `/plugin install hotato@hotato`) that bundles this
server with a skill telling the agent when to use hotato.

### VS Code and GitHub Copilot

Workspace file `.vscode/mcp.json` (VS Code uses the key `servers`, not
`mcpServers`):

```json
{
  "servers": {
    "hotato": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "hotato[mcp]", "hotato-mcp"]
    }
  }
}
```

Or from a terminal:

```bash
code --add-mcp '{"name":"hotato","command":"uvx","args":["--from","hotato[mcp]","hotato-mcp"]}'
```

Open Copilot Chat in Agent mode and enable the hotato tools.

### Windsurf

Edit `~/.codeium/windsurf/mcp_config.json` (Cascade, then the MCP icon, then
Configure):

```json
{
  "mcpServers": {
    "hotato": {
      "command": "uvx",
      "args": ["--from", "hotato[mcp]", "hotato-mcp"]
    }
  }
}
```

### Gemini CLI

Edit `~/.gemini/settings.json` (or `.gemini/settings.json` in a project):

```json
{
  "mcpServers": {
    "hotato": {
      "command": "uvx",
      "args": ["--from", "hotato[mcp]", "hotato-mcp"]
    }
  }
}
```

Run `/mcp` inside Gemini CLI to confirm the server is connected.

### Cursor, one click

[Add hotato to Cursor](https://cursor.com/en/install-mcp?name=hotato&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyItLWZyb20iLCJob3RhdG9bbWNwXSIsImhvdGF0by1tY3AiXX0=)
(deeplink form: `cursor://anysphere.cursor-deeplink/mcp/install?name=hotato&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyItLWZyb20iLCJob3RhdG9bbWNwXSIsImhvdGF0by1tY3AiXX0=`).
The `config` value is the base64 of
`{"command":"uvx","args":["--from","hotato[mcp]","hotato-mcp"]}`.

### Claude Desktop

Edit `claude_desktop_config.json` (Settings -> Developer -> Edit Config):

```json
{
  "mcpServers": {
    "hotato": {
      "command": "uvx",
      "args": ["--from", "hotato[mcp]", "hotato-mcp"]
    }
  }
}
```

### Cursor

Project-scoped: `.cursor/mcp.json` in your repo root. User-scoped:
`~/.cursor/mcp.json`.

```json
{
  "mcpServers": {
    "hotato": {
      "command": "uvx",
      "args": ["--from", "hotato[mcp]", "hotato-mcp"]
    }
  }
}
```

### Codex CLI

Edit `~/.codex/config.toml`:

```toml
[mcp_servers.hotato]
command = "uvx"
args = ["--from", "hotato[mcp]", "hotato-mcp"]
```

## The core-loop tools

Each CLI action of the core loop has its own tool, so an agent runs the same
loop a person runs in the terminal. Each returns exactly the JSON the command prints with
`--format json`, plus the four control keys above, `exit_code` (when the
command's payload does not already carry it) and `cli_command`, the
equivalent shell line. `tests/test_agent_native.py` compares each tool's
output with the CLI's, key for key.

| Tool | CLI command | Does |
| --- | --- | --- |
| `check` | `hotato check` | incidents in one recording (barge-in, talk-over, dead air, latency) plus the HTML report; `demo=true` uses the bundled call |
| `scan` | `hotato scan` | folder health report over a directory of recordings; `against` + `fail_on_worse` gates build against build |
| `pull` | `hotato lab pull` | download a stack's recent recordings with the credentials `hotato connect` stored (never passed as a tool argument) |
| `health` | `hotato <stack> health` | pull recent calls from vapi, retell, twilio, telnyx, elevenlabs, cartesia, bland, synthflow or millis and write the health report |
| `pin` | `hotato pin` | pin one incident (`apx-<id>#<rank>`) as a portable failure contract; `expect` is the human yield/hold label |
| `prove` | `hotato prove` | the CI gate: re-measure pinned contracts and any other activated check into one proof |
| `run_scenarios` | `hotato lab simulate` | run a scenario file or bundled scenario with the deterministic scripted caller |
| `list_scenarios` | `hotato lab simulate --list` | the bundled scenario packs, red-team probes included |
| `generate_scenarios` | `hotato lab scenario generate` | a scenario suite from an agent's system prompt file |
| `describe_metrics` | `hotato lab metrics` | the metric catalog |
| `describe` | `hotato describe` | the CLI's generated capability manifest |
| `list_incidents` | reads `check` output | stored incidents, each as `check` returned it plus its call and whether `pin` accepts it |

Path arguments go through the same sandbox as `voice_eval_run`. Paths a tool
reads stay inside the server's working directory, the OS temp directory and
hotato's bundled fixtures, or `HOTATO_MCP_INPUT_DIR` when it is set. Paths it
writes (`out`, `junit`, `dir`, `output`) stay inside the working directory or
the OS temp directory, or `HOTATO_MCP_REPORT_DIR` when it is set, and an
existing file hotato did not produce is never overwritten. A positional
argument that starts with `-` is refused, so no argument becomes a CLI flag. The skills that walk an agent through
these tools are in [`AGENT-NATIVE.md`](AGENT-NATIVE.md).

## After a fix: `replay`, and LiveKit and Pipecat sessions

| Tool | CLI command | Does |
| --- | --- | --- |
| `replay` | `hotato contract verify --replay --agent TARGET` | streams each pinned contract's caller audio into the agent under test, records the new two-channel call under `out_dir` (default `hotato-replay`), and scores it with the contract's own onset, label and policy |
| `monitor_sessions` | reads the session folders | lists the finished sessions a LiveKit `HotatoReporter` or Pipecat `HotatoObserver` wrote: id, agent label, start and finish time, recording |
| `monitor_once` | `hotato monitor run --stack livekit\|pipecat --sessions DIR --once` | scores every session the store (default `hotato-monitor`) has not seen and returns each one's score, incidents and HTML report; sends no alerts |

`replay` takes `contracts` (a bundle folder, or a folder of bundles) and
`target`, any target `hotato contract verify --replay` accepts: a loopback
`ws://` bridge that speaks `hotato.replay.v1` (a LiveKit room, a Pipecat
pipeline, a SIP leg or a hosted agent) works as is. Two kinds need the person
running the server to allow them in its environment, because a tool caller
could be steered by text it read:

- `cmd:<command line>` starts a local process: set
  `HOTATO_MCP_ALLOW_CMD_TARGET=1`.
- a remote `wss://` target with `allow_remote: true` sends the pinned caller
  audio off the machine: set `HOTATO_MCP_ALLOW_REMOTE_TARGET=1`.

Optional `seed`, `frame_ms` (10, 20, 40 or 60), `pace` (`lockstep` or
`realtime`) and `timeout` (seconds per frame) match the CLI flags. A contract
passes only when the replayed call passes; a call that could not be completed
is a failure with its reason, never a pass.

`monitor_sessions` and `monitor_once` take `sessions` (the reporter or
observer `out_dir`, default `hotato-output`) and `stack` (`livekit` or
`pipecat`). `monitor_once` also takes `store`, `since` (how far back the
store's first pass looks, default `1h`), `limit` and `allow_mono`. Its
`autopsy_dir` works as `from_dir` for `list_incidents` and `pin`.

## The scoring tool: `voice_eval_run`

Same two input modes as the CLI, all parameters optional beyond your chosen
mode:

| Parameter | Type | Default | Meaning |
| --- | --- | --- | --- |
| `stereo` | str | None | two-channel WAV path |
| `caller` | str | None | mono caller WAV (with `agent`) |
| `agent` | str | None | mono agent WAV (with `caller`) |
| `suite` | str | None | `"barge-in"` to run the bundled battery |
| `stack` | str | `"generic"` | livekit, pipecat, vapi, or generic |
| `expect` | str | `"yield"` | `"yield"` or `"hold"` |
| `onset_sec` | float | None | caller onset hint |
| `caller_channel` | int | 0 | caller channel index |
| `agent_channel` | int | 1 | agent channel index |
| `max_talk_over_sec` | float | None | pass threshold |
| `max_time_to_yield_sec` | float | None | pass threshold |
| `report_path` | str | None | also write the HTML report here; the envelope then carries `report_path` (absolute) |

Pass exactly one input mode: `stereo`, OR `caller` + `agent` together, OR
`suite`. Mixing modes (or passing none) returns a structured, parseable
error with a stable `error_code` and message; see below.

## The counterexample tools

These three tools call the same stdlib-only core as `hotato counterexample
...`. A capsule is one reduced failing case on disk. `HOTATO_MCP_INPUT_DIR`
confines scenario, test, and capsule reads; `HOTATO_MCP_REPORT_DIR` confines
new capsule writes; with neither set, both stay under the working directory
or the OS temp directory. Compilation never overwrites an existing path.

| Tool | Scope | Does |
| --- | --- | --- |
| `counterexample_compile` | local write | reduces one failing scripted `hotato.scenario` + conversation-test target into a new private `.hotato-repro` capsule |
| `counterexample_verify` | read-only | audits source bytes, evaluator provenance, the replayed delete-only chain, the source-selected structured failure branch, and a completed local-minimality claim |
| `counterexample_reproduce` | read-only | runs only the reduced fixture under the current evaluator, permitting evaluator-version drift while still requiring the source-selected structured failure branch |

`counterexample_compile` takes `scenario_path`, `test_path`, `target`,
`out_dir`, optional `budget` (candidate evaluations), and optional `seed`.
The compiler selects the base scenario at that seed and does not expand
`variation_matrix`. `counterexample_verify` and `counterexample_reproduce`
each take one `path`.

The evidence status is `asserted`: this path operates on a deterministic
scripted simulation, not measured call audio. Every response still carries
the uniform control envelope; no tool publishes a capsule or promotes it
into a corpus.

## Output

On success: the identical envelope the CLI emits for `--format json`, schema
at [`https://hotato.dev/schema/envelope.v1.json`](https://hotato.dev/schema/envelope.v1.json)
(`schema_version` "1", additive-only -- new keys may appear, the documented
core never changes).

Every expected failure (missing / mono / mismatched / not-found file,
unknown suite, ambiguous input mode, or a well-formed input with no scorable
event) comes back as a structured error object, `ok: false`, with a stable
`error_code` and actionable `message` -- schema at
[`https://hotato.dev/schema/error.v1.json`](https://hotato.dev/schema/error.v1.json).
The MCP tool and CLI share this error shape: a caller, human or agent,
parses one contract across both surfaces.

## The fleet tools

Eleven tools drive the fleet workspace
([`GUARDIAN-FLEET.md`](GUARDIAN-FLEET.md)): your local store of agents, calls,
contracts, and before/after trials; a person labels the findings and deploys.

| Tool | Scope | Does |
| --- | --- | --- |
| `fleet_status` | read-only | workspace counts + job-queue stats |
| `candidate_list` | read-only | top candidate moments awaiting a human label |
| `candidate_inspect` | read-only | one candidate's detail: onset, measured components (severity/input_health/recurrence/novelty/covered_by_contract), and trust findings |
| `contract_list` | read-only | contracts in a workspace |
| `trial_explain` | read-only | a recorded trial's verdict, evidence tier, and any pending human-gated action |
| `experiment_status` | read-only | a trial's current verdict, evidence tier, recommendation, and manifest hash |
| `artifact_verify` | read-only | verifies a contract bundle's authenticity + evidence on its own terms |
| `experiment_propose` | read-only | a bounded variant set with expected effects, ready for a human to clone, apply, or deploy |
| `experiment_create` | clone-scoped | precommit a trial manifest from a committed battery BEFORE any capture; capture and deploy stay separate, later steps |
| `experiment_run` | clone-scoped | recompute a before/after trial offline, entirely within the clone, and record a recommendation |
| `clone_cleanup` | clone-scoped | delete a STAGING clone an experiment created, scoped entirely to that clone |

## More

- Python API and the shared error contract: [`API.md`](API.md)
- What the envelope measures and the scope/ceiling: the top-level
  [`README.md`](../README.md) and [`METHODOLOGY.md`](../METHODOLOGY.md)
- Machine-readable index of every command (CLI and MCP): [`llms.txt`](../llms.txt)
