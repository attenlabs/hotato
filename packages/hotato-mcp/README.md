# hotato-mcp

<!-- mcp-name: io.github.attenlabs/hotato -->

The [hotato](https://hotato.dev) MCP server under its own package name, so
`uvx hotato-mcp` works. All behaviour lives in `hotato`; this package is the
launcher, and carries the `hotato` release number.

hotato finds where a voice agent talks over or cuts off callers in call
recordings, names the setting to change, and holds the fix in CI.

```bash
uvx hotato-mcp                        # or: uvx --from hotato hotato-mcp
claude mcp add hotato -- uvx hotato-mcp
```

```json
{ "mcpServers": { "hotato": { "command": "uvx", "args": ["hotato-mcp"] } } }
```

## Tools

One per hotato command; each takes JSON arguments, runs the command with
`--format json` and returns `{ok, exit_code, command, result, stderr}`.

| Tool | What it does |
|---|---|
| `check` | incidents in one recording (or a folder), the autopsy id and an HTML report |
| `scan` | pull recent calls from Vapi, Retell or Twilio, or a folder health report |
| `pin` | pin one incident as a failure contract in `contracts/` |
| `prove` | the CI check over the pinned contracts |
| `init` | wire the checks and the CI workflow into a repo |

Exit codes: 0 pass, 1 a failure was found, 2 refused (`ok: false`).

## License

MIT.
