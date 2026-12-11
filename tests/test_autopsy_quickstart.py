"""docs/AUTOPSY.md's "Quick start from your platform" names every stack
`hotato scan --from` pulls from, and each command line names the credential
variables that stack's pull resolves. The stacks and variables are read from
the code (capture.LIST_STACKS, capture.CONNECT_SPECS, healthcmd.HEALTH_LABELS),
so a stack added there without its doc line fails here.
"""

import pathlib
import re

from hotato import capture, healthcmd

ROOT = pathlib.Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "AUTOPSY.md"


def _quick_start():
    text = PAGE.read_text(encoding="utf-8")
    m = re.search(r"^## Quick start from your platform \(([^\n]+)\)\n(.*?)^## ",
                  text, re.MULTILINE | re.DOTALL)
    assert m, "AUTOPSY.md lost its platform quick start section"
    return m.group(1), m.group(2)


def test_every_scan_from_stack_is_a_list_stack():
    assert set(healthcmd.HEALTH_STACKS) <= set(capture.LIST_STACKS)


def test_heading_names_every_scan_from_stack():
    heading, _ = _quick_start()
    named = {s.strip() for s in heading.split(",")}
    want = {healthcmd.HEALTH_LABELS[s] for s in healthcmd.HEALTH_STACKS}
    assert named == want


def test_each_command_line_names_its_credential_variables():
    _, body = _quick_start()
    # Only the list entries carry a "#" note naming their credentials, so an
    # extra example such as `hotato scan --from vapi --since 30d` is not one.
    lines = {}
    for line in body.splitlines():
        m = re.match(r"hotato scan --from (\S+).*#", line)
        if m:
            assert m.group(1) not in lines, f"two list entries for {m.group(1)}"
            lines[m.group(1)] = line
    assert set(lines) == set(healthcmd.HEALTH_STACKS)
    for stack, line in lines.items():
        spec = capture.CONNECT_SPECS[stack]
        for field in spec["fields"]:
            assert spec["env"][field] in line, (stack, field, line)
        assert f"hotato connect {stack}" in line, line
