# hotato-mcp

The [hotato](https://hotato.dev) MCP server under its own package name, so
`uvx hotato-mcp` works. It depends on `hotato[mcp]` and runs the hotato server
over stdio. All behaviour lives in `hotato`; this package is the launcher.

hotato scores the timing between the two voices of a recorded call (did the agent
stop when the caller took the floor, and how long both talked at once) and pins
each catch as a CI check. The server exposes the scorer and the read, verify and
propose tools to any MCP client. Everything runs on the machine that starts it.

## Install

```bash
uvx hotato-mcp
```

or install it:

```bash
pip install hotato-mcp
hotato-mcp
```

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

Setup for each client: https://hotato.dev/docs/mcp

## Versions

`hotato-mcp` follows the `hotato` release number and requires the same `hotato`
version or newer, so `hotato-mcp 1.22.0` pairs with `hotato 1.22.0`.

## License

MIT.
