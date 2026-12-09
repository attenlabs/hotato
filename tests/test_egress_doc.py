"""docs/EGRESS.md lists every module that can open a network path.

A static scan of ``src/hotato`` finds each module that imports a network
library, opens a socket, starts a server, or downloads model weights. Each one
must be named in the module column of docs/EGRESS.md, so a new network path
cannot land without the document (and its opt-in) being written down.
"""
from __future__ import annotations

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "hotato")
DOC = os.path.join(ROOT, "docs", "EGRESS.md")

# What makes a module a network path. Each pattern is a call or an import that
# talks to another machine, listens for one, or fetches model weights.
NETWORK = re.compile(
    r"^\s*(?:from|import)\s+(?:urllib\.request|urllib\.error|http\.client|http\.server|socketserver"
    r"|smtplib|ftplib|telnetlib|requests|httpx|aiohttp|websockets|socket)\b"
    r"|\bsocket\.(?:socket|create_connection|getaddrinfo)\("
    r"|\burllib\.request\b|\bsnapshot_download\b|\.from_pretrained\("
    r"|\bWhisperModel\(|\bKPipeline\(|import_module\(\s*[\"']livekit"
    r"|\bopentelemetry\.exporter\b|\b_cap(?:ture)?\._(?:http_get|http_post|download)",
    re.M,
)


def _modules():
    for base, _dirs, files in os.walk(SRC):
        for name in files:
            if name.endswith(".py"):
                path = os.path.join(base, name)
                yield os.path.relpath(path, SRC).replace(os.sep, "/")


def network_modules():
    found = set()
    for rel in _modules():
        with open(os.path.join(SRC, rel), encoding="utf-8") as fh:
            if NETWORK.search(fh.read()):
                found.add(rel)
    return found


def documented_modules():
    with open(DOC, encoding="utf-8") as fh:
        text = fh.read()
    names = set(re.findall(r"`((?:[a-z_]+/)*[a-z_]+\.py)`", text))
    # files outside the package (the Action's helper, this test) are not modules
    return {n for n in names if not n.startswith(("ci/", "tests/"))}


def test_every_network_module_is_listed_in_the_egress_doc():
    missing = sorted(network_modules() - documented_modules())
    assert not missing, (
        "these modules open or prepare a network path but docs/EGRESS.md does not "
        "name them (add a row with the flag that turns it on and its default): "
        + ", ".join(missing)
    )


def test_every_module_named_in_the_doc_exists():
    gone = sorted(m for m in documented_modules() if not os.path.exists(os.path.join(SRC, m)))
    assert not gone, "docs/EGRESS.md names modules that are not in the package: " + ", ".join(gone)


def test_the_scan_sees_a_known_network_module(tmp_path):
    assert "capture.py" in network_modules()
    assert NETWORK.search("import smtplib\n")
    assert not NETWORK.search("from urllib.parse import quote\n")
