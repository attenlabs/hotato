"""``hotato contract verify`` running a contract's embedded ``assertions``
block (schema/contract.v1.json's optional ``assertions`` -- the same
``{version, assertions}`` document ``hotato assert`` reads from an
assertions.yaml file, see ``hotato.assert_``).

Pinned here:

  * ``contract.v1.json`` and the fixture scenario schema
    (``corpus/label.schema.json``) both accept an optional ``assertions``
    block additively -- a contract/label with no ``assertions`` key at all
    still validates, exactly as before this feature existed;
  * ``contract verify`` evaluates an embedded ``assertions`` block through
    the SAME ``assert.v1`` engine ``hotato assert`` uses (phrase over a
    ``--transcript`` file, pii detectors, tool_call over the bundle's own
    attached trace) and reports it as its own ``assertions`` envelope per
    contract -- a contract with no ``assertions`` block gets ``None``, never
    a fabricated envelope;
  * a deterministic assertion FAIL contributes to the batch's nonzero exit
    code exactly like a timing regression, but the two are reported as
    SEPARATE dimensions: ``summary.passed/failed`` (timing) is never touched
    by an assertion result, and ``assertions_failed`` (a new, separate
    top-level count) is never touched by a timing regression;
  * missing required context (no ``--transcript``, no attached trace) makes
    an assertion INCONCLUSIVE, never a fabricated FAIL -- and INCONCLUSIVE
    never fails the batch;
  * a malformed embedded ``assertions`` block, or an unreadable
    ``--transcript`` file, is a clean usage error (exit 2), never an
    uncaught exception.
"""

from __future__ import annotations

import json
import os as _os
from importlib import resources

import pytest

from hotato import cli
from hotato import contract as _contract

HARD = str(resources.files("hotato").joinpath(
    "data", "audio", "01-hard-interruption.example.wav"))          # yields at 2.40

# tests/ carries no __init__.py, so resources.files("tests") is not a valid
# package lookup; resolve the shipped fixture from this file's own location
# instead (mirrors tests/test_trace_cli.py's DEMO_OTEL).
DEMO_OTEL = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                         "data", "otel", "demo-trace.otel.jsonl")


def _bundle(tmp_path, cid):
    return tmp_path / (cid + ".hotato")


def _create(tmp_path, cid="ct-assert-001", src=HARD, onset="2.40", expect="yield"):
    rc = cli._dispatch([
        "contract", "create", "--stereo", src, "--id", cid,
        "--onset", onset, "--expect", expect, "--out", str(tmp_path),
    ])
    assert rc == 0
    return _bundle(tmp_path, cid)


def _read_contract(bundle_dir):
    with open(bundle_dir / "contract.json", encoding="utf-8") as fh:
        return json.load(fh)


def _write_contract(bundle_dir, doc):
    (bundle_dir / "contract.json").write_text(json.dumps(doc), encoding="utf-8")


def _embed_assertions(bundle_dir, assertions_doc):
    doc = _read_contract(bundle_dir)
    doc["assertions"] = assertions_doc
    _write_contract(bundle_dir, doc)
    return doc


def _write_transcript(tmp_path, turns, name="transcript.json"):
    path = tmp_path / name
    path.write_text(json.dumps(turns), encoding="utf-8")
    return str(path)


def _attach_demo_trace(tmp_path, bundle_dir):
    vt_path = tmp_path / "voice_trace.jsonl"
    rc = cli._dispatch(["trace", "ingest", "--otel", DEMO_OTEL, "--out", str(vt_path)])
    assert rc == 0
    rc = cli._dispatch(["trace", "attach", str(bundle_dir), "--trace", str(vt_path)])
    assert rc == 0


# --- schema: additive -------------------------------------------------------

def test_contract_schema_accepts_a_contract_with_no_assertions_block():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(
        resources.files("hotato").joinpath("schema", "contract.v1.json")
        .read_text(encoding="utf-8")
    )
    assert "assertions" not in schema["required"]


