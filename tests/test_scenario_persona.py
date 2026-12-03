"""The OPTIONAL ``persona`` block on ``scenario.v1``.

Pinned here: a well-formed persona validates (Python validator and, when
``jsonschema`` is installed, the JSON Schema); every bad value raises
``ValueError`` and ``hotato simulate`` exits 2 on it; the persona pace is the
caller's default while an explicit behavior rate or a variation-matrix rate
wins; ``interruption: none`` cannot sit beside declared interruptions; there is
``noise`` is a mapping (kind, snr_db) that acts only on rendered audio; and a scenario
without a persona renders byte-identically.
"""

import copy
import json
from importlib import resources

import pytest

from hotato import cli
from hotato import scenario as SC
from hotato import simulate as SIM


def _base():
    return {
        "kind": "hotato.scenario",
        "version": 1,
        "id": "persona-basic",
        "goal": {"type": "get_refund", "target": "order A-1001"},
        "caller": {"script": [{"say": "Hi, I would like a refund please."}]},
        "seed": 0,
    }


def _with_persona(**fields):
    doc = _base()
    persona = {"name": "calm-caller", "version": 1}
    persona.update(fields)
    doc["persona"] = persona
    return doc


def test_full_persona_validates():
    doc = _with_persona(accent="general-american", speaking_rate=0.8,
                        interruption="occasional")
    norm = SC.validate_scenario_doc(doc)
    assert norm["persona"]["name"] == "calm-caller"


def test_full_persona_validates_against_json_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(resources.files("hotato").joinpath(
        "schema", "scenario.v1.json").read_text(encoding="utf-8"))
    jsonschema.validate(instance=_with_persona(
        accent="general-american", speaking_rate=0.8, interruption="frequent"),
        schema=schema)
    for bad in ({"version": 1}, {"name": "x", "version": 0},
                {"name": "x", "version": 1, "interruption": "always"},
                {"name": "x", "version": 1, "noise": "cafe"}):
        doc = _base()
        doc["persona"] = bad
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(instance=doc, schema=schema)


_BAD = [
    ("not-a-mapping", "persona"),
    ({"version": 1}, "persona.name"),
    ({"name": "", "version": 1}, "persona.name"),
    ({"name": 3, "version": 1}, "persona.name"),
    ({"name": "x"}, "persona.version"),
    ({"name": "x", "version": 0}, "persona.version"),
    ({"name": "x", "version": "1"}, "persona.version"),
    ({"name": "x", "version": True}, "persona.version"),
    ({"name": "x", "version": 1, "accent": ""}, "persona.accent"),
    ({"name": "x", "version": 1, "accent": 5}, "persona.accent"),
    ({"name": "x", "version": 1, "speaking_rate": 0}, "persona.speaking_rate"),
    ({"name": "x", "version": 1, "speaking_rate": -1.2}, "persona.speaking_rate"),
    ({"name": "x", "version": 1, "speaking_rate": "fast"}, "persona.speaking_rate"),
    ({"name": "x", "version": 1, "speaking_rate": float("inf")}, "persona.speaking_rate"),
    ({"name": "x", "version": 1, "speaking_rate": False}, "persona.speaking_rate"),
    ({"name": "x", "version": 1, "interruption": "always"}, "persona.interruption"),
    ({"name": "x", "version": 1, "interruption": 2}, "persona.interruption"),
    ({"name": "x", "version": 1, "noise": "cafe"}, "persona.noise must be a mapping"),
    ({"name": "x", "version": 1, "mood": "calm"}, "unknown field"),
    ({"name": "x", "version": 1, "overall_score": 1}, "overall_score"),
]


@pytest.mark.parametrize("persona,frag", _BAD)
def test_bad_persona_values_raise(persona, frag):
    doc = _base()
    doc["persona"] = persona
    with pytest.raises(ValueError, match=frag.replace(".", r"\.")):
        SC.validate_scenario_doc(doc)


