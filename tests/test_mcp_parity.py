"""The MCP scoring tool must preserve the exact core envelope and add its
uniform control fields, and the server must register the expected tool set: the
``voice_eval_run`` scorer plus the read/verify/propose and clone-scoped fleet
tools. The server is stdlib-only (hotato.mcp_protocol), so nothing here needs
the MCP SDK.
"""

import json

from hotato import mcp_server
from hotato.core import run_suite


def test_run_tool_envelope_matches_core():
    response = mcp_server._run_tool(suite="barge-in", stack="generic")
    control = {
        key: response.pop(key)
        for key in (
            "evidence_status", "refusal_reason", "artifact_digests",
            "pending_irreversible_action",
        )
    }
    via_tool = json.dumps(response, sort_keys=True)
    via_core = json.dumps(run_suite(suite="barge-in", stack="generic"), sort_keys=True)
    assert via_tool == via_core
    assert control["evidence_status"] == 2
    assert control["refusal_reason"] is None
    assert control["pending_irreversible_action"] is None
    assert len(control["artifact_digests"]) == 8
    assert all(len(digest) == 64 for digest in control["artifact_digests"])


def test_expected_tools_registered():
    server = mcp_server.build_server()
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {
        "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                  "io.modelcontextprotocol/clientCapabilities": {}}}})
    names = [t["name"] for t in reply["result"]["tools"]]

    # The expected inventory is read from the ONE canonical source of truth
    # (mcp_server.TOOL_NAMES) rather than re-listed here, so a tool added to the
    # server and its inventory stays covered without editing this test. The
    # scoring tool plus the read/verify/propose and clone-scoped fleet tools;
    # none deploys to production.
    expected = set(mcp_server.TOOL_NAMES)
    assert "voice_eval_run" in names, names
    assert len(names) == len(set(names)), names
    assert set(names) == expected, names
    assert set(server.tools) == expected


def test_initialize_reports_hotato_version():
    """serverInfo.version in the MCP initialize handshake (and the modern
    per-result serverInfo) must report hotato's application version."""
    from hotato import __version__ as hotato_version

    server = mcp_server.build_server()
    init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2024-11-05"}})["result"]
    assert init["serverInfo"]["name"] == "hotato"
    assert init["serverInfo"]["version"] == hotato_version
    found = server.handle({"jsonrpc": "2.0", "id": 2, "method": "server/discover"})["result"]
    info = found["_meta"]["io.modelcontextprotocol/serverInfo"]
    assert info["name"] == "hotato" and info["version"] == hotato_version
