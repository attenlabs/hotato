# hotato-mcp

The [hotato](https://hotato.dev) MCP server under its own package name, so
`uvx hotato-mcp` works. It depends on `hotato[mcp]` and runs its server over
stdio. Setup for each client: https://hotato.dev/docs/mcp

```bash
claude mcp add hotato -- uvx hotato-mcp
```
