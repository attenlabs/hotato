"""hotato-mcp: runs hotato's MCP server (stdio). All behaviour lives in hotato."""

# Carries the hotato release number (tests/test_agent_native.py keeps it, this
# package's pyproject.toml and the root pyproject.toml in lockstep).
__version__ = "1.23.0"


def main(argv=None) -> int:
    from hotato.mcp_server import main as _main

    return _main(argv)
