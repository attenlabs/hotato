"""``hotato simulate --init`` / ``--example``: the onboarding path to a runnable
simulation from a fresh install.

The reported dead end: ``hotato scenario init`` writes a conversation-test file
that ``hotato simulate`` rejects (the two "scenario" concepts collide by name),
and the only runnable scenarios lived in ``examples/`` (NOT packaged). These
pins guarantee a new user has a working path:

* ``scenario.build_starter`` produces a MINIMAL valid ``hotato.scenario.v1`` doc
  that round-trips through the loader AND renders to a faithful (non
  SIMULATOR_INVALID) origin=simulated conversation, with no overall_score;
* the scenario bundled INSIDE the package (``--example``) is byte-identical to
  the builder and is reachable as an installed resource (ships in the wheel);
* ``simulate --init X && simulate X`` runs end to end and produces an
  origin=simulated artifact (exit 0);
* feeding a conversation-test doc to ``simulate`` raises an ACTIONABLE error that
  names both concepts and points at ``--init`` / ``--example`` (never the opaque
  ``'kind' must be 'hotato.scenario'``).
"""

import os

from hotato import conversation_test as CT
from hotato import scenario as SC
from hotato import simulate as SIM

# --- the builder + packaged example -----------------------------------------

def test_build_starter_round_trips_validates_and_renders_faithfully():
    text = SC.build_starter("demo")
    # loads + validates through the REAL loader, not just parses
    doc = SC.validate_scenario_doc(SC.parse_scenario(text))
    assert doc["kind"] == "hotato.scenario"
    assert doc["id"] == "demo"
    # the caller declares only its OWN turns; no overall_score anywhere
    assert doc["caller"]["script"]
    assert "overall_score" not in text
    # and it RENDERS to a faithful origin=simulated conversation (not just valid)
    rendered = SIM.render(doc, seed=int(doc.get("seed", 0)))
    assert rendered["origin"]["kind"] == "simulated"
    verdict = SIM.validate_simulation(doc, rendered)
    assert verdict["ok"], verdict


def test_build_starter_id_defaults_when_blank():
    doc = SC.validate_scenario_doc(SC.parse_scenario(SC.build_starter("")))
    assert doc["id"] == "demo"


def test_packaged_example_matches_builder_and_is_installed():
    path = SC.example_scenario_path()
    assert os.path.isfile(path), path
    with open(path, encoding="utf-8") as fh:
        on_disk = fh.read()
    # ONE source of truth: the packaged file is exactly build_starter's bytes
    assert on_disk == SC.build_starter(SC.EXAMPLE_SCENARIO_ID)
    doc = SC.load_scenario_file(path)
    assert doc["id"] == SC.EXAMPLE_SCENARIO_ID
    rendered = SIM.render(doc, seed=int(doc.get("seed", 0)))
    assert SIM.validate_simulation(doc, rendered)["ok"]


# --- the actionable error (collision resolution) ----------------------------

def test_conversation_test_doc_rejected_with_actionable_error():
    # the exact doc `hotato scenario init` writes -- fed to the scenario loader
    ct_text = CT.build_scenario_starter("myct")
    doc = SC.parse_scenario(ct_text)
    try:
        SC.validate_scenario_doc(doc)
        assert False, "expected ValueError on a conversation-test doc"
    except ValueError as exc:
        msg = str(exc)
    # names both concepts and points at the working path -- not the opaque form
    assert "conversation-test" in msg
    assert "--init" in msg
    assert "--example" in msg
    assert "SIMULATE.md" in msg



def test_generate_test_case_rejected_with_a_pointer_to_scenario_generate():
    # the kind `hotato generate --from-prompt` writes, fed to the scenario loader
    doc = {"kind": "hotato.test-case", "name": "refund", "goal": "get a refund"}
    try:
        SC.validate_scenario_doc(doc)
        assert False, "expected ValueError on a generate test-case doc"
    except ValueError as exc:
        msg = str(exc)
    assert "hotato generate" in msg
    assert "hotato test run" not in msg
    assert "hotato scenario generate" in msg

# --- the CLI end to end ------------------------------------------------------


