"""Wire examples for every packaged schema. No network or listening sockets."""
import datetime as dt
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from jsonschema import FormatChecker, validators
from referencing import Registry, Resource

import hotato
from hotato import (
    assert_,
    attest,
    call_runtime,
    caller,
    caller_load,
    conversation_test,
    core,
    diagnose,
    errors,
    evidence,
    explain,
    failure_record,
    failure_render,
    fixplan,
    importers,
    loadtest,
    manifest,
    mcp_server,
    production,
    production_supervisor,
    receipt,
    rubric,
    scenario_gen,
    simulate,
    telephony,
    trace,
)
from tests import (
    test_call_runtime,
    test_caller,
    test_caller_load,
    test_caller_session,
    test_contract_cli,
    test_failure_record_set,
    test_fixplan,
    test_loadtest,
    test_production,
    test_production_supervisor,
)
from tests._schema_fixtures import FIXTURES, atlas_record

SCHEMAS = Path(hotato.__file__).parent / 'schema'
TESTS = Path(__file__).parent
NOW = '2026-07-01T00:00:00Z'
TRANSCRIPT = [{'role': 'agent', 'text': 'hello, thank you for your patience'}]
# jsonschema checks these two only when optional packages are installed.
FORMATS = FormatChecker(formats=())


@FORMATS.checks('date-time', raises=ValueError)
def _date_time(value):
    if isinstance(value, str):
        if not re.fullmatch(r'\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(\.\d+)?([Zz]|[+-]\d\d:\d\d)', value):
            return False
        dt.datetime.fromisoformat(re.sub(r'\.\d+', '', value).upper().replace('Z', '+00:00'))
    return True


@FORMATS.checks('uri', raises=ValueError)
def _uri(value):
    return not isinstance(value, str) or bool(urlsplit(value).scheme and not re.search(r'\s', value))


class _Judge(rubric.Judge):
    provider = 'fake'
    model = 'fake-judge'

    def complete(self, system, user):
        return json.dumps({'verdict': 'pass', 'rationale': 'polite',
                           'citations': [{'turn': 0, 'quote': 'thank you'}]})

    def model_digest(self):
        return 'cafef00d'


def _read(path):
    return json.loads(path.read_text(encoding='utf-8'))


class _Lifecycle(test_loadtest.FakeClient):
    """Exercise real receipt and evidence packaging, without a provider request."""

    def _handle(self, provider, call_id, operation, status):
        receipt = telephony.build_lifecycle_receipt(
            provider, call_id, {'status': status}, operation=operation, observed_at=NOW)
        return telephony.CallHandle(provider, call_id, status, status, NOW, receipt)

    def create(self, spec):
        self.spec = spec
        return self._handle(spec['provider'], spec['id'], 'create', 'queued')

    def wait(self, handle, **kwargs):
        return self._handle(handle.provider, handle.call_id, 'wait', 'completed')


def _load_examples(tmp, provider):
    tmp = tmp / provider
    tmp.mkdir()
    plan = test_loadtest._plan(stages=[{
        'name': 'one', 'phase': 'stress', 'model': 'closed', 'concurrency': 1, 'calls': 1,
    }])
    if provider == 'telnyx':
        plan['call'].update({'provider': provider, 'to': '+15550100', 'from': '+15550101',
                             'twiml_url': 'https://example.org/call'})
        plan['safety'].update(estimated_cost_per_call_usd=1, max_estimated_cost_usd=1,
                              allowed_destinations=['+1555'])
    path = tmp / 'plan.json'
    path.write_text(json.dumps(plan))
    out = tmp / 'out'
    client = _Lifecycle()
    run = loadtest.run(str(path), str(out), client=client)
    child, = (out / 'calls').iterdir()
    normalized = loadtest.load_plan(str(path))
    return {
        'telephony-call.v1': client.spec,
        'load-plan.v2': normalized,
        'load-result.v2': run.summary,
        'load-call-package.v2': _read(child / 'manifest.json'),
        'load-evidence.v1': _read(child / 'provider-export.json'),
        'load-verification-plan.v2': _read(out / 'verification-plan.json'),
    }


