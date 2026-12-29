# hotato-mcp

<!-- mcp-name: io.github.attenlabs/hotato -->

Let your coding agent check a local two-channel recording for interruptions.
[hotato](https://github.com/attenlabs/hotato) measures the overlap, suggests a setting
and turns a missed interruption into a regression test.

## Connect a client

**Claude Code** with `uvx` on your PATH:

```bash
claude mcp add hotato -- uvx hotato-mcp
```

If Claude Code can't find `uvx`, use its absolute path in place of `uvx`.

**Cursor** (`.cursor/mcp.json`) or another client using `mcpServers`:

```json
{ "mcpServers": { "hotato": { "command": "uvx", "args": ["hotato-mcp"] } } }
```

For other clients, launch `uvx hotato-mcp` over stdio.
`uvx --from hotato hotato-mcp` runs the same server.
This package is a launcher; the implementation and release number come from `hotato`.

## Try the bundled call

> Run `check` with `demo: true` and `platform: vapi`. Show the incident and suggested setting.
> Use its ID to `pin` it. Run `prove` once on the saved clip and again with `replay_agent: demo`.

Use a scratch directory. Paths resolve from the server's working directory.
Started in `/`, in your home folder or in a folder above it, the server refuses the calls that read or write
files. It also refuses a path to a hidden file or folder, such as `.env`; `.hotato` is allowed.
The original clip fails. Replay tests a stand-in that stops for the caller.

| Tool | Use it to |
|---|---|
| `check` | Inspect a file or folder. Get incidents, an ID and an HTML report. |
| `scan` | Review a folder or pull recent calls from Vapi, Retell or Twilio. |
| `pin` | Save a talk-over or barge-in as a contract under `contracts/`. |
| `prove` | Re-score contracts or replay callers against an agent. |
| `init` | Add checks and a CI workflow to a repo. |

Depending on registered commands, the server also offers `scenario`, `simulate`,
`judge`, `redteam`, `load`, `improve`, `monitor` and `ui`.

Tools take JSON arguments. The core tools run the CLI with `--format json`.
Check `exit_code` in
`{ok, exit_code, command, result, stderr}`: **0** means success, **1** a failed check
with `ok: true`, **2** refusal or invalid input with `ok: false`. Read `stderr` for details.
For `check` and `scan`, **0** means that the check ran, not that the call is fine: read the
incidents, and take a refused or unjudged recording as unknown.

Local timing needs no API key. [Remote targets, paid calls and alerts](https://github.com/attenlabs/hotato/blob/main/AGENTS.md#mcp-tools) require opt-in. Check your client's data policy before sharing results.
Reports and contracts can contain audio. [Audio handling](https://github.com/attenlabs/hotato/blob/main/SECURITY.md#audio-handling) · [Network access](https://github.com/attenlabs/hotato/blob/main/docs/EGRESS.md) · [MIT license](https://github.com/attenlabs/hotato/blob/main/LICENSE)
