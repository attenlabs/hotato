"""Docs-to-runtime exit-code binding.

Regression guard for the 1.9.0-era README defect: the Quickstart said
``start --demo`` "exits `1`" while the command exits 0 by design; the gate
that exits 1 is ``hotato contract verify contracts/``. These tests hold
surfaces that narrate an exit code to the exit code the runtime produces, so
this class of drift reddens CI instead of shipping.
"""

import os
import re
from importlib import resources

from hotato import cli, fixture

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def _quickstart(text):
    m = re.search(r"(?ms)^## Quickstart$(.*?)^## ", text)
    assert m, "no ## Quickstart section found"
    return m.group(1)


def test_quickstart_never_attributes_exit_one_to_the_demo():
    """The shipped falsehood: 'scores the two bundled demo calls and exits
    `1`'. Any exit-1 claim inside Quickstart must sit on a line about the
    gate, never on a line about the demo."""
    for rel in ("README.md", "README.pypi.md"):
        for line in _quickstart(_read(rel)).splitlines():
            if re.search(r"exits? `?1`?", line):
                assert "demo" not in line.lower(), (
                    f"{rel} Quickstart attributes exit 1 to the demo; "
                    "`start --demo` exits 0 by design (the exit-1 gate is "
                    "`hotato contract verify contracts/`)"
                )


def test_one_unscorable_contract_among_good_ones_is_documented(
        tmp_path, monkeypatch):
    """BAD-CALL-TO-CI.md said `prove` exits 1 when *no* contract can be scored,
    which reads as if one unscorable contract beside good ones still passed."""
    audio = str(resources.files("hotato").joinpath(
        "data", "audio", "01-hard-interruption.example.wav"))
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    # The agent is talking at 2.40 (scorable, yields); it is not yet at 0.10.
    create = ["contract", "create", "--stereo", audio, "--expect", "yield",
              "--out", str(contracts)]
    assert cli._dispatch(create + ["--id", "good", "--onset", "2.40"]) == 0

    # `create` refuses an unscorable event, so switch that refusal off to get
    # the bundle; `verify` below still scores it for itself.
    real = fixture._validate_created

    def accept_any(*args, **kwargs):
        result = real(*args, **kwargs)
        for event in result["events"]:
            event["scorable"] = True
        return result

    with monkeypatch.context() as patch:
        patch.setattr(fixture, "_validate_created", accept_any)
        assert cli._dispatch(
            create + ["--id", "unscorable", "--onset", "0.10"]) == 0
    out = tmp_path / "proof"
    assert cli._dispatch(
        ["prove", "--contracts", str(contracts), "--out", str(out)]) == 1
    with open(out / "proof.json", encoding="utf-8") as fh:
        proof = fh.read()
    assert '"passed": 1' in proof and '"failed": 1' in proof

    page = " ".join(_read("docs/BAD-CALL-TO-CI.md").split())
    assert "when any contract cannot be scored" in page
    assert "when no contract can be scored" not in page


