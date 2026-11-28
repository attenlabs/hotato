"""hotato-mcp: runs hotato's MCP server (stdio). All behaviour lives in hotato."""


def main(argv=None) -> int:
    from hotato.mcp_server import main as _main

    return _main(argv)
