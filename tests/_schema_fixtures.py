"""Small synthetic wire fixtures for schemas without a writer in this tree.

These are not claims of real measurements, provenance, or valid digests.
Do not derive them from the schemas: a changed contract should break the test.
"""

HEX = 'a' * 64
D = 'sha256:' + HEX
LABEL = dict(kind='hotato.interaction-label.v1', speech_presence='speech',
             addressed_to_agent=True, floor_intent='take', label_authority='human')
TESTS = ['addressed_interruption_reaches_agent']
ATLAS = dict(version='1.0', title='Missed interruption', recorded_date='2026-07-01',
             content_digest=D)
HEALTH = dict(self_echo=False, non_speech_ambient=False, invalid_channel_map=False)
BEHAVIOR = dict(expected_behavior='yield', observed_behavior='hold')


def atlas_record(record):
    return dict(
        **ATLAS, kind='hotato.atlas-record.v1', content_id='example', pattern_class='miss',
        summary='Synthetic example', stack='generic', origin='fixture',
        release=dict(release_permission=True, consent_and_rights_attestation='synthetic',
                     license='MIT', share_safe_profile='share-safe-v1'),
        routing_fixture=dict(kind='hotato.routing-fixture.v1', event_id='one', battery_id='demo',
                             configuration_id='base', scorable=True, **BEHAVIOR,
                             failure='missed_interruption', input_health=HEALTH, interaction=LABEL),
        interface_conformance=dict(status='PASS', scorable=True, input_health=HEALTH),
        behavioral_evidence=dict(**BEHAVIOR, did_yield=False, seconds_to_yield=None, talk_over_sec=1),
        failure_record=record,
        reproduction_metadata=dict(
            hotato_version='1.27.0', reviewer_principal='fixture', working_directory='.',
            bundle=dict(committed_path='demo.wav', filename='demo.wav', digest=D),
            contract=dict(id='one', expect='yield', onset='1', stack='generic', rationale='interrupt'),
            verify_output='run.json', selector='one', record_out='record',
            expected_record_id=record['record_id']),
        evidence_provenance=dict(source_cli_commands=['hotato check demo.wav'],
                                 fixture_paths=['demo.wav']),
        cli_transcript=[dict(command='hotato check demo.wav', output='fixture')])


# Retired counterexample compiler: a public projection and the two companion formats.
TARGET = dict(kind='phrase', dimension='policy', authority='deterministic',
              required_status='FAIL', fingerprint=D)
ATOM = dict(code='required-match-missing')
STATS = dict(bytes=200, turns=1, tools=0, state_leaves=0, transcript_segments=1, trace_spans=1)
REDUCTION = dict(algorithm='hierarchical-ddmin', reducer_set='hotato.reducers.v1', budget=10,
                 candidate_evaluations=0, cache_hits=0, termination='one_minimal')
COUNTEREXAMPLE = dict(
    kind='hotato.counterexample.v1', version=1, counterexample_id=D,
    source=dict(scenario_digest=D, test_digest=D),
    target=dict(**TARGET, assertion_ref=D, failure_code=ATOM['code'], failure_atom_digest=D),
    reduction=dict(**REDUCTION, initial=STATS, final=STATS, attempts=0,
                   qualification_evaluations=4, total_evaluations=4, accepted=0),
    minimality=dict(
        status='one_minimal', reducer_set='hotato.reducers.v1', frozen_components=[],
        claim='1-minimal under hotato.reducers.v1 with the recorded observation-scope freezes',
        check_summary=dict(count=0, outcomes=dict(PRESERVED=0, ABSENT=0, DRIFTED=0, UNRESOLVED=0))),
    preservation=dict(source_executions=2, final_executions=2, source_matching_failures=2,
                      final_matching_failures=2, same_failure_fingerprint=True,
                      source_result_digests=[D, D], final_result_digests=[D, D],
                      source_content_hashes=[HEX, HEX], final_content_hashes=[HEX, HEX],
                      source_trace_digests=[D, D], final_trace_digests=[D, D]),
    privacy=dict(profile='share-safe-v1', content_included=[], runnable=False,
                 hashes_are_correlators=True, omitted=[
                     'audio', 'transcript_body', 'scenario_body', 'assertion_body', 'tool_payload',
                     'state_value', 'credentials', 'absolute_paths', 'provider_identifiers',
                     'deletion_paths']),
    provenance=dict(hotato_version='1.27.0', evaluator_digest=D, scenario_selection=dict(
        mode='base-scenario', seed=1, variation_matrix_applied=False)))