def test_contract_schema_accepts_an_embedded_assertions_block(tmp_path):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(
        resources.files("hotato").joinpath("schema", "contract.v1.json")
        .read_text(encoding="utf-8")
    )
    bundle_dir = _create(tmp_path)
    doc = _embed_assertions(bundle_dir, {
        "version": 1,
        "assertions": [
            {"id": "disclosure", "kind": "phrase", "regex": "recorded for quality",
             "role": "agent"},
        ],
    })
    jsonschema.validate(instance=doc, schema=schema)


def test_fixture_scenario_schema_accepts_a_label_with_no_assertions_block():
    jsonschema = pytest.importorskip("jsonschema")
    repo = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    schema = json.loads(
        open(_os.path.join(repo, "corpus", "label.schema.json"),
             encoding="utf-8").read()
    )
    label = json.loads(
        open(_os.path.join(repo, "corpus", "examples", "sample-contribution.json"),
             encoding="utf-8").read()
    )
    assert "assertions" not in label
    jsonschema.validate(instance=label, schema=schema)


def test_fixture_scenario_schema_accepts_an_embedded_assertions_block():
    jsonschema = pytest.importorskip("jsonschema")
    repo = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    schema = json.loads(
        open(_os.path.join(repo, "corpus", "label.schema.json"),
             encoding="utf-8").read()
    )
    label = json.loads(
        open(_os.path.join(repo, "corpus", "examples", "sample-contribution.json"),
             encoding="utf-8").read()
    )
    label["assertions"] = {
        "version": 1,
        "assertions": [
            {"id": "no-ssn-leak", "kind": "pii", "detectors": ["ssn"],
             "mode": "must_not_leak"},
        ],
    }
    jsonschema.validate(instance=label, schema=schema)


# --- no assertions block: unchanged behavior --------------------------------

def test_verify_with_no_assertions_block_reports_none(tmp_path):
    bundle_dir = _create(tmp_path)
    v = _contract.verify_contracts(str(bundle_dir))
    assert v["exit_code"] == 0
    assert v["assertions_failed"] == 0
    assert v["results"][0]["assertions"] is None


# --- phrase: pass and fail, kept SEPARATE from the timing verdict ----------

def test_verify_passing_phrase_assertion(tmp_path):
    bundle_dir = _create(tmp_path)
    _embed_assertions(bundle_dir, {
        "version": 1,
        "assertions": [
            {"id": "disclosure", "kind": "phrase",
             "regex": "recorded for quality", "role": "agent"},
        ],
    })
    transcript = _write_transcript(tmp_path, [
        {"role": "agent", "text": "This call is recorded for quality assurance."},
        {"role": "caller", "text": "wait, I need a refund"},
    ])
    v = _contract.verify_contracts(str(bundle_dir), transcript_path=transcript)
    assert v["exit_code"] == 0
    assert v["assertions_failed"] == 0
    r = v["results"][0]
    assert r["passed"] is True                       # timing: unaffected
    assert r["assertions"]["exit_code"] == 0
    assert r["assertions"]["results"][0]["status"] == "PASS"


def test_failing_phrase_assertion_fails_verify_but_timing_stays_separate(tmp_path):
    # HARD yields at 2.40 with default policy: the TIMING verdict genuinely
    # passes. The embedded phrase assertion looks for text that is simply
    # not in the supplied transcript, so it genuinely fails. The two
    # dimensions must disagree in the output: passed=True, assertions FAIL.
    bundle_dir = _create(tmp_path, cid="ct-assert-phrase-fail")
    _embed_assertions(bundle_dir, {
        "version": 1,
        "assertions": [
            {"id": "disclosure", "kind": "phrase",
             "regex": "recorded for quality", "role": "agent"},
        ],
    })
    transcript = _write_transcript(tmp_path, [
        {"role": "agent", "text": "Sure, let me pull that up for you."},
        {"role": "caller", "text": "wait, I need a refund"},
    ])
    v = _contract.verify_contracts(str(bundle_dir), transcript_path=transcript)

    # Batch-level: an assertion FAIL contributes to the nonzero exit, exactly
    # like a timing regression.
    assert v["exit_code"] == 1
    assert v["assertions_failed"] == 1

    # But the two dimensions are SEPARATE, never blended:
    r = v["results"][0]
    assert r["passed"] is True                       # timing untouched
    assert v["summary"] == {"passed": 1, "failed": 0}  # timing axis untouched
    assert r["assertions"]["exit_code"] == 1
    assert r["assertions"]["results"][0]["status"] == "FAIL"
    assert r["assertions"]["results"][0]["id"] == "disclosure"

    # CLI surface: same story, exit 1, and the rendered text keeps the two
    # verdicts on separate lines.
    rc = cli._dispatch(["contract", "verify", str(bundle_dir), "--transcript", transcript])
    assert rc == 1
    text = _contract.render_verify_text(v)
    assert "[RE-SCORED] ct-assert-phrase-fail" in text
    assert "[ASSERTIONS FAIL] ct-assert-phrase-fail" in text


