# Installing the hotato MCP server

For an AI agent setting up hotato for a user. The server needs Python 3.9 or later and `uv`; it takes no API key and no environment variables.

## 1. Check for uv

```bash
uvx --version
```

If that fails, install uv first: <https://docs.astral.sh/uv/getting-started/installation/>

## 2. Add the server to the MCP settings

```json
{
  "mcpServers": {
    "hotato": {
      "command": "uvx",
      "args": ["hotato-mcp"]
    }
  }
}
```

In Claude Code the same is one command:

```bash
claude mcp add hotato -- uvx hotato-mcp
```

If Claude Code then says `Executable not found in $PATH: uvx`, give it the full path:

```bash
claude mcp add hotato -- "$(command -v uvx)" hotato-mcp
```

## 3. Check it works

Ask the server for its tools: it lists `check`, `scan`, `pin`, `prove` and `init`, then `simulate`, `scenario`, `judge`, `redteam`, `load`, `improve`, `monitor` and `ui`.

Then run the `check` tool with `demo: true` and `platform: "vapi"`. On the bundled call it reports a critical barge-in at t=2.00 s, 2.48 s of talking over the caller, and the Vapi setting to change.

## Notes

- Scoring runs offline. hotato connects out only to services the user configures, such as their voice platform.
- Talk-over and barge-in need caller and agent on separate channels; a mono recording gets silence timing only.
- Exit codes: 0 pass, 1 fail, 2 refused.
- Agent instructions for the whole tool: [AGENTS.md](https://github.com/attenlabs/hotato/blob/main/AGENTS.md).
