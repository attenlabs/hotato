"""Phase-2 2.1: the deterministic scripted-caller simulator.

Pins the honesty invariants that are the point of the slice:

* a SEEDED REPLAY is byte-identical (render + run_scripted content-hash equal for
  a fixed (scenario, seed); two runs identical) and different seeds differ ONLY
  where the scenario allows it (probabilistic backchannels), never in the
  scripted turns;
* origin.kind == "simulated" on EVERY produced conversation (render + manifest),
  never 'real' and never merged into a real bucket;
* a bad simulation is SIMULATOR_INVALID, NEVER an agent PASS/FAIL;
* expand() is fully deterministic (count + per-run seeds; two expansions match);
* reliability reports pass@1 / pass@k / pass^k correctly (all-pass + some-fail),
  with pass^k == pass@1 for the deterministic caller;
* a simulated conversation scored by the existing assert layer stays labelled
  simulated with no overall_score;
* the `hotato simulate` CLI produces an artifact `hotato conversation verify`
  accepts.
"""

import json

import pytest

from hotato import assert_ as A
from hotato import conversation as CV
from hotato import simulate as SIM


def _scenario(**over):
    doc = {
        "kind": "hotato.scenario", "version": 1, "id": "refund-basic",
        "goal": {"type": "get_refund", "target": "order A-1001"},
        "facts": {"order_id": "A-1001"},
        "caller": {
            "script": [
                {"say": "Hi, my order A-1001 arrived damaged and I want a refund."},
                {"when_agent_asks": "order_id", "say": "It is A-1001."},
                {"say": "Please send the refund to my card."},
            ],
            "behavior": {
                "speaking_rate": 1.0,
                "interruptions": [{"trigger": "greeting", "offset_ms": 800}],
                "backchannels": {"probability": 0.5},
            },
        },
        "environment": {"noise": "clean", "locale": "en-US"},
        "variation_matrix": {
            "locale": ["en-US", "es-ES"],
            "speaking_rate": [0.9, 1.1],
            "noise": ["clean", "cafe"],
            "repetitions": 2,
        },
        "seed": 7,
    }
    doc.update(over)
    return doc


def _write_scenario(tmp_path, doc, name="s.json"):
    p = tmp_path / name
    p.write_text(json.dumps(doc), encoding="utf-8")
    return str(p)


# --------------------------------------------------------------------------
# byte-stability: a seeded replay is byte-identical
# --------------------------------------------------------------------------

def test_render_byte_stable_for_fixed_seed():
    doc = _scenario()
    a = SIM.render(doc, 11)
    b = SIM.render(doc, 11)
    assert a["content_hash"] == b["content_hash"]
    # the full transcript + trace are identical, not just the hash
    assert a["transcript"] == b["transcript"]
    assert a["trace"] == b["trace"]


def test_run_scripted_writes_byte_identical_transcript_for_fixed_seed(tmp_path):
    doc = _scenario()
    m1 = SIM.run_scripted(doc, 5, out_dir=str(tmp_path / "one"),
                          created_at="2026-07-12T00:00:00Z")
    m2 = SIM.run_scripted(doc, 5, out_dir=str(tmp_path / "two"),
                          created_at="2026-07-12T00:00:00Z")
    t1 = (tmp_path / "one" / "transcript.json").read_bytes()
    t2 = (tmp_path / "two" / "transcript.json").read_bytes()
    assert t1 == t2
    # the transcript sha256 bound in the manifest IS the render content_hash
    assert m1["artifacts"]["transcript"]["sha256"] == \
        m2["artifacts"]["transcript"]["sha256"]
    assert m1["artifacts"]["transcript"]["sha256"] == SIM.render(doc, 5)["content_hash"]


def test_different_seeds_differ_only_where_scenario_allows():
    doc = _scenario()  # backchannel probability 0.5 -> seed-dependent
    a = SIM.render(doc, 1)
    b = SIM.render(doc, 2)

    def scripted(r):
        return [s for s in r["transcript"]["segments"] if s["kind"] == "scripted"]

    # the scripted turns (the allowed-invariant part) are identical across seeds
    assert scripted(a) == scripted(b)
    # ... but the whole transcript differs somewhere (the backchannels the
    # scenario's behavior explicitly allows to vary)
    assert a["transcript"] != b["transcript"]
    bc_a = [s for s in a["transcript"]["segments"] if s["kind"] == "backchannel"]
    bc_b = [s for s in b["transcript"]["segments"] if s["kind"] == "backchannel"]
    assert bc_a != bc_b


