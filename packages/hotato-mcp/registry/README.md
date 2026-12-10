# MCP registry listings

Listing metadata for the hotato MCP server, one file per registry. These files
are the source for a submission; nothing here is submitted automatically.

| Registry | File | Where it goes |
|---|---|---|
| Official MCP registry | `server.json` (repository root) | `.github/workflows/mcp-registry.yml`, after each PyPI publish |
| Glama | `glama.json` and `Dockerfile` (repository root) | Glama reads `glama.json` to let a listed maintainer claim the server, and builds the `Dockerfile` into the release it runs and scans |
| Smithery | `smithery.yaml` | repository root, or the base directory set in the Smithery project |
| mcp.so | `mcp-so.json` | the fields of the mcp.so submit form |

The registry entries start `uvx --from hotato hotato-mcp`; the Glama image
runs the same server from this checkout (`docker run -i --rm hotato-mcp`).
`scripts/sync_version.py`
moves their versions with each release; `tests/test_agent_layer.py` keeps the
`tools` list in `mcp-so.json` equal to `hotato.mcp_server.TOOL_NAMES`.