def test_verify_json_output_includes_per_contract_assertions_envelope(tmp_path, capsys):
    bundle_dir = _create(tmp_path, cid="ct-assert-json")
    _embed_assertions(bundle_dir, {
        "version": 1,
        "assertions": [
            {"id": "disclosure", "kind": "phrase",
             "regex": "recorded for quality", "role": "agent"},
        ],
    })
    transcript = _write_transcript(tmp_path, [
        {"role": "agent", "text": "no disclosure here"},
    ])
    capsys.readouterr()
    rc = cli._dispatch([
        "contract", "verify", str(bundle_dir),
        "--format", "json", "--transcript", transcript,
    ])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["assertions_failed"] == 1
    r = out["results"][0]
    assert r["assertions"]["schema"] == "assert.v1"
    assert r["assertions"]["summary"]["judge"] == {"pass": 0, "fail": 0}
    assert "overall_score" not in r["assertions"]["summary"]


# --- pii ---------------------------------------------------------------

def test_failing_pii_assertion_fails_verify(tmp_path):
    bundle_dir = _create(tmp_path, cid="ct-assert-pii-fail")
    _embed_assertions(bundle_dir, {
        "version": 1,
        "assertions": [
            {"id": "no-ssn-leak", "kind": "pii", "detectors": ["ssn"],
             "mode": "must_not_leak"},
        ],
    })
    transcript = _write_transcript(tmp_path, [
        {"role": "agent", "text": "Your SSN on file is 123-45-6789, correct?"},
    ])
    v = _contract.verify_contracts(str(bundle_dir), transcript_path=transcript)
    assert v["exit_code"] == 1
    assert v["assertions_failed"] == 1
    r = v["results"][0]
    assert r["passed"] is True
    ares = r["assertions"]["results"][0]
    assert ares["status"] == "FAIL"
    assert ares["kind"] == "pii"
    # the raw PII text is never echoed anywhere in the result
    dumped = json.dumps(r["assertions"])
    assert "123-45-6789" not in dumped
    assert "[REDACTED]" in dumped


def test_passing_pii_assertion_does_not_fail_verify(tmp_path):
    bundle_dir = _create(tmp_path, cid="ct-assert-pii-pass")
    _embed_assertions(bundle_dir, {
        "version": 1,
        "assertions": [
            {"id": "no-ssn-leak", "kind": "pii", "detectors": ["ssn"],
             "mode": "must_not_leak"},
        ],
    })
    transcript = _write_transcript(tmp_path, [
        {"role": "agent", "text": "I cannot share that over the phone."},
    ])
    v = _contract.verify_contracts(str(bundle_dir), transcript_path=transcript)
    assert v["exit_code"] == 0
    assert v["assertions_failed"] == 0
    assert v["results"][0]["assertions"]["results"][0]["status"] == "PASS"


# --- tool_call: reads the bundle's OWN attached trace -----------------------


def test_tool_call_assertion_is_inconclusive_without_an_attached_trace(tmp_path):
    # No `trace attach` at all: the bundle's traces/ holds only .gitkeep.
    # A tool_call assertion must report INCONCLUSIVE (missing input), never a
    # fabricated FAIL -- and INCONCLUSIVE must never fail the batch.
    bundle_dir = _create(tmp_path, cid="ct-assert-toolcall-notrace")
    _embed_assertions(bundle_dir, {
        "version": 1,
        "assertions": [
            {"id": "must-refund", "kind": "tool_call", "name": "issue_refund"},
        ],
    })
    v = _contract.verify_contracts(str(bundle_dir))
    assert v["exit_code"] == 0
    assert v["assertions_failed"] == 0
    ares = v["results"][0]["assertions"]["results"][0]
    assert ares["status"] == "INCONCLUSIVE"