def test_probability_zero_is_seed_invariant():
    # with no probabilistic behavior, EVERY seed produces the same bytes
    doc = _scenario()
    doc["caller"]["behavior"]["backchannels"] = {"probability": 0.0}
    assert SIM.render(doc, 1)["content_hash"] == SIM.render(doc, 999)["content_hash"]


# --------------------------------------------------------------------------
# origin.kind == simulated EVERYWHERE (never real, never a real bucket)
# --------------------------------------------------------------------------

def test_render_origin_is_simulated():
    r = SIM.render(_scenario(), 3)
    assert r["origin"]["kind"] == "simulated"
    sim = r["origin"]["simulator"]
    assert sim == {"model_id": "scripted", "scenario_id": "refund-basic", "seed": 3}


def test_manifest_origin_is_simulated(tmp_path):
    m = SIM.run_scripted(_scenario(), 3, out_dir=str(tmp_path),
                         created_at="2026-07-12T00:00:00Z")
    assert m["origin"]["kind"] == "simulated"
    assert m["origin"]["simulator"]["model_id"] == "scripted"
    # the manifest structurally validates as a conversation.v1
    CV.validate_conversation_doc(m)


def test_write_artifact_refuses_non_simulated_origin(tmp_path):
    r = SIM.render(_scenario(), 3)
    r = dict(r)
    r["origin"] = {"kind": "real"}  # tamper: try to mint a real conversation
    with pytest.raises(ValueError, match="simulated"):
        SIM.write_artifact(r, str(tmp_path), created_at="2026-07-12T00:00:00Z")


# --------------------------------------------------------------------------
# SIMULATOR_INVALID (never an agent PASS/FAIL)
# --------------------------------------------------------------------------

def test_faithful_simulation_validates_ok():
    doc = _scenario()
    v = SIM.validate_simulation(doc, SIM.render(doc, 4))
    assert v["ok"] is True and v["status"] == "ok"
    assert v["checks"]["caller_only"] and v["checks"]["perturbation_applied"]


def test_script_that_violates_its_facts_is_simulator_invalid():
    # facts declare order_id A-1001 but the script only ever says A-9999: the
    # produced conversation violates the scenario's own ground-truth.
    doc = _scenario(
        facts={"order_id": "A-1001"},
        caller={"script": [{"say": "My order A-9999 is broken."}],
                "behavior": {"backchannels": {"probability": 0.0}}},
    )
    v = SIM.validate_simulation(doc, SIM.render(doc, 1))
    assert v["ok"] is False
    assert v["status"] == SIM.SIMULATOR_INVALID
    assert "order_id" in v["reason"] and "A-1001" not in v["reason"]


def test_agent_turn_is_simulator_invalid():
    # a rendering that put words in the agent's mouth (solved the task for it)
    # is SIMULATOR_INVALID, never an agent PASS/FAIL
    doc = _scenario()
    r = SIM.render(doc, 1)
    r = json.loads(json.dumps(r))
    r["transcript"]["segments"].append(
        {"role": "agent", "text": "Your refund is issued.", "start": 99.0,
         "end": 100.0, "kind": "scripted"})
    v = SIM.validate_simulation(doc, r)
    assert v["ok"] is False and v["status"] == SIM.SIMULATOR_INVALID
    assert "agent" in v["reason"]


def test_missing_declared_interruption_is_simulator_invalid():
    doc = _scenario()
    r = SIM.render(doc, 1)
    r = json.loads(json.dumps(r))
    r["trace"]["spans"] = [s for s in r["trace"]["spans"]
                           if s["type"] != "caller_barge_in"]
    v = SIM.validate_simulation(doc, r)
    assert v["ok"] is False and v["status"] == SIM.SIMULATOR_INVALID
    assert "perturbation" in v["reason"]


