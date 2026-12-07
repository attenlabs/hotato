"""``hotato scenario generate --doc`` / ``--from-calls``: scenarios from a
customer's product docs and caller transcripts, offline and deterministic.

Pins: a doc capability records its source file and 1-based line on every
scenario built from it; verb-led markdown headings and stem-introduced bullet
lists are read one capability per item at their own line; prompt + docs is
byte-identical across two runs; a folder of transcripts gives one replay
scenario per distinct caller goal and reports which file repeated which; a
transcript with no caller turn, and no input at all, exit 2.
"""

import json

from hotato import scenario as SC
from hotato import scenario_gen as GEN

DOC = """\
# Fernwood Pharmacy phone line

Customers can track a delivery by phone.

## Cancel an order

Call us and the agent cancels it.

```
you can ignore code blocks
```

With the phone line, callers can:

- refill a prescription
- transfer a prescription from another pharmacy

The agent will always ask for the prescription number. The agent will never
give medical advice.
"""

PROMPT = ("You are the Fernwood phone assistant. You can book a vaccination "
          "appointment. Never quote prices.\n")


def _w(path, text):
    path.write_text(text, encoding="utf-8")
    return str(path)


def _caps_by_phrase(ext):
    return {c["phrase"]: c for c in ext["capabilities"]}


# --- docs ---------------------------------------------------------------------

def test_doc_capability_records_file_and_line():
    caps = _caps_by_phrase(GEN.extract_doc(DOC, "help.md"))
    cap = caps["track delivery by phone"]
    assert (cap["source_file"], cap["source_line"]) == ("help.md", 3)
    assert cap["source_sentence"] == "Customers can track a delivery by phone"


def test_verb_led_heading_is_a_capability():
    caps = _caps_by_phrase(GEN.extract_doc(DOC, "help.md"))
    assert caps["cancel order"]["source_line"] == 5
    # a heading that does not start with a lexicon verb is not one
    assert not any("fernwood" in p for p in caps)
    # fenced code is skipped
    assert not any("ignore" in p for p in caps)


def test_bullet_list_after_stem_colon_is_one_capability_per_bullet():
    caps = _caps_by_phrase(GEN.extract_doc(DOC, "help.md"))
    assert caps["refill prescription"]["source_line"] == 15
    assert caps["transfer prescription from another pharmacy"]["source_line"] == 16


def test_required_data_and_constraints_come_from_docs():
    e = GEN.extract_doc(DOC, "help.md")
    assert [d["key"] for d in e["required_data"]] == ["prescription_number"]
    assert e["refusals"] == ["give medical advice"]
    # "the agent will never ..." / "will always ask for ..." are not capabilities
    assert not any("advice" in c["phrase"] or c["verb"] == "ask"
                   for c in e["capabilities"])


def test_doc_scenarios_name_source_file_and_line():
    suite = GEN.generate_suite(None, docs=[("help.md", DOC)])
    for _, doc in suite["scenarios"]:
        SC.validate_scenario_doc(doc)
        gf = doc["generated_from"]
        assert gf["capability_source_file"] == "help.md"
        assert isinstance(gf["capability_source_line"], int)
        assert gf["inputs_sha256"] == suite["inputs_sha256"]
    lines = {d["generated_from"]["capability"]: d["generated_from"]["capability_source_line"]
             for _, d in suite["scenarios"]}
    assert lines["cancel order"] == 5


def test_prompt_only_generated_from_has_no_new_keys():
    gf = GEN.generate_suite(PROMPT)["scenarios"][0][1]["generated_from"]
    assert "capability_source_file" not in gf and "inputs_sha256" not in gf


# --- calls --------------------------------------------------------------------

def _calls_dir(tmp_path):
    d = tmp_path / "calls"
    d.mkdir()
    (d / "a.json").write_text(json.dumps([
        {"role": "agent", "text": "Fernwood Pharmacy, how can I help?", "start": 0.0, "end": 2.0},
        {"role": "caller", "text": "Hi, I'd like to cancel my order please.", "start": 2.5},
        {"role": "agent", "text": "Sure, what is the order number?", "start": 5.0, "end": 7.0},
        {"role": "caller", "text": "It is 4417 2290.", "start": 7.5},
    ]), encoding="utf-8")
    (d / "b.txt").write_text(
        "Agent: Hello, Fernwood Pharmacy.\n"
        "Caller: Hello, I want to cancel my order, I ordered by mistake.\n",
        encoding="utf-8")
    (d / "c.json").write_text(json.dumps({"segments": [
        {"speaker": "user", "text": "I need to book a flu shot appointment.", "start": 1.0},
        {"speaker": "assistant", "text": "Happy to help.", "start": 3.0, "end": 4.0},
    ]}), encoding="utf-8")
    (d / "notes.md").write_text("not a transcript", encoding="utf-8")
    return d


def test_from_calls_one_scenario_per_goal_and_reports_duplicates(tmp_path):
    calls = GEN.read_calls_dir(str(_calls_dir(tmp_path)))
    assert [n for n, _ in calls] == ["a.json", "b.txt", "c.json"]
    suite = GEN.generate_suite(None, calls=calls)
    docs = [d for _, d in suite["scenarios"]]
    assert len(docs) == 2
    assert [d["generated_from"]["source_file"] for d in docs] == ["a.json", "c.json"]
    for d in docs:
        SC.validate_scenario_doc(d)
        assert d["origin"] == "replay"
        assert d["generated_from"]["inferred_by"] == "hotato.prompt2tests.replay_call"
    dropped = [c for c in suite["calls"] if not c["kept"]]
    assert dropped == [{"file": "b.txt", "goal": "cancel order", "goal_key": "cancel-order",
                        "kept": False, "duplicate_of": "a.json"}]
    # caller timing is kept and PII is masked by the shared inference
    script = docs[0]["caller"]["script"]
    assert script[0]["at_s"] == 2.5
    assert "4417" not in json.dumps(docs[0])


# --- CLI ----------------------------------------------------------------------


