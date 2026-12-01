# MCP registry listings

Listing metadata for the hotato MCP server, one file per registry. These files
are the source for a submission; nothing here is submitted automatically.

| Registry | File | Where it goes |
|---|---|---|
| Official MCP registry | `server.json` (repository root) | published by the release workflow |
| Glama | `glama.json` | repository root of the listed repo; `maintainers` holds the GitHub logins allowed to manage the listing |
| Smithery | `smithery.yaml` | repository root, or the base directory set in the Smithery project |
| mcp.so | `mcp-so.json` | the fields of the mcp.so submit form |

All of them start the same command:

```bash
uvx --from "hotato[mcp]" hotato-mcp
```

`tests/test_agent_native.py` keeps the version in `smithery.yaml` and
`mcp-so.json` equal to the hotato release, and the `tools` list in
`mcp-so.json` equal to the tools the server registers
(`hotato.mcp_server.TOOL_NAMES`).