def test_backchannel_when_probability_zero_is_simulator_invalid():
    doc = _scenario()
    doc["caller"]["behavior"]["backchannels"] = {"probability": 0.0}
    r = SIM.render(doc, 1)  # renders zero backchannels honestly
    r = json.loads(json.dumps(r))
    # inject a backchannel the behavior forbids
    r["trace"]["spans"].append({"type": "backchannel", "start_sec": 1.0, "end_sec": 1.3})
    v = SIM.validate_simulation(doc, r)
    assert v["ok"] is False and v["status"] == SIM.SIMULATOR_INVALID


# --------------------------------------------------------------------------
# expand(): deterministic count + per-run seeds
# --------------------------------------------------------------------------

def test_expand_count_matches_matrix_cross_product():
    doc = _scenario()  # 2 locale x 2 rate x 2 noise x 1 behavior x 2 reps = 16
    runs = SIM.expand(doc)
    assert len(runs) == 2 * 2 * 2 * 1 * 2
    assert all(r["scenario_id"] == "refund-basic" for r in runs)


def test_expand_is_deterministic():
    doc = _scenario()
    a = SIM.expand(doc)
    b = SIM.expand(doc)
    assert [r["seed"] for r in a] == [r["seed"] for r in b]
    assert [r["variation"] for r in a] == [r["variation"] for r in b]
    # no two variation cells collide by construction (distinct tuples)
    assert len({tuple(sorted(r["variation"].items())) for r in a}) == len(a)


def test_expand_matrix_less_scenario_yields_one_run():
    doc = {
        "kind": "hotato.scenario", "version": 1, "id": "single",
        "goal": {"type": "ask", "target": "hours"},
        "caller": {"script": [{"say": "When do you open?"}]},
    }
    runs = SIM.expand(doc)
    assert len(runs) == 1


def test_expand_base_seed_shifts_derived_seeds():
    doc = _scenario()
    s0 = [r["seed"] for r in SIM.expand({**doc, "seed": 0})]
    s1 = [r["seed"] for r in SIM.expand({**doc, "seed": 1})]
    assert s0 != s1  # the base seed folds into every per-run seed


# --------------------------------------------------------------------------
# reliability: pass@1 / pass@k / pass^k
# --------------------------------------------------------------------------

def test_reliability_all_pass():
    rel = SIM.reliability([True, True, True, True])
    assert rel["pass_at_1"] == 1.0
    assert rel["pass_at_k"] == 1.0
    assert rel["pass_caret_k"] == 1.0
    # for the deterministic caller pass^k == pass@1 (honest, not fabricated)
    assert rel["pass_caret_k"] == rel["pass_at_1"]
    assert rel["n"] == 4 and rel["passes"] == 4


def test_reliability_some_fail():
    rel = SIM.reliability([True, True, False, True])
    assert rel["pass_at_1"] == pytest.approx(0.75)
    assert rel["pass_at_k"] == 1.0  # at least one passed
    assert rel["pass_caret_k"] == 0.0  # not all passed
    assert rel["ci"]["low"] <= 0.75 <= rel["ci"]["high"]


def test_reliability_all_fail_and_empty():
    rel = SIM.reliability([False, False])
    assert rel["pass_at_1"] == 0.0 and rel["pass_at_k"] == 0.0
    assert rel["pass_caret_k"] == 0.0
    empty = SIM.reliability([])
    assert empty["n"] == 0 and empty["ci"] is None


def test_reliability_accepts_verdict_dicts():
    doc = _scenario()
    runs = SIM.expand(doc)[:3]
    verdicts = [SIM.validate_simulation(r["scenario"], SIM.render(r["scenario"], r["seed"]))
                for r in runs]
    rel = SIM.reliability(verdicts)
    # every scripted run is a faithful (valid) simulation -> pass^k == pass@1 == 1
    assert rel["pass_caret_k"] == 1.0 == rel["pass_at_1"]


# --------------------------------------------------------------------------
# scored by the existing assert layer: stays simulated, no overall_score
# --------------------------------------------------------------------------

