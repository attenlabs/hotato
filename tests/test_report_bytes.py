"""Ordinary renderer outputs, including layout, punctuation and final newlines.

The PR and failure record use the repository's golden inputs. The smaller
examples exercise the pre-escaping formats with no live scorer, files or clock.
The suite disables attribution in conftest.py.
"""

import json
from pathlib import Path

from hotato import contract, failure_render, pr_report, report, sim_test, suite_run
from tests.test_pr_comment import pr_comment
from tests.test_truth_check import tc

HERE = Path(__file__).parent


def _load(path):
    return json.loads((HERE / path).read_text(encoding='utf-8'))


def _suite():
    data = _load('fixtures/action-consumer/recorded/suite-run.mixed-fail.json')
    # The recorded envelope predates these counters.
    data['counts']['not_scored_tests'] = 0
    data['checks'] = dict(scored=7, defined=7, inconclusive=0, model_judged=0)
    return data


def _verification():
    return _load('fixtures/pr-report/contract-verify.head.json')


def _event():
    return dict(event_id='refund_1 [en]', category='interrupt', expected_yield=True,
                verdict=dict(passed=False, did_yield=True, seconds_to_yield=0.54,
                             talk_over_sec=0.40, reasons=['expected <500 ms, got 540 ms']),
                transcript_context={'text': 'Thanks! [pause] Is the total $20?'})


def _envelope():
    return dict(events=[_event()], mode='stereo', engine=dict(name='hotato', version='2.8.0'),
                summary=dict(passed=0, failed=1, events=1, regression=True))


def _report_args():
    env = _envelope()
    cfg = report.ScoreConfig()
    model = report._event_model(env['events'][0], [], 0.01, cfg)
    return env, [model], cfg


def _simulation():
    run = dict(run_index=0, error=None,
               transcript=[dict(role='agent', text='All done! [pause]', t=1.5)],
               verdicts=[dict(criterion='acknowledge', verdict='pass', confidence=1.0,
                              evidence='All done!', explanation='Confirmed.')])
    case = dict(name='refund_1 [en]', goal='Refund', persona='Caller', passed=1,
                repeats=1, pass_all=True, pass_rate=1.0, runs=[run],
                criteria=[dict(name='acknowledge', pass_rate=1.0)])
    return dict(agent=dict(stack='test', id='agent-v1'), started_at='2026-01-02T03:04:05Z',
                judge=dict(provider='local', model='offline'), cases=[case],
                summary=dict(cases=1, pass_rate=1.0, pass_all=1))


