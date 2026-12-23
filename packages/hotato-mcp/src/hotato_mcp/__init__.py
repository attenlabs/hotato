"""hotato-mcp: runs hotato's MCP server (stdio). All behaviour lives in hotato."""

# The hotato release number; scripts/sync_version.py moves it with each release.
__version__ = "2.11.1"


def main(argv=None) -> int:
    from hotato.mcp_server import main as _main

    return _main(argv)