def test_simulated_conversation_scored_by_assert_layer_stays_simulated():
    doc = _scenario()
    r = SIM.render(doc, 7)
    ctx = A.build_context(transcript=r["transcript"]["segments"],
                          spans=r["trace"]["spans"])
    env = A.run_assertions(
        {"version": 1,
         "assertions": [{"id": "asked-refund", "kind": "phrase",
                         "regex": "refund", "role": "caller"}],
         "inconclusive_policy": "report"},
        ctx, inconclusive_policy="report")
    assert env["results"][0]["status"] == "PASS"
    # the artifact stays labelled simulated, and NOTHING blended it into a score
    assert r["origin"]["kind"] == "simulated"
    assert "overall_score" not in json.dumps(env)


# --------------------------------------------------------------------------
# CLI: `hotato simulate` produces an artifact `conversation verify` accepts
# --------------------------------------------------------------------------


def every_run_simulated(payload):
    return all(r["origin_kind"] == "simulated" for r in payload["runs"])




def _booking(*rules):
    return _scenario(variation_matrix={}, agent_mock={'tools': [
        {'name': 'find'}, {'name': 'book', 'arguments': {'slot': 'B-42', 'seats': 2}},
        {'name': 'book', 'arguments': {'slot': 'C-10'}, 'error': 'busy'}]},
        mock_backend={'state': {'booking': {'open': True}}, 'on_call': {
            'book': {'booking': {'slot': {'$arg': 'slot'}, 'open': False,
                                  'details': {'tickets': [{'paid': None}]}}}}},
        assertions={'version': 1, 'assertions': [dict(id=f'check{i}', **rule)
                                                for i, rule in enumerate(rules)]})


@pytest.mark.parametrize('rule,ok', [
    ({'name': 'find'}, True), ({'name': 'refund'}, False),
    ({'name': 'refund', 'count': 0}, True), ({'name': 'find', 'count': 0}, False),
    ({'name': 'book', 'count': 2}, True), ({'name': 'book', 'count': 1}, False),
    ({'name': 'book', 'count': {'min': 1, 'max': 2}}, True),
    ({'name': 'book', 'count': {'max': 1}}, False),
    ({'require_order': ['find', 'book', 'book']}, True),
    ({'require_order': ['book', 'find']}, False),
    ({'name': 'book', 'args_match': {'slot': '^B-'}, 'count': 1}, True),
    ({'name': 'book', 'args_match': {'slot': '^B-'}, 'count': 2}, False),
    ({'name': 'book', 'args_equal': {'seats': 2, 'slot': 'B-42'}}, True),
    ({'name': 'book', 'args_equal': {'seats': 2}}, False),
    ({'name': 'book', 'args_subset': {'seats': 2}}, True),
    ({'name': 'book', 'args_subset': {'seats': 3}}, False),
])
def test_inline_tool_checks(tmp_path, capsys, rule, ok):
    from hotato import cli
    path = _write_scenario(tmp_path, _booking(dict(kind='tool_call', **rule)))
    assert cli.main(['simulate', path, '--format', 'json']) == int(not ok)
    data = json.loads(capsys.readouterr().out)
    assert data['invalid_count'] == 0 and data['reliability']['pass_at_1'] == int(ok)
    result, = data['runs'][0]['assertions']['results']
    assert result['status'] == ('PASS' if ok else 'FAIL')
    assert result['label'] == 'measured' and result['deterministic']
    if 'require_order' in rule:
        assert result['actual']['order'] == ['find', 'book', 'book']
    else:
        assert 'count' in result['expected'] and 'count' in result['actual']


def test_inline_state_failed_attempt_and_missing_vs_null(tmp_path, capsys):
    from hotato import cli
    doc = _booking(*[dict(kind='state', resource='booking', expect=e) for e in [
        {'slot': 'B-42', 'open': False, '$.details.tickets[0].paid': None},
        {'slot': 'C-10'}, {'details.tickets[1].paid': None}, {'open': 0}]])
    path = _write_scenario(tmp_path, doc)
    assert cli.main(['simulate', path]) == 1
    text = capsys.readouterr().out
    assert 'measured' in text and 'expected=' in text and 'actual=' in text
    doc['variation_matrix'] = {'repetitions': 3}
    summary = SIM.run_matrix(doc, max_workers=3)
    assert summary == SIM.run_matrix(doc, max_workers=1)
    assert summary['exit_code'] == 1 and summary['counts']['scored'] == 3
    for run in summary['runs']:
        results = run['assertions']['results']
        assert [r['status'] for r in results] == ['PASS', 'FAIL', 'FAIL', 'FAIL']
        assert results[0]['actual'] == results[0]['expected']
        assert results[1]['actual'] == {'slot': 'B-42'}
        assert results[2]['actual'] == {}
    assert doc['mock_backend']['state'] == {'booking': {'open': True}}


