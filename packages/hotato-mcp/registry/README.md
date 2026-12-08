# MCP registry listings

Listing metadata for the hotato MCP server, one file per registry. These files
are the source for a submission; nothing here is submitted automatically.

| Registry | File | Where it goes |
|---|---|---|
| Official MCP registry | `server.json` (repository root) | `.github/workflows/mcp-registry.yml`, after each PyPI publish |
| Glama | `glama.json` | repository root of the listed repo |
| Smithery | `smithery.yaml` | repository root, or the base directory set in the Smithery project |
| mcp.so | `mcp-so.json` | the fields of the mcp.so submit form |

All of them start `uvx --from hotato hotato-mcp`. `scripts/sync_version.py`
moves their versions with each release; `tests/test_agent_layer.py` keeps the
`tools` list in `mcp-so.json` equal to `hotato.mcp_server.TOOL_NAMES`.
