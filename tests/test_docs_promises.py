"""What the docs promise beyond command syntax: the files the CI guide's commands write,
the commands the generated reference lists, what the SDK guide says a function returns,
and the Python names docs/VERSIONING.md covers."""
import dataclasses
import os
import re
import shlex
import sys

import hotato
from hotato import cli, sdk
from tests._hang import run_process

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _doc(name):
    with open(os.path.join(ROOT, "docs", name), encoding="utf-8") as fh:
        return fh.read()


def test_the_ci_guides_first_commands_write_what_it_says(tmp_path):
    text = _doc("CI.md")
    part = text[text.index("## See a finding, then add the gate"):]
    part = part[:part.index("\n## ", 5)]
    commands = [line for block in re.findall(r"```bash\n(.*?)```", part, re.S)
                for line in block.splitlines() if line.startswith("hotato ")]
    assert commands == ["hotato check --demo", "hotato init starter --stack generic --out ."]
    env = dict(os.environ, HOTATO_NO_BROWSER="1", PYTHONPATH=os.pathsep.join(
        [os.path.join(ROOT, "src"), os.environ.get("PYTHONPATH", "")]))

    def files():
        return {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}

    for command in commands:
        done = run_process([sys.executable, "-m", "hotato", *shlex.split(command)[1:]],
                              cwd=tmp_path, env=env, capture_output=True, text=True)
        assert done.returncode == 0, done.stdout + done.stderr
        if "--demo" in command:
            named = set(re.search(r"```text\n(.*?)```", part, re.S).group(1).split())
            assert files() == named
    rows = re.findall(r"^\| `([^`]+)` \| ", part, re.M)
    made = files() - named
    assert {r for r in rows if not any(f == r or (r.endswith("/") and f.startswith(r))
                                       for f in made)} == set(), "named in the guide, not written"
    assert {f for f in made if not any(f == r or (r.endswith("/") and f.startswith(r))
                                       for r in rows)} == set(), "written, not named in the guide"
    workflow = (tmp_path / ".github/workflows/hotato-contracts.yml").read_text(encoding="utf-8")
    gate = re.search(r"`(hotato contract verify [^`]+)`", part).group(1)
    assert gate in workflow
    for event in ("push:", "pull_request:", "schedule:"):
        assert f"\n  {event}\n" in workflow


def _removed(commands):
    for c in commands:
        if "removed" in c:
            yield c["name"]
        yield from _removed(c.get("subcommands") or [])


def test_the_command_reference_lists_no_removed_command():
    gone = set(_removed(cli.build_capability_manifest(entry_points=False)["subcommands"]))
    assert "contract inspect" in gone     # the manifest marks them
    text = _doc("CLI.md")
    listed = set(re.findall(r"`([^`]+)`", " ".join(re.findall(r"^Subcommands: .*$", text, re.M))))
    listed |= set(re.findall(r"^## hotato (.+)$", text, re.M))
    assert not gone & listed


def test_the_sdk_guide_names_the_result_verify_contracts_returns():
    row = next(x for x in _doc("SDK.md").splitlines() if x.startswith("| `verify_contracts` |"))
    assert "`hotato contract verify DIR`" in row
    fields = {f.name for f in dataclasses.fields(sdk.ContractVerifyResult)}
    assert {"count", "results", "summary"} <= fields and not {"lanes", "overall"} & fields


def test_versioning_names_the_stable_python_names():
    text = _doc("VERSIONING.md")
    part = text[text.index("`hotato.__all__`"):text.index("No other Python name")]
    assert set(re.findall(r"`(\w+)`", part)) == set(hotato.__all__)