@pytest.mark.parametrize('bad,field', [
    ({'kind': 'tool_call', 'name': 'book', 'args_match': {'id': '['}}, 'args_match'),
    ({'kind': 'tool_call', 'name': 'book', 'count': {'min': 2, 'max': 1}}, 'count'),
    ({'kind': 'tool_call', 'name': 'book', 'count': -1}, 'count'),
    ({'kind': 'tool_call', 'require_order': ['book', '']}, 'require_order'),
    ({'kind': 'tool_call', 'name': 'book', 'args_equal': []}, 'args_equal'),
    ({'kind': 'state', 'resource': 'booking', 'expect': {'$.rows[-1]': 1}}, 'path'),
])
def test_inline_bad_declaration_refused(tmp_path, capsys, bad, field):
    from hotato import cli
    path = _write_scenario(tmp_path, _booking(bad))
    assert cli.main(['simulate', path]) == 2
    assert field in capsys.readouterr().err


def test_inline_state_is_not_a_spoken_or_static_claim(tmp_path, capsys):
    from hotato import cli
    doc = _booking(dict(kind='state', resource='booking', expect={'slot': 'B-42'}))
    doc['agent_mock']['tools'] = []
    doc['caller']['script'] = [{'say': 'I booked slot B-42'}]
    assert cli.main(['simulate', _write_scenario(tmp_path, doc)]) == 1
    doc['mock_backend']['on_call']['book']['booking']['slot'] = {'$arg': []}
    assert cli.main(['simulate', _write_scenario(tmp_path, doc)]) == 2
    assert '$arg' in capsys.readouterr().err


def test_inline_plus_conversation_test_checks_last_successful_update():
    doc = _booking(dict(kind='state', resource='booking', expect={'slot': 'D-11'}))
    doc['agent_mock']['tools'].append({'name': 'book', 'arguments': {'slot': 'D-11'}})
    ct = {'version': 1, 'kind': 'hotato.conversation-test', 'id': 'book', 'agent': 'a',
          'assertions': {'deterministic': [{'id': 'tries', 'kind': 'tool_call',
                                            'name': 'book', 'count': 3}]}}
    result = SIM.run_matrix(doc, conversation_test=ct)
    assert result['exit_code'] == 0
    assert result['runs'][0]['score']['summary']['pass'] == 2


def test_inline_yaml_and_premature_call(tmp_path, capsys):
    from hotato import cli
    path = tmp_path / 'order.yaml'
    path.write_text('''kind: hotato.scenario
version: 1
id: order
goal: {type: book, target: B-42}
caller:
  script:
    - say: Book B-42
agent_mock:
  tools:
    - name: book
      arguments: {seat: B-42}
    - name: find
    - name: book
      arguments: {seat: B-43}
mock_backend:
  on_call:
    book:
      booking:
        seat: {$arg: seat}
assertions:
  version: 1
  assertions:
    - id: flow
      kind: tool_call
      require_order: [find, book]
    - id: not-early
      kind: tool_call
      never_before: {tool: book, until: find}
    - id: after-book
      kind: tool_call
      never_before: {tool: find, until: book}
    - id: final
      kind: state
      resource: booking
      expect: {seat: B-43}
''')
    assert cli.main(['simulate', str(path), '--format', 'json']) == 1
    rules = json.loads(capsys.readouterr().out)['runs'][0]['assertions']['results']
    assert [r['status'] for r in rules] == ['PASS', 'FAIL', 'PASS', 'PASS']
    assert rules[1]['actual'] == {'order': ['book', 'find', 'book']}