@pytest.mark.parametrize("persona,frag", _BAD[:6] + _BAD[15:18])
def test_bad_persona_exits_2_on_simulate(tmp_path, capsys, persona, frag):
    doc = _base()
    doc["persona"] = persona
    path = tmp_path / "bad.scenario.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert cli.main(["simulate", str(path)]) == 2
    capsys.readouterr()


@pytest.mark.parametrize("rate", [10 ** 400, -(10 ** 400)])
def test_huge_integer_speaking_rate_exits_2_not_a_crash(tmp_path, capsys, rate):
    # a JSON integer too large for float() is a bad value, never OverflowError
    doc = _with_persona(speaking_rate=rate)
    with pytest.raises(ValueError, match="persona.speaking_rate"):
        SC.validate_scenario_doc(doc)
    path = tmp_path / "huge.scenario.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert cli.main(["simulate", str(path)]) == 2
    capsys.readouterr()


def test_interruption_none_contradicting_declared_interruptions_is_refused():
    doc = _with_persona(interruption="none")
    doc["caller"]["behavior"] = {
        "interruptions": [{"trigger": "greeting", "offset_ms": 300}]}
    with pytest.raises(ValueError, match="interruption"):
        SC.validate_scenario_doc(doc)
    doc["persona"]["interruption"] = "occasional"
    SC.validate_scenario_doc(doc)


def test_persona_speaking_rate_is_the_default_pace():
    norm = SC.validate_scenario_doc(_with_persona(speaking_rate=0.5))
    assert norm["caller"]["behavior"]["speaking_rate"] == 0.5
    slow = SIM.render(_with_persona(speaking_rate=0.5), 0)
    plain = SIM.render(_base(), 0)
    seg_slow = slow["transcript"]["segments"][0]
    seg_plain = plain["transcript"]["segments"][0]
    assert (seg_slow["end"] - seg_slow["start"]) > (seg_plain["end"] - seg_plain["start"])
    assert slow["perturbation"]["speaking_rate"] == 0.5


def test_explicit_behavior_rate_wins_over_persona():
    doc = _with_persona(speaking_rate=0.5)
    doc["caller"]["behavior"] = {"speaking_rate": 1.4}
    norm = SC.validate_scenario_doc(doc)
    assert norm["caller"]["behavior"]["speaking_rate"] == 1.4


def test_variation_matrix_rate_wins_and_expansion_stays_valid():
    doc = _with_persona(speaking_rate=0.5)
    doc["variation_matrix"] = {"speaking_rate": [0.9, 1.3]}
    runs = SIM.expand(SC.validate_scenario_doc(doc))
    rates = sorted(r["variation"]["speaking_rate"] for r in runs)
    assert rates == [0.9, 1.3]
    for r in runs:
        rendered = SIM.render(r["scenario"], r["seed"])
        assert rendered["perturbation"]["speaking_rate"] == r["variation"]["speaking_rate"]


def test_scenario_without_persona_is_byte_identical():
    doc = _base()
    before = SIM.render(copy.deepcopy(doc), 0)
    assert "persona" not in SC.validate_scenario_doc(doc)
    assert SIM.render(doc, 0)["content_hash"] == before["content_hash"]
    # a persona that declares only identity does not change the rendered bytes
    ident = SIM.render(_with_persona(accent="general-american"), 0)
    assert ident["content_hash"] == before["content_hash"]


def test_persona_fields_are_exported():
    # noise/channel/voice act only when the caller is rendered to audio
    # (hotato.simulate_audio); dtmf/ivr/barge_in also shape the transcript.
    assert SC.PERSONA_FIELDS == (
        "name", "version", "accent", "speaking_rate", "interruption",
        "voice", "noise", "channel", "dtmf", "ivr", "barge_in")
    assert SC.PERSONA_INTERRUPTION_STYLES == ("none", "occasional", "frequent")