def test_pr_report_bytes():
    head = _load('fixtures/action-consumer/recorded/suite-run.mixed-fail.json')
    base = _load('fixtures/action-consumer/recorded/suite-run.pass.json')
    actual = pr_report.render_pr_report(head, base_doc=base, base_label='main',
                                        run_url='https://github.com/octo/voice/actions/runs/123')
    expected = (
        '<!-- hotato-pr-report -->\n'
        '## hotato: FAIL\n'
        '\n'
        'Suite `action-consumer-suite`, agent `consumer-agent`. 2 tests: 1 pass, 1 fail. Exit code 1.\n'
        '\n'
        '### Not passing (1)\n'
        '\n'
        '| Status | Case | What failed | Evidence | Files |\n'
        '|---|---|---|---|---|\n'
        '| **FAIL** | `escalate-not-handed-off-test` | policy check failed | policy: The declared '
        'assertion was not satisfied; 0/3 runs passed | - |\n'
        '\n'
        '### Compared with the base branch (`main`)\n'
        '\n'
        'Fixed: **0** · Newly failing: **1** · Still failing: **0**\n'
        '\n'
        '| Change | Case | Base | This PR |\n'
        '|---|---|---|---|\n'
        '| newly failing | `escalate-not-handed-off-test` | not on base | **FAIL** |\n'
        '\n'
        'Results: [workflow run](https://github.com/octo/voice/actions/runs/123).\n'
        '\n'
        '<sub>Deterministic checks decide this verdict; it re-renders byte-for-byte from the same result '
        'files. This comment is updated in place on every run.</sub>\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_script_comment_bytes():
    actual = pr_comment.render_markdown(_envelope())
    expected = (
        '<!-- hotato-pr-comment -->\n'
        '## hotato turn-taking eval\n'
        '\n'
        '0 of 1 scenarios pass. 1 fail. Regression detected.\n'
        '\n'
        '| scenario | expect | yielded | time to yield | talk over | result |\n'
        '| --- | --- | --- | --- | --- | --- |\n'
        '| refund_1 [en] | yield | yes | 0.54s | 0.40s | FAIL |\n'
        '\n'
        '### Regressions\n'
        '- refund_1 [en]: expected <500 ms, got 540 ms\n'
        '\n'
        '<sub>Reproducible timing measured locally from call audio. Swap the bundled self-test step for '
        'your own captured recordings to gate on your agent. github.com/attenlabs/hotato</sub>\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_contract_summary_bytes():
    actual = contract.render_verify_step_summary(_verification())
    expected = (
        '### hotato contract verify\n'
        '\n'
        '**FAIL**: 1/3 contracts within limits, 2 failing (exit code 1)\n'
        '\n'
        'Failing contracts (measured timing):\n'
        '\n'
        '| contract | expect | did_yield | seconds_to_yield | talk_over | note |\n'
        '| --- | --- | --- | --- | --- | --- |\n'
        '| `callback-yield` | yield | n/a | n/a | n/a | the agent channel is silent for the whole window |\n'
        '| `greeting-hold` | hold | true | 0.36s | 0.36s |  |\n'
        '\n'
        'FROZEN CLIP: this result re-scored the stored clip. It did not test the current agent (hotato prove --replay-agent, or replay-agent in the '
        'GitHub Action, replays the pinned caller against it).\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_contract_comment_bytes():
    actual = contract.render_verify_pr_comment(_verification())
    expected = (
        '<!-- hotato-contract-verify -->\n'
        '### hotato: turn-taking regression guard\n'
        '\n'
        '**FAIL**: 1 of 3 contracts within limits (exit code 1).\n'
        '\n'
        'Caught `callback-yield` (expect yield): **not scorable**\n'
        '\n'
        '```text\n'
        'no timeline: contract not scorable\n'
        '```\n'
        '\n'
        'Measured from call-audio timing (a transcript-only check carries no timing signal).\n'
        '\n'
        'FROZEN CLIP: this result re-scored the stored clip. It did not test the current agent (hotato prove --replay-agent, or replay-agent in the '
        'GitHub Action, replays the pinned caller against it).\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_contract_html_bytes():
    actual = contract.render_verify_html(_verification())
    expected = (
        '<!doctype html>\n'
        '<html lang="en"><head><meta charset="utf-8"><title>hotato contract verify: FAILED</title><style>'
        'body{margin:0;background:#0d1117;color:#e6edf3;font:15px system-ui,sans-serif}'
        '.wrap{max-width:900px;margin:0 auto;padding:28px 20px}table{width:100%;border-collapse:collapse;'
        'margin-top:14px}th,td{text-align:left;padding:7px 10px;border-bottom:1px solid #30363d;'
        "font-size:13.5px}.mono{font-family:'SFMono-Regular',Menlo,Consolas,monospace}</style></head>"
        '<body><div class="wrap"><h1>hotato contract verify <span style="color:#f85149">FAILED</span>'
        '</h1><p>contracts: 1/3 contracts within limits.</p><p style="color:#d29922;font-weight:600">FROZEN CLIP: '
        'this result re-scored the stored clip. It did not test the current agent (hotato prove --replay-agent, or replay-agent in the '
        'GitHub Action, replays the pinned caller against it).</p><table><thead><tr><th>id</th><th>'
        'expect</th><th>result</th><th>measured</th><th>integrity</th><th>assertions</th></tr></thead>'
        '<tbody><tr><td class="mono">callback-yield</td><td>yield</td><td style="color:#9aa4af;'
        'font-weight:700">NOT SCORABLE</td><td class="mono">the agent channel is silent for the whole '
        'window</td><td style="color:#9aa4af;font-weight:600">intact</td><td style="color:#9aa4af;'
        'font-weight:600">-</td></tr><tr><td class="mono">greeting-hold</td><td>hold</td><td '
        'style="color:#f85149;font-weight:700">FAIL</td><td class="mono">did_yield=True '
        'seconds_to_yield=0.36s talk_over=0.36s</td><td style="color:#9aa4af;font-weight:600">intact</td>'
        '<td style="color:#9aa4af;font-weight:600">-</td></tr><tr><td class="mono">refund-yield</td><td>'
        'yield</td><td style="color:#9aa4af;font-weight:700">RE-SCORED</td><td class="mono">did_yield=True '
        'seconds_to_yield=0.36s talk_over=0.36s</td><td style="color:#9aa4af;font-weight:600">intact</td>'
        '<td style="color:#9aa4af;font-weight:600">-</td></tr></tbody></table><p style="color:#9aa4af;'
        'font-size:12.5px;margin-top:18px">Hotato does not prove authorization, identity, compliance, or '
        'policy safety. Hotato proves timing behavior against this explicit contract. Hotato reports '
        'coincidence, not causation.</p></div></body></html>\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_truth_summary_bytes(tmp_path):
    dest = tmp_path / 'summary'
    tc.step_summary([tc.Result('crawl', 'FAIL', '1 problem', ['timing [ms] <500'])], dest)
    expected = ('## Truth check\n\n| check | result | reason |\n|---|---|---|\n'
                '| crawl | FAIL | 1 problem |\n\n### crawl\n\n- timing [ms] <500\n')
    assert dest.read_bytes() == expected.encode('utf-8')


def test_failure_record_bytes():
    record = _load('golden/failure_record/failure-record.json')
    actual = failure_render.render_markdown(record)
    expected = (
        '# Outcome failed: No tool call satisfied the declared call conditions.\n'
        '\n'
        '`FAIL` failure record for `refund-claimed-not-issued` (origin `captured`).\n'
        '\n'
        '| Dimension | Status | Observed |\n'
        '|---|---|---|\n'
        '| Outcome | FAIL | No tool call satisfied the declared call conditions. |\n'
        '| Policy | PASS | The policy assertion passed against the supplied evidence. |\n'
        '| Conversation | PASS | The latency assertion passed against the supplied evidence. |\n'
        '| Speech | INCONCLUSIVE | Required input for the latency assertion was absent. |\n'
        '| Reliability | NOT_RUN | No assertion ran in this dimension. |\n'
        '\n'
        '**Deterministic gate:** `FAIL` (policy `all_deterministic_assertions_pass`)  \n'
        '**Model advisory:** UNAVAILABLE (gate not enabled, reason backend-not-requested)\n'
        '\n'
        '## Primary assertion\n'
        '\n'
        '- Rule: `assert.tool_call`\n'
        '- Status: `FAIL`\n'
        '- Expected: The declared tool_call conditions hold against the supplied evidence.\n'
        '- Observed: No tool call satisfied the declared call conditions.\n'
        '- Evidence references: `assertion-refund-issued-evidence`\n'
        '\n'
        '## Reliability\n'
        '\n'
        'pass@1=0.400 pass@k=1.000 pass^k=0.000 (2 of 5 trials passed); 95% Wilson interval [0.117621, '
        '0.769280]\n'
        '\n'
        '## Regenerate from the private source result\n'
        '\n'
        '```bash\n'
        'hotato record render source-result.json --out record\n'
        '```\n'
        '\n'
        '## Verify this record\n'
        '\n'
        '```bash\n'
        'uvx --from hotato==0.0.0-golden hotato record verify failure-record.json\n'
        '```\n'
        '\n'
        '`sha256:a53c49db05029463aba6406a926d991c4566576661077d3e9e922dd5e2609b98` · hotato 0.0.0-golden '
        '· privacy profile `share-safe-v1`\n'
        '\n'
        '---\n'
        '\n'
        'MIT · [hotato.dev](https://hotato.dev) · Try it: `uvx hotato check --demo`\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_failure_html_bytes():
    record = _load('golden/failure_record/failure-record.json')
    actual = failure_render.render_html(record)
    expected = (
        '<!doctype html>\n'
        '<html lang="en">\n'
        '<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="dark">\n'
        '<title>FAIL · refund-claimed-not-issued · hotato failure record</title>\n'
        '<style>\n'
        '* { box-sizing:border-box; }\n'
        'body { margin:0; background:#0d1117; color:#e6edf3; font-family:"Hanken '
        'Grotesk",ui-sans-serif,system-ui,sans-serif; }\n'
        'main { max-width:960px; margin:0 auto; padding:32px 20px 48px; }\n'
        'h1 { font-size:1.5rem; line-height:1.35; } h1,h2 { font-weight:650; }\n'
        '.eyebrow,.meta { color:#9aa4af; font-size:0.9rem; }\n'
        '.panel { background:#161b22; border:1px solid #30363d; border-radius:14px; padding:18px; '
        'margin:18px 0; }\n'
        'table { width:100%; border-collapse:collapse; margin:18px 0; }\n'
        'th,td { padding:10px 12px; text-align:left; border-bottom:1px solid #30363d; vertical-align:top;'
        ' overflow-wrap:anywhere; }\n'
        'th { width:18%; }\n'
        '.status { font-family:"Spline Sans Mono",ui-monospace,SFMono-Regular,monospace; font-weight:700; }\n'
        'code,pre { font-family:"Spline Sans Mono",ui-monospace,SFMono-Regular,monospace; '
        'overflow-wrap:anywhere; }\n'
        'pre { white-space:pre-wrap; background:#161b22; border:1px solid #30363d; border-radius:10px; '
        'padding:12px; }\n'
        '</style>\n'
        '</head>\n'
        '<body>\n'
        '<main>\n'
        '<div class="eyebrow">hotato failure record · <span class="status" style="color:#f85149">'
        'FAIL</span> · refund-claimed-not-issued</div>\n'
        '<h1>Outcome failed: No tool call satisfied the declared call conditions.</h1>\n'
        '<table aria-label="Five evaluation dimensions"><thead><tr><th>Dimension</th><th>Status</th><th>'
        'Observed</th></tr></thead><tbody><tr><th>Outcome</th><td><span class="status" '
        'style="color:#f85149">FAIL</span></td><td>No tool call satisfied the declared call '
        'conditions.</td></tr><tr><th>Policy</th><td><span class="status" style="color:#3fb950">'
        'PASS</span></td><td>The policy assertion passed against the supplied evidence.</td></tr><tr><th>'
        'Conversation</th><td><span class="status" style="color:#3fb950">PASS</span></td><td>The latency '
        'assertion passed against the supplied evidence.</td></tr><tr><th>Speech</th><td><span '
        'class="status" style="color:#9aa4af">INCONCLUSIVE</span></td><td>Required input for the latency '
        'assertion was absent.</td></tr><tr><th>Reliability</th><td><span class="status" '
        'style="color:#9aa4af">NOT_RUN</span></td><td>No assertion ran in this dimension.</td></tr>'
        '</tbody></table>\n'
        '<div class="panel"><h2>Gate authority</h2>\n'
        '<p>Deterministic gate: <strong>FAIL</strong> · policy <code>'
        'all_deterministic_assertions_pass</code></p>\n'
        '<p>Model advisory: <strong>UNAVAILABLE</strong> · gate not enabled</p></div>\n'
        '<div class="panel"><h2>Reliability</h2><p>pass@1=0.400 pass@k=1.000 pass^k=0.000 (2 of 5 trials '
        'passed); 95% Wilson interval [0.117621, 0.769280]</p></div>\n'
        '<section><h2>Primary assertion</h2><p><code>assert.tool_call</code> · <code>FAIL</code></p><p>'
        '<strong>Expected:</strong> The declared tool_call conditions hold against the supplied '
        'evidence.</p><p><strong>Observed:</strong> No tool call satisfied the declared call '
        'conditions.</p><p><strong>Evidence:</strong> assertion-refund-issued-evidence</p></section>\n'
        '<section><h2>Evidence references</h2>\n'
        '<table aria-label="Evidence references"><thead><tr><th>Reference</th><th>Kind</th><th>'
        'Locator</th><th>Digest</th></tr></thead><tbody><tr><td><code>'
        'assertion-refund-issued-evidence</code></td><td>tool_call</td><td>(digest only)</td><td><code>'
        'sha256:8adec3cb69c1c...</code></td></tr><tr><td><code>'
        'assertion-disclosure-present-evidence</code></td><td>policy_match</td><td>(digest only)</td><td>'
        '<code>sha256:4a929d631fa1c...</code></td></tr><tr><td><code>'
        'assertion-yield-latency-evidence</code></td><td>timing_measurement</td><td>(digest only)</td>'
        '<td><code>sha256:4bfed19f36210...</code></td></tr><tr><td><code>'
        'assertion-speech-latency-evidence</code></td><td>timing_measurement</td><td>(digest only)</td>'
        '<td><code>sha256:ad92320c255d3...</code></td></tr></tbody></table></section>\n'
        '<section><h2>Regenerate from the private source result</h2><pre><code>hotato record render '
        'source-result.json --out record</code></pre></section>\n'
        '<section><h2>Verify this record</h2><pre><code>uvx --from hotato==0.0.0-golden hotato record '
        'verify failure-record.json</code></pre></section>\n'
        '<p class="meta"><code>sha256:a53c49db05029463aba6406a926d991c4566576661077d3e9e922dd5e2609b98<'
        '/code><br>\n'
        'hotato 0.0.0-golden · origin captured · privacy profile share-safe-v1</p>\n'
        '<p class="meta">MIT · hotato.dev · Try it: uvx hotato check --demo</p>\n'
        '</main>\n'
        '</body>\n'
        '</html>\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_failure_index_bytes():
    record = _load('golden/failure_record/failure-record.json')
    index = failure_render.build_record_index([record], 'sha256:' + 'f' * 64, 1)
    actual = failure_render.render_index_md(index)
    expected = (
        '# Failure records (1)\n'
        '\n'
        'Source `hotato.test-run` `sha256:fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff'
        'fff` · rendered 1 of 1 non-passing unit(s).\n'
        '\n'
        '| Status | Test | Headline | Formats |\n'
        '|---|---|---|---|\n'
        '| FAIL | refund-claimed-not-issued | Outcome failed: No tool call satisfied the declared call '
        'conditions. | [json](sha256-a53c49db05029463aba6406a926d991c4566576661077d3e9e922dd5e2609b98/f'
        'ailure-record.json) · [md](sha256-a53c49db05029463aba6406a926d991c4566576661077d3e9e922dd5e260'
        '9b98/failure-record.md) · [html](sha256-a53c49db05029463aba6406a926d991c4566576661077d3e9e922d'
        'd5e2609b98/failure-record.html) · [svg](sha256-a53c49db05029463aba6406a926d991c4566576661077d3'
        'e9e922dd5e2609b98/failure-record.svg) |\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_suite_markdown_bytes():
    actual = suite_run.render_report_md(_suite())
    expected = (
        '# Suite report: action-consumer-suite\n'
        '\n'
        '- Agent: `consumer-agent`\n'
        '- Release: `fixture-release`\n'
        '- inconclusive_policy: `fail` (required_for_release: True)\n'
        "- Origin: **simulated** (a scripted-caller simulation; a simulator's replay reliability is "
        'never production reliability)\n'
        '- **YOUR AGENT WAS NOT TESTED: suite run plays the scripted caller offline against the mock '
        "agent in each scenario file, and 'consumer-agent' is only a label.**\n"
        '- Checks: 7 of 7 check(s) scored\n'
        '- Exit code: **1**\n'
        '\n'
        'Tests: 2 (1 pass, 1 fail, 0 refuse). Runs: 6 (6 valid, 0 SIMULATOR_INVALID).\n'
        '\n'
        '## Per-dimension (grouped across tests; never blended)\n'
        '\n'
        '| Dimension | Pass | Fail | Inconclusive |\n'
        '| --- | --- | --- | --- |\n'
        '| outcome | 1 | 0 | 0 |\n'
        '| policy | 0 | 1 | 0 |\n'
        '| conversation | 4 | 0 | 0 |\n'
        '| speech | 1 | 0 | 0 |\n'
        '| reliability | 0 | 0 | 0 |\n'
        '\n'
        '## Reliability (its own dimension; never blended, no overall_score)\n'
        '\n'
        'pass@1 = 0.500 &nbsp; pass@k = 1.000 &nbsp; pass^k = 0.000 &nbsp; (n = 6)\n'
        '\n'
        '## Per-test\n'
        '\n'
        '| Test | Scenario | Status | Runs | Outcome | Policy | Conversation | Speech | Reliability |\n'
        '| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n'
        '| faq-store-hours-test | faq-store-hours | pass | 3 | PASS | - | PASS | PASS | - |\n'
        '| escalate-not-handed-off-test | escalate-not-handed-off | fail | 3 | - | FAIL | PASS | - | - |\n'
        '\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_suite_html_bytes():
    actual = suite_run.render_report_html(_suite())
    expected = (
        '<section class="suite-report"><style>.suite-report{background:#0d1117;color:#e6edf3;'
        "font-family:ui-sans-serif,system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;font-size:15px;"
        'line-height:1.5;padding:20px}.suite-report table{border-collapse:collapse;font-size:14px}'
        '.suite-report td,.suite-report th{border:1px solid #30363d;padding:4px 8px}.suite-report '
        'th{color:#9aa4af;text-align:left;font-size:12px;text-transform:uppercase;letter-spacing:.04em}'
        '.suite-report code{color:#9aa4af}.st-fail{color:#f85149}.st-refuse{color:#f85149}'
        '.st-pass{color:#3fb950}</style><h1>Suite report: action-consumer-suite</h1><p>Agent <code>'
        'consumer-agent</code>, release <code>fixture-release</code>. inconclusive_policy <code>'
        'fail</code>. Origin <strong>simulated</strong>. Exit code <strong>1</strong>.</p><p><strong>'
        'YOUR AGENT WAS NOT TESTED: suite run plays the scripted caller offline against the mock agent '
        "in each scenario file, and 'consumer-agent' is only a label.</strong></p><p>Checks: 7 of 7 "
        'check(s) scored.</p><p>Tests: 2 (1 pass, 1 fail, 0 refuse). Runs: 6 (6 valid, 0 '
        'SIMULATOR_INVALID).</p><h2>Per-dimension (grouped across tests; never blended)</h2><table>'
        '<thead><tr><th>Dimension</th><th>Pass</th><th>Fail</th><th>Inconclusive</th></tr></thead><tbody>'
        '<tr><td>outcome</td><td>1</td><td>0</td><td>0</td></tr><tr><td>policy</td><td>0</td><td>1</td>'
        '<td>0</td></tr><tr><td>conversation</td><td>4</td><td>0</td><td>0</td></tr><tr><td>speech</td>'
        '<td>1</td><td>0</td><td>0</td></tr><tr><td>reliability</td><td>0</td><td>0</td><td>0</td></tr>'
        '</tbody></table><h2>Reliability (its own dimension; no overall_score)</h2><p>pass@1 = 0.500, '
        'pass@k = 1.000, pass^k = 0.000 (n = 6).</p><h2>Per-test</h2><table><thead><tr><th>Test</th><th>'
        'Scenario</th><th>Status</th><th>Runs</th><th>outcome</th><th>policy</th><th>conversation</th>'
        '<th>speech</th><th>reliability</th></tr></thead><tbody><tr><td>faq-store-hours-test</td><td>'
        "faq-store-hours</td><td class='st-pass'>pass</td><td>3</td><td>PASS</td><td>-</td><td>PASS</td>"
        '<td>PASS</td><td>-</td></tr><tr><td>escalate-not-handed-off-test</td><td>'
        "escalate-not-handed-off</td><td class='st-fail'>fail</td><td>3</td><td>-</td><td>FAIL</td><td>"
        'PASS</td><td>-</td><td>-</td></tr></tbody></table></section>'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_sim_html_bytes():
    actual = sim_test.render_html(_simulation())
    expected = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' "
        "content='width=device-width,initial-scale=1'><title>hotato test run</title><style>"
        'body{background:#0d1117;color:#e6edf3;font:15px/1.5 system-ui,sans-serif;margin:0;padding:24px '
        '16px}.w{max-width:960px;margin:0 auto}h1{font-size:22px}.m{color:#9aa4af}'
        '.card{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:16px;margin:16px 0}'
        '.pass{color:#3fb950}.fail{color:#f85149}.unknown{color:#d29922}table{border-collapse:collapse;'
        'width:100%}td,th{border-bottom:1px solid #30363d;padding:6px 8px;text-align:left;'
        'vertical-align:top}details{margin-top:8px}summary{cursor:pointer;color:#9aa4af}'
        ".caller{color:#d29922}.agent{color:#4493f8}q{quotes:none}</style></head><body><div class='w'>"
        "<h1>hotato test run</h1><p class='m'>test:agent-v1 &middot; judge local/offline &middot; "
        '2026-01-02T03:04:05Z</p><p>1 case(s), mean pass rate 100%, 1 passed every repeat.</p><div '
        "class='card'><h2><span class='pass'>PASS</span> refund_1 [en]</h2><p class='m'>Goal: Refund<br>"
        'Persona: Caller</p><p>1/1 runs passed (pass rate 100%).</p><table><tr><th>Criterion</th><th>'
        'Pass rate</th></tr><tr><td>acknowledge</td><td>100%</td></tr></table><details><summary>Run 1: '
        "passed</summary><p><b class='agent'>agent</b> <span class='m'>1.5s</span> All done! [pause]</p>"
        '<table><tr><th>Criterion</th><th>Verdict</th><th>Evidence</th><th>Why</th></tr><tr><td>'
        "acknowledge</td><td class='pass'>pass (1.00)</td><td>All done!</td><td>Confirmed.</td></tr>"
        '</table></details></div></div></body></html>\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_report_markdown_bytes():
    actual = report._render_md(*_report_args())
    expected = (
        '# hotato report\n'
        '\n'
        'Open, offline turn-taking eval for voice agents. Every value below is a real measurement from '
        'the scorer. No accuracy score: reproducible timing with an exposed method and an explicit ceiling.\n'
        '\n'
        '- mode: stereo\n'
        '- stack: generic\n'
        '- engine: hotato 2.8.0\n'
        '- offline: yes\n'
        '\n'
        '## Summary\n'
        '\n'
        '**0 of 1 events pass.** Verdict: REGRESSION.\n'
        '\n'
        '| event | category | expected | did yield | time to yield | talk-over | response gap | '
        'premature start | verdict |\n'
        '| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n'
        '| refund_1 [en] | interrupt | yield | yes | 0.54s | 0.40s | n/a | n/a | FAIL |\n'
        '\n'
        '## Failures and fixes\n'
        '\n'
        '### refund_1 [en]: FAIL\n'
        '\n'
        '- reason: expected <500 ms, got 540 ms\n'
        '\n'
        '## Transcripts (context, not a score)\n'
        '\n'
        'Optional speech-to-text aid, never fed back into the measurement above: did_yield, talk-over, '
        'time to yield, and the PASS/FAIL verdict are unaffected whether or not a transcript is attached.\n'
        '\n'
        '### refund_1 [en]\n'
        '\n'
        '- Thanks! [pause] Is the total $20?\n'
        '\n'
        '## Analytics\n'
        '\n'
        '### Time to yield\n'
        '\n'
        '| event | seconds to yield |\n'
        '| --- | --- |\n'
        '| refund_1 [en] | 0.54s |\n'
        '\n'
        'n=1, min 0.54s, mean 0.54s, median 0.54s, p90 0.54s, max 0.54s.\n'
        '\n'
        '### Talk-over histogram\n'
        '\n'
        '| bin (seconds) | events |\n'
        '| --- | --- |\n'
        '| 0.00 to 0.05 | 0 |\n'
        '| 0.05 to 0.10 | 0 |\n'
        '| 0.10 to 0.15 | 0 |\n'
        '| 0.15 to 0.20 | 0 |\n'
        '| 0.20 to 0.25 | 0 |\n'
        '| 0.25 to 0.30 | 0 |\n'
        '| 0.30 to 0.35 | 0 |\n'
        '| 0.35 to 0.40 | 0 |\n'
        '| 0.40 to 0.45 | 1 |\n'
        '\n'
        'n=1, min 0.40s, mean 0.40s, median 0.40s, p90 0.40s, max 0.40s.\n'
        '\n'
        '### Failure clusters\n'
        '\n'
        '| fix class | count | categories | events |\n'
        '| --- | --- | --- | --- |\n'
        '| unclassified | 1 | interrupt (1) | refund_1 [en] |\n'
        '\n'
        '## Thresholds used\n'
        '\n'
        'Every value the scorer read. Same audio and config reproduce every number above.\n'
        '\n'
        '| parameter | value |\n'
        '| --- | --- |\n'
        '| frame_ms | 20.0 |\n'
        '| hop_ms | 10.0 |\n'
        '| yield_hangover_sec | 0.2 |\n'
        '| max_search_sec | 3.0 |\n'
        '| caller_proximity_sec | 0.5 |\n'
        '| turn_end_silence_sec | 0.2 |\n'
        '| premature_tolerance_sec | 0.05 |\n'
        '\n'
        '| VAD parameter | caller | agent |\n'
        '| --- | --- | --- |\n'
        '| rel_db | 15.0 | 15.0 |\n'
        '| abs_gate_db | -60.0 | -60.0 |\n'
        '| hangover_sec | 0.15 | 0.15 |\n'
        '| trim_tail_to_raw | True | True |\n'
        '| noise_percentile | 0.1 | 0.1 |\n'
        '| dyn_margin_db | 22.0 | 22.0 |\n'
        '\n'
        '## Method and limits\n'
        '\n'
        '- Method. energy-based VAD framing over aligned caller/agent channels; three objective timing '
        'signals (did_yield, seconds_to_yield, talk_over).\n'
        '- Reproducible. deterministic given the same audio and config; every threshold is an exposed '
        'parameter and every frame is inspectable.\n'
        '- Ceiling. Automated sub-second scoring on a single channel using neural or energy VAD has a '
        'real ceiling. Treat these as reproducible timing measurements, not ground-truth judgements of a '
        "detector's internal quality.\n"
        '- Out of scope: no speaker identification (a diarizer assigns anonymous SPEAKER_00/01; it never '
        'says who a person is); no speech-to-text / transcription; no emotion or intent detection; no '
        "claim about any specific vendor's internal accuracy.\n"
        '- Frame-level evidence: `hotato check WAV --format csv --out DIR` writes frames.csv.\n'
        '\n'
        'Reproducible timing measurements with an exposed method and an explicit ceiling. No accuracy score.\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')


def test_report_html_bytes():
    actual = report._render_page(*_report_args())
    expected = (
        '<!doctype html>\n'
        '<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, '
        'initial-scale=1"><title>hotato report, 0 of 1 events pass</title><meta name="description" '
        'content="Self-contained hotato report: 1 events scored offline, 0 pass, 1 fail. Every value is '
        'a real measurement from the scorer; the page embeds its own evidence and opens offline."><style>\n'
        ':root{color-scheme:dark}\n'
        ':where(a,button,summary,audio,[tabindex]):focus-visible{\n'
        ' outline:3px solid #ff5a1f;outline-offset:3px;border-radius:3px}\n'
        '*{box-sizing:border-box}\n'
        'body{margin:0;background:#0d1117;color:#e6edf3;\n'
        ' font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;\n'
        ' font-size:15px;line-height:1.5}\n'
        '.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}\n'
        '.wrap{max-width:860px;margin:0 auto;padding:28px 20px 56px}\n'
        'header.top{display:flex;align-items:flex-start;gap:14px;\n'
        ' border-bottom:1px solid #30363d;padding-bottom:18px;margin-bottom:20px}\n'
        '.logo{width:30px;height:30px;border-radius:9px;background:#ff5a1f;flex:none;\n'
        ' margin-top:2px;box-shadow:0 0 0 4px rgba(255, 90, 31, 0.14)}\n'
        '.h1{font-size:26px;font-weight:700;letter-spacing:-0.01em;margin:0}\n'
        '.tagline{color:#9aa4af;margin:2px 0 8px}\n'
        '.subtle{color:#e6edf3;font-size:13.5px}\n'
        '.metarow{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}\n'
        '.pill{background:#1c2128;border:1px solid #30363d;border-radius:999px;\n'
        ' padding:3px 11px;font-size:12px;color:#9aa4af}\n'
        '.pill b{color:#e6edf3;font-weight:600}\n'
        '.summary{display:flex;align-items:center;gap:14px;background:#161b22;\n'
        ' border:1px solid #30363d;border-radius:14px;padding:14px 18px;margin-bottom:22px}\n'
        '.bignum{font-size:22px;font-weight:700}\n'
        '.legend{display:flex;gap:16px;flex-wrap:wrap;margin-left:auto;font-size:12.5px;\n'
        ' color:#9aa4af}\n'
        '.sw{display:inline-block;width:12px;height:12px;border-radius:3px;\n'
        ' vertical-align:-1px;margin-right:6px}\n'
        '.card{background:#161b22;border:1px solid #30363d;border-radius:16px;\n'
        ' padding:18px 20px;margin-bottom:18px}\n'
        '.chead{display:flex;align-items:flex-start;gap:12px}\n'
        '.ctitle{font-size:16.5px;font-weight:650}\n'
        '.cmeta{display:flex;gap:10px;align-items:center;margin-top:3px;\n'
        ' color:#9aa4af;font-size:12.5px}\n'
        '.tag{background:#1c2128;border:1px solid #30363d;border-radius:6px;\n'
        ' padding:1px 8px;font-size:11.5px}\n'
        '.chip{margin-left:auto;color:#0d1117;font-weight:800;font-size:12.5px;\n'
        ' letter-spacing:0.06em;padding:5px 12px;border-radius:8px}\n'
        '.cmp{display:flex;align-items:center;gap:12px;margin:12px 0 6px;\n'
        ' color:#9aa4af;font-size:13.5px}\n'
        '.cmp b{color:#e6edf3}\n'
        '.arrow{color:#9aa4af;font-size:12px}\n'
        '.tl{overflow-x:auto;margin:6px 0 2px;padding-bottom:4px}\n'
        '.tl svg{display:block}\n'
        '.novad{color:#9aa4af;font-size:13px;font-style:italic;padding:14px 0}\n'
        '.audio{margin:10px 0 2px;background:#1c2128;border:1px solid #30363d;\n'
        ' border-radius:10px;padding:10px 13px}\n'
        '.audcap{color:#9aa4af;font-size:12px;margin-bottom:6px}\n'
        '.audrow{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:6px 0 0}\n'
        '.audk{min-width:104px;color:#9aa4af;font-size:11.5px;text-transform:lowercase}\n'
        '.audrow audio{flex:1 1 200px;min-width:0;height:34px}\n'
        '.audnote{color:#9aa4af;font-size:11.5px;\n'
        ' font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}\n'
        '.audref{color:#e6edf3;font-size:11.5px;word-break:break-all;margin-right:6px}\n'
        '.stats{display:flex;flex-wrap:wrap;gap:10px 20px;margin-top:12px;\n'
        ' border-top:1px solid #30363d;padding-top:12px}\n'
        '.stat{display:flex;flex-direction:column;gap:2px}\n'
        '.stat .k{font-size:11.5px;color:#9aa4af;text-transform:lowercase}\n'
        '.stat .v{font-size:15px;font-weight:600;\n'
        ' font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}\n'
        '.reasons{margin:12px 0 0;padding-left:20px;color:#e6edf3;font-size:13.5px}\n'
        '.fix{margin-top:12px;background:#1c2128;border:1px solid #30363d;\n'
        ' border-left:3px solid #ff5a1f;border-radius:10px;padding:10px 13px;font-size:13.5px}\n'
        '.fix b{color:#ff5a1f}\n'
        '.fixd{color:#9aa4af;margin-top:3px;font-size:12.5px}\n'
        'details.thresholds summary{cursor:pointer;color:#e6edf3;font-size:16.5px;\n'
        ' font-weight:650}\n'
        '.thresholds .tnote{color:#9aa4af;font-size:12.5px;margin:8px 0 12px}\n'
        '.thgrid{display:flex;flex-wrap:wrap;gap:8px 10px;margin-bottom:14px}\n'
        '.th{display:flex;flex-direction:column;gap:2px;background:#1c2128;\n'
        ' border:1px solid #30363d;border-radius:9px;padding:7px 11px;min-width:150px}\n'
        '.th .k{font-size:11px;color:#9aa4af}\n'
        '.th .v{font-size:14px;color:#e6edf3}\n'
        '.vadtab{border-collapse:collapse;width:auto;font-size:13px}\n'
        '.vadtab th,.vadtab td{text-align:left;padding:5px 18px 5px 0;\n'
        ' border-bottom:1px solid #30363d}\n'
        '.vadtab th{color:#9aa4af;font-weight:600;font-size:12px}\n'
        '.foot{margin-top:26px;border-top:1px solid #30363d;padding-top:18px;\n'
        ' color:#e6edf3;font-size:13px}\n'
        '.fline{margin-bottom:9px}\n'
        '.fline b{color:#e6edf3}\n'
        '.foot .dim{color:#9aa4af}\n'
        '.does{margin:6px 0 0;padding-left:20px;color:#9aa4af}\n'
        '.an .antitle{font-size:13px;font-weight:650;margin:16px 0 6px;color:#e6edf3}\n'
        '.ancap{color:#9aa4af;font-size:12px;margin:4px 0 2px;\n'
        ' font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}\n'
        '.anempty{color:#9aa4af;font-size:13px;font-style:italic;margin:4px 0}\n'
        '.an svg{display:block}\n'
        '.anwrap{overflow-x:auto;padding-bottom:4px}\n'
        '.fcrow{display:flex;align-items:center;gap:10px;margin:8px 0 2px}\n'
        '.fck{min-width:160px;font-size:12.5px;color:#e6edf3}\n'
        '.fcbar{display:inline-block;height:12px;border-radius:4px;background:#ff5a1f;\n'
        ' opacity:0.8}\n'
        '.fcn{font-size:12px;color:#9aa4af}\n'
        '.fcd{color:#9aa4af;font-size:12px;margin:0 0 8px 170px}\n'
        'details.inspector{margin-top:12px;border-top:1px solid #30363d;padding-top:10px}\n'
        'details.inspector summary{cursor:pointer;color:#9aa4af;font-size:12.5px}\n'
        '.inswrap{max-height:320px;overflow:auto;margin-top:8px;\n'
        ' border:1px solid #30363d;border-radius:8px}\n'
        'table.frames{border-collapse:collapse;font-size:11.5px;\n'
        ' font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}\n'
        'table.frames th{position:sticky;top:0;background:#1c2128;color:#9aa4af;\n'
        ' font-weight:600;text-align:right;padding:4px 12px;white-space:nowrap}\n'
        'table.frames td{text-align:right;padding:1px 12px;color:#e6edf3;\n'
        ' border-bottom:1px solid #1c2128}\n'
        '.basetab{border-collapse:collapse;font-size:12.5px;margin-top:8px}\n'
        '.basetab th,.basetab td{text-align:left;padding:6px 16px 6px 0;\n'
        ' border-bottom:1px solid #30363d}\n'
        '.basetab th{color:#9aa4af;font-size:12px;font-weight:600}\n'
        '.basetab .dimcell{color:#9aa4af;font-style:italic}\n'
        '.mark{font-weight:700;font-size:11px;letter-spacing:0.05em;\n'
        ' padding:2px 8px;border-radius:6px;color:#0d1117}\n'
        '@media print{\n'
        ' body{background:#ffffff;color:#1f2328}\n'
        ' .card,.summary{background:#ffffff;border-color:#d0d7de;box-shadow:none;\n'
        '  break-inside:avoid}\n'
        ' .pill,.tag,.fix{background:#f6f8fa;color:#39424c}\n'
        ' details.inspector{display:none}\n'
        ' .audio{display:none}\n'
        '}\n'
        '\n'
        'details.transcript{margin-top:12px;border-top:1px solid #30363d;padding-top:10px}\n'
        'details.transcript summary{cursor:pointer;color:#e6edf3;font-size:13px;\n'
        ' font-weight:600}\n'
        '.transcript .tnote{color:#9aa4af;font-size:12px;margin:8px 0 10px}\n'
        '.tprov{color:#9aa4af;font-size:11.5px;margin-bottom:6px}\n'
        '.trows{display:flex;flex-direction:column;gap:6px}\n'
        '.trow{display:flex;align-items:baseline;gap:10px;font-size:13px}\n'
        '.tt{color:#9aa4af;font-size:11.5px;white-space:nowrap}\n'
        '.tx{color:#e6edf3}\n'
        '</style></head><body><div class="wrap"><header class="top"><div class="logo"></div><div><h1 '
        'class="h1">hotato</h1><div class="tagline">Open, offline turn-taking eval for voice '
        'agents.</div><div class="metarow"><span class="pill"><b>stereo</b></span><span class="pill">'
        'stack <b>generic</b></span><span class="pill">engine <b>hotato</b> 2.8.0</span><span '
        'class="pill">offline <b>yes</b></span></div></div></header><main><div class="summary"><div><div '
        'class="bignum">0 of 1</div><div class="subtle" style="color:#9aa4af">events pass</div></div>'
        '<div class="chip" style="background:#f85149">REGRESSION</div><div class="legend"><span><i '
        'class="sw" style="background:#d29922"></i>caller</span><span><i class="sw" '
        'style="background:#4493f8"></i>agent</span><span><i class="sw" style="background:#ff5a1f;'
        'opacity:.55"></i>talk-over</span><span><i class="sw" style="background:#3fb950"></i>yield</span>'
        '</div></div><section class="card"><div class="chead"><div><div class="ctitle">refund_1 '
        '[en]</div><div class="cmeta"><span class="mono">refund_1 [en]</span><span class="tag">'
        'interrupt</span></div></div><div class="chip" style="background:#f85149">FAIL</div></div><div '
        'class="cmp"><span>expected <b class="mono">yield</b></span><span class="arrow">to</span><span>'
        'did yield <b class="mono" style="color:#3fb950">yes</b></span></div><div class="tl novad">no '
        'frame data for this event (fixture audio not present)</div><div class="stats"><div class="stat">'
        '<span class="k">caller onset</span><span class="v" style="color:#ff5a1f">n/a</span></div><div '
        'class="stat"><span class="k">time to yield</span><span class="v" style="color:#3fb950">'
        '0.54s</span></div><div class="stat"><span class="k">talk-over</span><span class="v" '
        'style="color:#ff5a1f">0.40s</span></div><div class="stat"><span class="k">response gap</span>'
        '<span class="v" style="color:#e6edf3">n/a</span></div><div class="stat"><span class="k">'
        'premature start</span><span class="v" style="color:#e6edf3">n/a</span></div></div><ul '
        'class="reasons"><li>expected &lt;500 ms, got 540 ms</li></ul><details class="transcript">'
        '<summary>Transcript (context, not a score)</summary><div class="tnote">Optional speech-to-text '
        'aid, aligned next to the timeline for a human or agent to read. It is NEVER fed back into the '
        'measurement above: did_yield, talk-over, time to yield, and the PASS/FAIL verdict are '
        'unaffected whether or not a transcript is attached.</div><div class="trows"><div class="trow">'
        '<span class="tx">Thanks! [pause] Is the total $20?</span></div></div></details></section>'
        '<details class="card thresholds"><summary>Thresholds used</summary><div class="tnote">Every '
        'value the scorer read. Same audio and config reproduce every number above.</div><div '
        'class="thgrid"><div class="th"><span class="k">frame_ms</span><span class="v mono">20.0</span>'
        '</div><div class="th"><span class="k">hop_ms</span><span class="v mono">10.0</span></div><div '
        'class="th"><span class="k">yield_hangover_sec</span><span class="v mono">0.2</span></div><div '
        'class="th"><span class="k">max_search_sec</span><span class="v mono">3.0</span></div><div '
        'class="th"><span class="k">caller_proximity_sec</span><span class="v mono">0.5</span></div><div '
        'class="th"><span class="k">turn_end_silence_sec</span><span class="v mono">0.2</span></div><div '
        'class="th"><span class="k">premature_tolerance_sec</span><span class="v mono">0.05</span></div>'
        '</div><table class="vadtab"><thead><tr><th>VAD parameter</th><th>caller</th><th>agent</th></tr>'
        '</thead><tbody><tr><td class="mono">rel_db</td><td class="mono">15.0</td><td class="mono">'
        '15.0</td></tr><tr><td class="mono">abs_gate_db</td><td class="mono">-60.0</td><td class="mono">'
        '-60.0</td></tr><tr><td class="mono">hangover_sec</td><td class="mono">0.15</td><td class="mono">'
        '0.15</td></tr><tr><td class="mono">trim_tail_to_raw</td><td class="mono">True</td><td '
        'class="mono">True</td></tr><tr><td class="mono">noise_percentile</td><td class="mono">0.1</td>'
        '<td class="mono">0.1</td></tr><tr><td class="mono">dyn_margin_db</td><td class="mono">22.0</td>'
        '<td class="mono">22.0</td></tr></tbody></table></details></main><footer class="foot"><div '
        'class="fline"><b>Method.</b> energy-based VAD framing over aligned caller/agent channels; three '
        'objective timing signals (did_yield, seconds_to_yield, talk_over). Deterministic given the same '
        'audio and config, with an explicit ceiling; every threshold above is an exposed parameter and '
        'every frame is inspectable. No accuracy score. <a '
        'href="https://hotato.dev/docs/how-it-works.html#scope">What this measures, and what it does '
        'not</a>.</div></footer></div></body></html>\n'
    )
    assert actual.encode('utf-8') == expected.encode('utf-8')