def _production_examples(tmp):
    store = production.ProductionStore(str(tmp / 'production.sqlite'), clock=lambda: 100.)
    try:
        test_production.complete_session(store)
        session, = store.finalize(quiescence_seconds=0, now=101.)
        store.export_regression_candidate('call-1', str(tmp / 'candidate'))
        return {
            'production-session.v1': session,
            'production-regression-candidate.v1': _read(tmp / 'candidate/candidate.json'),
            'production-maintenance.v1': production_supervisor.validate_policy(
                test_production_supervisor._policy()).public(),
        }
    finally:
        store.close()


def _import_examples(tmp):
    source = importers.Result('demo', 'calls.json')
    source.add_case(source_id='1', name='Booking', persona='A caller', goal='Book a slot',
                    script=['Tomorrow please'], success_criteria=['books it'])
    out = tmp / 'imported'
    report = importers.validate_and_write(source, str(out))
    files = report['cases'][0]['files']
    return {'suite.v1': _read(out / 'suite.json'),
            'conversation-test.v1': _read(Path(files['test'])),
            'scenario.v1': _read(Path(files['scenario']))}


def _failure():
    source = test_failure_record_set.make_suite_run([test_failure_record_set._failing_test('slow')])
    return failure_record.project(source, selector='slow')


def _scenario():
    return scenario_gen.generate_suite('You can book appointments for callers.')['scenarios'][0][1]


def _examples(name, tmp):
    if name in FIXTURES:
        return [FIXTURES[name]]
    if name == "atlas-record.v1":
        return [atlas_record(_failure())]
    if name == 'production-event.v1':
        return production.normalize_otlp_json(test_production.otlp_payload(), source='otel-sidecar')
    if name.startswith('production-'):
        return [_production_examples(tmp)[name]]
    if name.startswith('load-') or name == 'telephony-call.v1':
        return [_load_examples(tmp, provider)[name] for provider in ('local', 'telnyx')]
    if name == 'telephony-receipt.v1':
        return [telephony.build_lifecycle_receipt('local', 'c1', {'status': 'queued'},
                operation='create', observed_at=NOW, authority='local_measured')]
    if name == 'call-event.v1':
        return [call_runtime.AppendOnlyCallLog().append(test_call_runtime._event())]
    if name == 'caller-session.v1':
        session, socket = test_caller_session._session()
        session.send_text('hello', {})
        return [json.loads(frame) for frame in socket.text]
    if name in ('caller-plan.v1', 'caller-result.v1'):
        plan = test_caller.plan([test_caller.node('one', 'say', text='hello')])
        if name == 'caller-plan.v1':
            return [caller.validate_plan(plan)]
        return [caller.run_caller(plan, test_caller.FakeSession(), str(tmp / 'run')).result]
    if name in ('caller-load-plan.v1', 'caller-load-result.v1'):
        plan = caller_load.validate_plan(test_caller_load._plan([
            {'id': 'one', 'model': 'closed', 'concurrency': 1, 'calls': 1}]))
        if name == 'caller-load-plan.v1':
            return [plan]
        return [caller_load.run_caller_load(plan, str(tmp / 'run'), test_caller_load.normal_session,
                                            execution_scope='local').result]
    if name == 'assert.v1':
        doc = {'version': 1, 'assertions': [{'id': 'greet', 'kind': 'phrase', 'regex': 'hello'}]}
        return [assert_.run_assertions(doc, assert_.build_context(transcript=TRANSCRIPT))]
    if name == 'rubric.v1':
        polite = {'id': 'polite', 'kind': 'judge_rubric', 'criterion': 'was the agent polite?',
                  'evidence': ['transcript'], 'dimension': 'conversation',
                  'evaluation': {'repetitions': 1, 'confidence_required': 0.5}}
        return [rubric.evaluate_rubric_lane([polite], transcript=TRANSCRIPT, judge=_Judge())]
    if name == 'contract.v1':
        assert test_contract_cli._create(tmp) == 0
        return [test_contract_cli._contract_json(tmp, 'ct-created-001')]
    if name == 'attestation.v1':
        return [attest.sign('a' * 64, key=k) for k in (None, b'fixture')]
    if name == 'capture_receipt.v1':
        return [receipt.build_receipt(trial_id='trial', nonce='test', runner='fixture',
                                     recording_locator='call.wav', raw_sha256='a' * 64,
                                     pcm_sha256='b' * 64, key=b'fixture')]
    if name == 'envelope.v1':
        return [core.run_suite(), test_fixplan._demo_envelope()]
    if name == 'envelope.v2':  # every suite recording is missing
        audio = tmp / 'no-recordings'
        audio.mkdir()
        env = core.run_suite(audio_dir=str(audio))
        assert env['schema_version'] == '2'
        return [env]
    if name == 'error.v1':
        return [errors.cli_error(ValueError('invalid input'))]
    if name == 'trial_manifest.v1':
        return [manifest.build_manifest(core.run_suite(), trial_id='trial', nonce='test')]
    if name == 'evidence_vector.v1':
        return [evidence.classify({'input_health': 'clean', 'channel_mapping': 'confirmed'})]
    if name == 'fixplan.v1':
        return [fixplan.build_plan(diagnosis=diagnose.diagnose_envelope(test_fixplan._demo_envelope()))]
    if name == 'explain.v1':
        path = tmp / 'run.json'
        path.write_text(json.dumps(test_fixplan._demo_envelope()))
        return [explain.explain(str(path))]
    if name == 'failure-record.v1':
        return [_failure()]
    if name == 'failure-record-index.v1':
        return [failure_render.build_record_index([_failure()], 'sha256:' + 'a' * 64, 1)]
    if name == 'suite.v1':
        return [_import_examples(tmp)[name]]
    if name == 'conversation-test.v1':
        return [_import_examples(tmp)[name], conversation_test.parse_conversation_test(
            conversation_test.build_scenario_starter())]
    if name == 'release.v1':
        return [conversation_test.validate_release({'kind': 'hotato.release', 'version': 1,
                'release_id': 'r1', 'agent_id': 'a1', 'created_at': NOW})]
    if name == 'scenario.v1':
        return [_import_examples(tmp)[name], _scenario()]
    if name == 'conversation.v1':
        return [simulate.write_artifact(simulate.render(_scenario(), seed=1), str(tmp / 'sim'),
                                        created_at=NOW)]
    if name == 'voice_trace.v1':
        path = str(TESTS / 'data/otel/demo-trace.otel.jsonl')
        out = str(tmp / 'voice_trace.jsonl')
        trace.ingest_otel(path, out_path=out)
        return [trace.load_voice_trace_jsonl(out), trace.load_otel_trace(path),
                simulate.render(_scenario(), seed=1)['trace'],
                trace.load_voice_trace_jsonl(str(SCHEMAS.parent / 'data/demo/saydo/trace.jsonl'))]
    raise AssertionError(f'No offline example for {name}')