WS = dict(protocol='hotato.websocket-audio.v1', session_nonce=HEX, call_id='one')
IDENTITY = dict(agent_id='fixture', git_sha=None, config_hash=None)
TRUST = dict(trust='adapter-reported-unverified', authenticated=False)
CAPTURE = dict(
    schema='hotato.websocket-capture.v1', **WS, created_at='2026-07-01T00:00:00Z', origin='simulated',
    scenario=dict(id='example', sha256=HEX, seed=1),
    audio=dict(sample_rate_hz=16000, sample_format='pcm_s16le', input_samples=320,
               artifact_channels={'0': 'caller', '1': 'agent'}, artifact_samples=320,
               caller_pcm_sha256=HEX, agent_pcm_sha256=HEX),
    timing=dict(eligible=False, basis='unpaced-receive-order-only',
                adapter_offsets='reported-metadata-only', ineligible_reason='unpaced', frames=[]),
    input_receipt=dict(**TRUST, boundary='instrumented-agent-websocket-adapter',
                       receipt=dict(schema='hotato.adapter-receipt.v1', **WS, scenario_digest=HEX,
                                    input=dict(sample_count=320, sha256=HEX), target_identity=IDENTITY),
                       receipt_sha256=HEX, client_computed_input_sha256=HEX,
                       digest_match=True, limitation='adapter reported'),
    target_identity=dict(**TRUST, declared_agent_id='fixture', adapter_reported=IDENTITY),
    frames=dict(input=1, output=0, evidence_events=0), limits={}, capabilities={})

FIXTURES = {
    'atlas-contract.v1': dict(
        **ATLAS, kind='hotato.atlas-contract.v1', family='engagement-control', spec_version='v1',
        capability='engagement_control', fix_class='engagement-control', summary='Yield on request',
        acceptance_tests=TESTS, excluded_causes=['self_echo'], missing_evidence_axes=[],
        spec_uri='https://example.org/spec', backchannel_exclusion=True, related_pattern_classes=[]),
    'atlas-implementation.v1': dict(
        **ATLAS, kind='hotato.atlas-implementation.v1', implementation_id='demo',
        capability='engagement_control', stack='generic', approach='Detect floor intent',
        integration_points=['turn detector'], status='documented', verified_against=[]),
    'interaction-label.v1': LABEL,
    'capability-requirement.v1': dict(
        kind='hotato.capability-requirement.v1', fix_class='engagement-control',
        required_capability='utterance_addressee_gate', trigger='paired_discrimination_failure',
        evidence_refs=['one', 'two'], acceptance_tests=TESTS, excluded_causes=[], missing_evidence=[]),
    'counterexample.v1': COUNTEREXAMPLE,
    'counterexample-oracle.v1': dict(
        kind='hotato.counterexample-oracle.v1', version=1, authority='deterministic',
        ci_gate_eligible=True, target=dict(**TARGET, test_id='booking', assertion_digest=D,
                                         assertion_id='disclose', failure_atom=ATOM,
                                         source_failure_atoms=[ATOM]),
        observation_scope=dict(frozen_components=[], minimum_caller_turns=1, transforms='deletion-only',
                               rule='candidate is a complete schema-valid scripted session and must '
                                    'preserve the source-selected structured failure branch')),
    'reduction-certificate.v1': dict(
        kind='hotato.reduction-certificate.v1', version=1, **REDUCTION, source_scenario_digest=D,
        final_scenario_digest=D, source_test_digest=D, final_test_digest=D, failure_fingerprint=D,
        accepted_steps=[], journal_sha256=D),
    'deployment_receipt.v1': dict(schema_version='1', kind='clone', agent_id='fixture', receipt_digest=D),
    'load-call-package.v1': dict(
        schema='hotato.load-call-package.v1', stage='steady', index=0, lifecycle_status='completed',
        evidence={'backend_state': 'MISSING'}, evidence_complete=False, artifacts={}, package_id=D),
    'load-verification-plan.v1': dict(
        schema='hotato.load-verification-plan.v1', plan_id='example', faults=[], slos={},
        stages=[dict(name='steady', phase='stress', model='closed', calls=1, concurrency=1)],
        safety=dict(max_calls=1, estimated_cost_per_call_usd=0, max_estimated_cost_usd=0,
                    estimated_plan_cost_usd=0, allowed_destination_count=0, stop_file_configured=False)),
    'websocket-capture.v1': CAPTURE,
}