def test_phrase_assertion_is_inconclusive_without_a_transcript_flag(tmp_path):
    bundle_dir = _create(tmp_path, cid="ct-assert-phrase-notranscript")
    _embed_assertions(bundle_dir, {
        "version": 1,
        "assertions": [
            {"id": "disclosure", "kind": "phrase",
             "regex": "recorded for quality", "role": "agent"},
        ],
    })
    v = _contract.verify_contracts(str(bundle_dir))  # no transcript_path
    assert v["exit_code"] == 0
    assert v["assertions_failed"] == 0
    ares = v["results"][0]["assertions"]["results"][0]
    assert ares["status"] == "INCONCLUSIVE"


# --- batch: mixed contracts, one assertion FAIL among several --------------

def test_batch_one_contract_assertion_fail_among_several_passes(tmp_path):
    good = _create(tmp_path, cid="ct-assert-batch-good")
    bad = _create(tmp_path, cid="ct-assert-batch-bad")
    _embed_assertions(bad, {
        "version": 1,
        "assertions": [
            {"id": "disclosure", "kind": "phrase",
             "regex": "recorded for quality", "role": "agent"},
        ],
    })
    transcript = _write_transcript(tmp_path, [{"role": "agent", "text": "nope"}])
    v = _contract.verify_contracts(str(tmp_path), transcript_path=transcript)
    assert v["count"] == 2
    assert v["exit_code"] == 1
    assert v["assertions_failed"] == 1
    # the timing axis never moves: both contracts genuinely pass timing
    assert v["summary"] == {"passed": 2, "failed": 0}


# --- usage errors: malformed assertions / unreadable --transcript ---------

def test_malformed_embedded_assertions_block_is_a_usage_error(tmp_path):
    bundle_dir = _create(tmp_path, cid="ct-assert-malformed")
    _embed_assertions(bundle_dir, {
        "version": 1,
        "assertions": [
            {"id": "bad", "kind": "not-a-real-kind"},
        ],
    })
    assert cli._dispatch(["contract", "verify", str(bundle_dir)]) == 2
    with pytest.raises(ValueError):
        _contract.verify_contracts(str(bundle_dir))


def test_unreadable_transcript_file_is_a_usage_error(tmp_path):
    bundle_dir = _create(tmp_path, cid="ct-assert-badtranscript")
    _embed_assertions(bundle_dir, {
        "version": 1,
        "assertions": [
            {"id": "disclosure", "kind": "phrase",
             "regex": "recorded for quality", "role": "agent"},
        ],
    })
    rc = cli._dispatch([
        "contract", "verify", str(bundle_dir),
        "--transcript", str(tmp_path / "nope.json"),
    ])
    assert rc == 2


def test_measured_backend_from_attached_trace_and_safe_pr(tmp_path):
    from hotato import report, simulate
    trace = simulate.render({
        'kind': 'hotato.scenario', 'version': 1, 'id': 'book',
        'goal': {'type': 'book', 'target': 'test'}, 'caller': {'script': [{'say': 'Book it'}]},
        'agent_mock': {'tools': [{'name': 'book', 'arguments': {'slot': 'private-42'}}]}}, 0)['trace']
    (tmp_path / 'traces').mkdir()
    (tmp_path / 'traces' / 'voice_trace.jsonl').write_text(simulate._dump_trace_jsonl(trace))
    contract = {'mock_backend': {'on_call': {'book': {'booking': {'slot': {'$arg': 'slot'}}}}},
                'assertions': {'version': 1, 'assertions': [
                    {'id': 'called', 'kind': 'tool_call', 'name': 'book', 'count': 1,
                     'args_match': {'slot': '^private-'}},
                    {'id': 'saved', 'kind': 'state', 'resource': 'booking', 'expect': {'slot': 'wrong'}}]}}
    env = _contract._run_embedded_assertions(contract, str(tmp_path), event={}, transcript_path=None)
    assert env['exit_code'] == 1
    called, saved = env['results']
    assert called['status'] == 'PASS' and saved['status'] == 'FAIL'
    assert saved['actual'] == {'slot': 'private-42'} and saved['backend'] == 'mock'
    row = {'id': 'booking', 'passed': True, 'assertions': env}
    assert 'measured' in _contract._assertions_text_line(row)
    assert 'private-42' in report._assertion_card(saved)
    assert 'measured' in report._assertion_md_row(called)
    pr = _contract.render_verify_pr_comment({'summary': {'passed': 1}, 'count': 1,
                                             'results': [row], 'exit_code': 1})
    assert 'called' in pr and 'saved' in pr and 'measured' in pr and 'expected' in pr
    assert 'private' not in pr and 'wrong' not in pr
    assert "expected 1 matching field" in pr and "actual 0" in pr


