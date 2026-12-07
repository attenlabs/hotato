# hotato-mcp

The [hotato](https://hotato.dev) MCP server under its own package name, so
`uvx hotato-mcp` works. It depends on `hotato[mcp]` and runs the hotato server
over stdio. All behaviour lives in `hotato`; this package is the launcher.

hotato finds what broke in a voice-agent call (barge-in, talk-over, dead air,
latency) from the two voices of a recording, pins each failure as a portable
check, and gates CI on it. The server gives a coding agent the same loop as
tools. Everything runs on the machine that starts it.

## Install

```bash
uvx hotato-mcp
```

or install it:

```bash
pip install hotato-mcp
hotato-mcp
```

`python -m hotato_mcp` starts the same server.

## Add it to a client

Claude Code:

```bash
claude mcp add hotato -- uvx hotato-mcp
```

Any client that takes a JSON server entry:

```json
{
  "mcpServers": {
    "hotato": { "command": "uvx", "args": ["hotato-mcp"] }
  }
}
```

The Claude Code plugin in the hotato repository bundles this server with the
hotato skills: `/plugin marketplace add attenlabs/hotato`, then
`/plugin install hotato@hotato`.

Setup for each client: https://hotato.dev/docs/mcp

## Tools

Core loop: each tool runs one hotato command and returns the JSON that
command prints with `--format json`, plus four control keys
(`evidence_status`, `refusal_reason`, `artifact_digests`,
`pending_irreversible_action`), `exit_code` and `cli_command`.

| Tool | CLI command | What it does |
|---|---|---|
| `check` | `hotato check` | incidents in one recording, plus an HTML report |
| `scan` | `hotato scan` | folder health report over a directory of recordings |
| `pull` | `hotato scan --from STACK` | download a stack's recent recordings (stored credentials) |
| `health` | `hotato <stack> health` | pull recent calls and write the health report |
| `pin` | `hotato pin` | pin one incident as a portable failure contract |
| `prove` | `hotato prove` | the CI gate over pinned contracts and other checks |
| `run_scenarios` | `hotato lab simulate` | run a scenario with the deterministic scripted caller |
| `list_scenarios` | `hotato lab simulate --list` | bundled scenario packs and red-team probes |
| `generate_scenarios` | `hotato test generate` | scenario suite from an agent's system prompt |
| `describe_metrics` | `hotato lab metrics` | the metric catalog |
| `describe` | `hotato describe` | the CLI's generated capability manifest |
| `list_incidents` | reads `check` output | stored incidents, with which ones `pin` accepts |

Also: `voice_eval_run` (score one event or the bundled battery), the
counterexample tools (`counterexample_compile`, `counterexample_verify`,
`counterexample_reproduce`) and the local fleet tools (`fleet_status`,
`candidate_list`, `candidate_inspect`, `contract_list`, `trial_explain`,
`experiment_status`, `artifact_verify`, `experiment_propose`,
`experiment_create`, `experiment_run`, `clone_cleanup`).

After a fix: `replay` re-runs each pinned caller against the current agent
build (a `ws://` bridge, or a local `cmd:` process when the operator sets
`HOTATO_MCP_ALLOW_CMD_TARGET=1`) and scores the new call; `monitor_sessions`
lists the sessions a LiveKit `HotatoReporter` or Pipecat `HotatoObserver`
wrote, and `monitor_once` scores the new ones.

`pull` and `health` are the only tools that use the network: they download
recordings from the stack's own API with the credentials `hotato connect`
stored. Paths a tool reads are confined to the server's working directory,
the OS temp directory and hotato's bundled fixtures, unless
`HOTATO_MCP_INPUT_DIR` names another directory; paths it writes are confined
to the working directory and the OS temp directory, unless
`HOTATO_MCP_REPORT_DIR` names another directory, and an existing file hotato
did not produce is never overwritten.

## Versions

`hotato-mcp` carries the `hotato` release number and requires that `hotato`
version or newer.

## License

MIT.