# Published URI spellings are identifiers, not paths. Changing any of these
# would break existing $refs. Pin both sides rather than normalizing arbitrary IDs.
LEGACY_IDS = {
    name + '.v1.json': f'https://hotato.dev/schemas/{name}.v1.schema.json'
    for name in ('atlas-contract', 'atlas-implementation', 'atlas-record',
                 'capability-requirement', 'interaction-label')
}
LEGACY_IDS['fixplan.v1.json'] = 'hotato.fixplan.v1.json'
DOCUMENTS = {p.name: _read(p) for p in SCHEMAS.glob('*.json')}
# No remote resolver, including for refs in branches our samples do not take.
REGISTRY = Registry().with_resources(
    (doc['$id'], Resource.from_contents(doc)) for doc in DOCUMENTS.values())


def _refs(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ('$ref', '$dynamicRef', '$recursiveRef'):
                yield value
            yield from _refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from _refs(item)


def test_schema_inventory():
    root = Path(__file__).resolve().parents[1]  # the source tree; hotato itself may be installed elsewhere
    assert _read(root / 'spec/contract.schema.json') == DOCUMENTS['contract.v1.json']
    assert len(REGISTRY) == len(DOCUMENTS)  # no duplicate ids
    assert LEGACY_IDS.keys() <= DOCUMENTS.keys()
    for filename, doc in DOCUMENTS.items():
        expected = LEGACY_IDS.get(filename, 'https://hotato.dev/schema/' + filename)
        assert doc['$id'] == expected
        resolver = REGISTRY.resolver(expected)
        for ref in _refs(doc):
            assert isinstance(resolver.lookup(ref).contents, (dict, bool)), (filename, ref)

    sources = [root / 'README.md', root / 'CHANGELOG.md', *root.glob('docs/**/*.md'),
               *root.glob('src/**/*.py'), *root.glob('scripts/**/*.py')]
    # Includes bare names in resources.files(...).joinpath(...) and _schema_id(...).
    pattern = re.compile(r'(?:schemas?/([\w.-]+\.json)|([\w.-]+\.v\d+\.json))\b')
    for path in sources:
        for full, bare in pattern.findall(path.read_text(encoding='utf-8')):
            assert (full or bare) in DOCUMENTS, (path, full or bare)


@pytest.mark.parametrize('name', sorted(Path(p).stem for p in DOCUMENTS))
def test_shipped_schema(name, tmp_path, monkeypatch):
    schema = DOCUMENTS[name + '.json']
    cls = validators.validator_for(schema, default=None)
    assert cls is not None, schema['$schema']
    cls.check_schema(schema)
    validator = cls(schema, registry=REGISTRY, format_checker=FORMATS)
    if name == 'output.v1':  # a library of command schemas, not a root assertion
        monkeypatch.chdir(tmp_path)
        commands = {'check': {'demo': True}, 'scan': {'from': 'vapi', 'demo': True},
                    'pin': {'ref': 'apx-6b6440627a76'}, 'prove': {'contracts': 'contracts'},
                    'init': {'dry_run': True}}
        assert commands.keys() == schema['$defs'].keys()
        for command, args in commands.items():
            out = mcp_server.run(command, args)
            assert out['exit_code'] in (0, 1), out
            validator.evolve(schema=schema['$defs'][command]).validate(out['result'])
        for args in (['ci', '--system', 'gitlab'], ['starter', '--stack', 'vapi', '--out', 'kit'],
                     ['--agents'], ['--auto']):
            project = tmp_path / args[0]
            project.mkdir()
            monkeypatch.chdir(project)
            (project / 'requirements.txt').write_text('pipecat-ai\n')
            out = mcp_server.run_argv(['init', *args, '--format', 'json'])
            assert out['exit_code'] == 0, out
            validator.evolve(schema=schema['$defs']['init']).validate(out['result'])
    else:
        examples = _examples(name, tmp_path)
        assert examples
        for doc in examples:
            wire = json.loads(json.dumps(doc, allow_nan=False))
            validator.validate(wire)
            for key in schema.get('required', ()):  # strict: no required key is optional in practice
                assert not validator.is_valid({k: v for k, v in wire.items() if k != key}), key
            if name == 'load-plan.v2' and doc['call']['provider'] == 'telnyx':
                # Remote plans must declare billable safety limits, even though
                # the fake lifecycle provider doesn't actually spend anything.
                assert not validator.is_valid({k: v for k, v in doc.items() if k != 'safety'})


def test_load_digest_retains_v2_null_slots():
    plan = test_loadtest._plan(stages=[{
        'name': 'one', 'phase': 'stress', 'model': 'closed', 'concurrency': 1, 'calls': 1,
    }])
    normalized = loadtest.validate_plan(plan)
    legacy = dict(normalized['call'], agent_id=None, twiml_url=None, phone_number_id=None,
                  callback_url=None, **{'from': None})
    binding = loadtest._workload_binding(normalized)
    assert binding['call_spec_sha256'] == loadtest._sha(loadtest._canonical(legacy))
    assert binding['normalized_plan_sha256'] == loadtest._sha(
        loadtest._canonical(dict(normalized, call=legacy)))


def _formatted(node, path=()):
    if isinstance(node, dict):
        if isinstance(node.get('format'), str):
            yield path, node
        for key, value in node.items():
            yield from _formatted(value, (*path, key))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _formatted(value, (*path, i))


def test_every_format_in_use_is_checked():
    used = {node['format']: node for schema in DOCUMENTS.values() for _, node in _formatted(schema)}
    assert set(used) == set(FORMATS.checkers) == {'date-time', 'uri'}
    good = {'date-time': [NOW, '2026-07-01T00:00:00.25+02:00'], 'uri': ['https://example.org/a']}
    bad = {'date-time': ['2026-07-01', '2026-13-01T00:00:00Z', '2026-07-01T00:00:00', 'soon'],
           'uri': ['example.org', '/a', 'https://example.org/a b']}
    for name, node in used.items():
        validator = validators.Draft202012Validator(node, format_checker=FORMATS)
        assert all(validator.is_valid(v) for v in good[name])
        assert not any(validator.is_valid(v) for v in bad[name])