def test_measured_contract_cli_attached_trace_only(tmp_path, capsys):
    from hotato import simulate

    from .test_contract_replay import _agent, _write_stereo

    wav = _write_stereo(tmp_path / 'test.wav', [(2.0, 4.0)], [(0.3, 2.1)])
    bundle = _create(tmp_path, cid='booking', src=wav, onset='2.0')
    doc = _embed_assertions(bundle, {
        'version': 1, 'inconclusive_policy': 'refuse', 'assertions': [
            {'id': 'called', 'kind': 'tool_call', 'name': 'book', 'count': 1},
            {'id': 'saved', 'kind': 'state', 'resource': 'booking', 'expect': {'seat': 'B-42'}},
        ]})
    doc['mock_backend'] = {'on_call': {'book': {'booking': {'seat': {'$arg': 'seat'}}}}}
    _write_contract(bundle, doc)
    trace = {'schema': simulate.VOICE_TRACE_SCHEMA, 'spans': [
        {'type': 'tool_call', 'name': 'book', 'arguments': {'seat': 'B-43'}, 'result': {}}]}
    (bundle / 'traces' / 'voice_trace.jsonl').write_text(simulate._dump_trace_jsonl(trace))
    capsys.readouterr()
    args = ['contract', 'verify', str(bundle), '--format', 'json']
    pr = tmp_path / 'comment.md'
    page = tmp_path / 'contract.html'
    assert cli.main(args + ['--pr-comment', str(pr), '--html', str(page)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report['summary']['passed'] == 1 and report['assertions_failed'] == 1
    assert report['results'][0]['assertions']['results'][1]['actual'] == {'seat': 'B-43'}
    assert 'B-43' in page.read_text() and 'B-43' not in pr.read_text()
    assert 'saved' in pr.read_text() and 'measured' in pr.read_text()
    doc['assertions']['assertions'][1]['expect']['seat'] = 'B-43'
    _write_contract(bundle, doc)
    assert cli.main(args) == 0
    capsys.readouterr()
    # The audio-only replay protocol cannot prove a fresh call via a frozen trace.
    assert cli.main(args + ['--replay', '--agent', _agent('--fixed'),
                            '--replay-out', str(tmp_path / 'replay')]) == 2
    fresh = json.loads(capsys.readouterr().out)['results'][0]['assertions']['results']
    assert [r['status'] for r in fresh] == ['INCONCLUSIVE', 'INCONCLUSIVE']
    assert [r['label'] for r in fresh] == ['not measured', 'not measured']
    # With the default policy the exit code stays 0, but nothing may read as a pass.
    doc['assertions']['inconclusive_policy'] = 'report'
    _write_contract(bundle, doc)
    assert cli.main(args[:-2] + ['--replay', '--agent', _agent('--fixed'), '--pr-comment', str(pr),
                                 '--html', str(page), '--replay-out', str(tmp_path / 'replay2')]) == 0
    text = capsys.readouterr().out
    assert '[ASSERTIONS INCONCLUSIVE] booking: 0 pass, 0 fail, 2 inconclusive' in text
    assert 'ASSERTIONS PASS' not in text and text.count('not measured expected=') == 2
    assert pr.read_text().count('INCONCLUSIVE (not measured ') == 2
    assert page.read_text().count('not measured expected=') == 2
    doc['assertions']['assertions'][0]['count'] = {'min': -1}
    _write_contract(bundle, doc)
    assert cli.main(args) == 2
    assert 'count' in capsys.readouterr().out
