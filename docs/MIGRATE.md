# Moving from a hosted tool

You have voice-agent tests in a hosted testing platform and want to run them
with hotato, an MIT-licensed command-line tool that runs on your own machine.
This page covers two routes:

1. **Bring the tests over.** `hotato import` reads the tests you wrote in the
   platform and writes them as plain files you keep in your repo.
2. **Check recorded calls.** `hotato check` reads call recordings exported from
   the platform and reports the incidents in them.

Both routes run offline. Each output below came from running hotato on
the small sample files in `tests/fixtures/import/`.

## 1. Bring the tests over

`hotato import <tool> <file or folder>` takes a saved export, or `--api` to
fetch with your own key. It writes one scenario (a scripted caller) and one test
per source test, plus rubrics (model-judged checks) and a report. Every field
with no hotato equivalent is listed in `import-report.json` with its value and
the reason. Field-by-field maps for each tool: [IMPORT.md](IMPORT.md).

The importers are built from each vendor's published formats, not run against
live accounts.

Each import ends with the two ways to a first result on your own agent:

- `hotato check CALL.wav` on a recording of one of its calls. Fastest: no
  endpoint and no imported file.
- `hotato simulate <scenario> --chat URL --out sim` sends the imported caller
  to your agent's chat endpoint, then `hotato judge run --rubrics ... --transcript
  sim/chat-transcript.json` scores the reply with the imported rubrics.

A test listed under `NEEDS AN OPENING LINE` (or `NEEDS THE CALLER'S WORDS`)
describes its caller without giving the words. Write them in the file and field
named there.

`hotato suite run` plays the files offline against a mock agent. It never
contacts your agent, and an import run that way has no verdict (exit 2).

### Bluejay

Input: a Bluejay as Code YAML file, or a folder of them.

```sh
hotato import bluejay tests/fixtures/import/bluejay --out hotato-tests/bluejay
```

```text
imported 2 test(s) from bluejay (tests/fixtures/import/bluejay)
  2 scenario(s) in hotato-tests/bluejay/scenarios/ and test(s) in hotato-tests/bluejay/tests/, listed in hotato-tests/bluejay/suite.json
  2 persona file(s) in hotato-tests/bluejay/personas/
  1 judge rubric(s) in hotato-tests/bluejay/rubrics.json
mapped 12 source field(s):
  custom_metrics[].name -> rubrics[].id
  custom_metrics[].prompt -> rubrics[].criterion
  digital_humans[].description -> scenario goal.target + test caller.goal
  digital_humans[].human_name -> test and scenario name
  digital_humans[].persona_ids -> test caller.persona + personas/*.json
  digital_humans[].simulations -> test and scenario name (prefix)
  digital_humans[].success_criteria -> test rubric lane + checks/*.rubrics.json
  personas[].accent -> test caller.persona + personas/*.json
  personas[].gender -> test caller.persona + personas/*.json
  personas[].language -> test caller.persona + personas/*.json
  personas[].name -> test caller.persona + personas/*.json
  personas[].role_description -> test caller.persona + personas/*.json
NOT mapped (3 source field(s); values in import-report.json):
  agents[].system_prompt (1x)
  digital_humans[].voicemail_behavior (1x)
  personas[] (1x)
report: hotato-tests/bluejay/import-report.json
NEEDS AN OPENING LINE: 2 of 2 test(s). The source describes the caller there but not what the caller says, and no line was made up.
  Write the caller's words in the field named under each file (add more turns after it if the call needs them):
    hotato-tests/bluejay/scenarios/001-scheduling-coverage-maria-alvarez-careful-retiree.scenario.json
      caller.script[0].say  (source: New patient booking her first physical with Dr. Patel.)
    hotato-tests/bluejay/scenarios/002-scheduling-coverage-maria-alvarez-busy-parent.scenario.json
      caller.script[0].say  (source: New patient booking her first physical with Dr. Patel.)
next, for a first result on your own agent:
  hotato check CALL.wav
    fastest: a recording of one of its calls, no endpoint and no imported file needed
  hotato simulate hotato-tests/bluejay/scenarios/001-scheduling-coverage-maria-alvarez-careful-retiree.scenario.json --chat http://127.0.0.1:8080/chat --out sim
    the imported caller against your agent: put your agent's chat endpoint in the URL (add --egress-opt-in when it is not on this machine), after you write the caller's words
  hotato judge run --rubrics hotato-tests/bluejay/checks/001-scheduling-coverage-maria-alvarez-careful-retiree.rubrics.json --transcript sim/chat-transcript.json
    then score that conversation (needs a local model)
hotato suite run is offline and never contacts your agent: it is not a test of your agent.
```

### Roark

Input: the Roark config folder, if you keep your tests as config files. Tests
built in the dashboard come over with `--api`.

```sh
hotato import roark tests/fixtures/import/roark --out hotato-tests/roark
```

```text
imported 3 test(s) from roark (tests/fixtures/import/roark)
  3 scenario(s) in hotato-tests/roark/scenarios/ and test(s) in hotato-tests/roark/tests/, listed in hotato-tests/roark/suite.json
  1 persona file(s) in hotato-tests/roark/personas/
  1 judge rubric(s) in hotato-tests/roark/rubrics.json
mapped 20 source field(s):
  flow[].edgeCases -> one case each
  flow[].edgeCases[].expectations -> test rubric lane + checks/*.rubrics.json
  flow[].edgeCases[].includeFlowExpectations -> test rubric lane + checks/*.rubrics.json
  flow[].edgeCases[].name -> test and scenario name
  flow[].edgeCases[].prompt -> scenario goal.target + test caller.goal
  flow[].expectations -> test rubric lane + checks/*.rubrics.json
  flow[].folder -> test and scenario name (prefix)
  flow[].graph -> scenario caller.script + success_criteria
  flow[].happyPath.environment -> test caller.persona + personas/*.json
  flow[].happyPath.expectations -> test rubric lane + checks/*.rubrics.json
  flow[].happyPath.openingLine -> scenario caller.script
  flow[].happyPath.persona -> test caller.persona + personas/*.json
  flow[].happyPath.prompt -> scenario goal.target + test caller.goal
  flow[].name -> test and scenario name
  metric[].displayName -> rubrics[].criterion
  metric[].falseLabel -> rubrics[].criterion
  metric[].name -> rubrics[].id
  metric[].prompt -> rubrics[].criterion
  metric[].trueLabel -> rubrics[].criterion
  metric[].type -> rubrics[].criterion
NOT mapped (10 source field(s); values in import-report.json):
  flow[].adherence (1x)
  flow[].graph[] (1x)
  flow[].holdMode (1x)
  metric[] (1x)
  persona[].idleMessages (2x)
  simulationPlan[].agentEndpoints (1x)
  simulationPlan[].direction (1x)
  simulationPlan[].maxDurationSeconds (1x)
  simulationPlan[].metrics (1x)
  simulationPlan[].metrics[].minPassRate (1x)
report: hotato-tests/roark/import-report.json
NEEDS AN OPENING LINE: 2 of 3 test(s). The source describes the caller there but not what the caller says, and no line was made up.
  Write the caller's words in the field named under each file (add more turns after it if the call needs them):
    hotato-tests/roark/scenarios/002-scheduling-rebook-cleaning-escalates.scenario.json
      caller.script[0].say  (source: You demand a manager and refuse the first slot offered.)
    hotato-tests/roark/scenarios/003-hours-check.scenario.json
      caller.script[0].say  (source: What time do you open on Saturday?)
next, for a first result on your own agent:
  hotato check CALL.wav
    fastest: a recording of one of its calls, no endpoint and no imported file needed
  hotato simulate hotato-tests/roark/scenarios/001-scheduling-rebook-cleaning.scenario.json --chat http://127.0.0.1:8080/chat --out sim
    the imported caller against your agent: put your agent's chat endpoint in the URL (add --egress-opt-in when it is not on this machine)
  hotato judge run --rubrics hotato-tests/roark/checks/001-scheduling-rebook-cleaning.rubrics.json --transcript sim/chat-transcript.json
    then score that conversation (needs a local model)
hotato suite run is offline and never contacts your agent: it is not a test of your agent.
```

### Coval

Input: a test-set CSV or XLSX, or API JSON.

```sh
hotato import coval tests/fixtures/import/coval/test-set.csv --out hotato-tests/coval
```

```text
imported 3 test(s) from coval (tests/fixtures/import/coval/test-set.csv)
  2 scenario(s) in hotato-tests/coval/scenarios/ and test(s) in hotato-tests/coval/tests/, listed in hotato-tests/coval/suite.json
  1 incomplete, not in the suite (no success criterion hotato can judge): hotato-tests/coval/incomplete/; add one in the source and import again
mapped 5 source field(s):
  rows[].expected_behaviors -> test rubric lane + checks/*.rubrics.json
  rows[].input -> scenario goal.target + test caller.goal
  rows[].metadata -> scenario variables + test caller.facts
  rows[].priority -> scenario variables + test caller.facts
  rows[].type -> scenario goal.target + test caller.goal
NOT mapped (1 source field(s); values in import-report.json):
  rows[] (1x)
report: hotato-tests/coval/import-report.json
NEEDS AN OPENING LINE: 1 of 2 test(s). The source describes the caller there but not what the caller says, and no line was made up.
  Write the caller's words in the field named under each file (add more turns after it if the call needs them):
    hotato-tests/coval/scenarios/001-caller-asks-to-move-tuesday-appointment-to-thursday.scenario.json
      caller.script[0].say  (source: Caller asks to move Tuesday appointment to Thursday)
next, for a first result on your own agent:
  hotato check CALL.wav
    fastest: a recording of one of its calls, no endpoint and no imported file needed
  hotato simulate hotato-tests/coval/scenarios/002-user-i-want-to-cancel-my-plan.scenario.json --chat http://127.0.0.1:8080/chat --out sim
    the imported caller against your agent: put your agent's chat endpoint in the URL (add --egress-opt-in when it is not on this machine)
  hotato judge run --rubrics hotato-tests/coval/checks/002-user-i-want-to-cancel-my-plan.rubrics.json --transcript sim/chat-transcript.json
    then score that conversation (needs a local model)
hotato suite run is offline and never contacts your agent: it is not a test of your agent.
```

### Vapi

Input: API JSON saved to disk.

```sh
hotato import vapi tests/fixtures/import/vapi --out hotato-tests/vapi
```

```text
imported 4 test(s) from vapi (tests/fixtures/import/vapi)
  4 scenario(s) in hotato-tests/vapi/scenarios/ and test(s) in hotato-tests/vapi/tests/, listed in hotato-tests/vapi/suite.json
  2 deterministic check(s) in hotato-tests/vapi/assertions.json
mapped 22 source field(s):
  eval[].messages -> scenario caller.script + checks
  eval[].messages[].content -> scenario caller.script
  eval[].messages[].judgePlan.content -> assertions[] (phrase) + case.success_criteria
  eval[].messages[].judgePlan.model.messages -> test rubric lane + checks/*.rubrics.json
  eval[].messages[].judgePlan.toolCalls -> test tool_call checks + scenario agent_mock.tools
  eval[].name -> test and scenario name
  personality[].assistant.firstMessage -> scenario caller.script
  personality[].assistant.model.messages -> test caller.persona + personas/*.json
  personality[].name -> test caller.persona + personas/*.json
  scenario[].evaluations[].comparator -> test rubric lane + checks/*.rubrics.json
  scenario[].evaluations[].required -> test rubric lane + checks/*.rubrics.json
  scenario[].evaluations[].structuredOutput.description -> test rubric lane + checks/*.rubrics.json
  scenario[].evaluations[].structuredOutput.name -> test rubric lane + checks/*.rubrics.json
  scenario[].evaluations[].structuredOutput.schema -> test rubric lane + checks/*.rubrics.json
  scenario[].evaluations[].structuredOutput.type -> test rubric lane + checks/*.rubrics.json
  scenario[].evaluations[].value -> test rubric lane + checks/*.rubrics.json
  scenario[].instructions -> scenario goal.target + test caller.goal
  scenario[].name -> test and scenario name
  test[].name -> test and scenario name
  test[].numAttempts -> scenario variation_matrix.repetitions + test repetitions
  test[].scorers[].rubric -> test rubric lane + checks/*.rubrics.json
  test[].script -> scenario goal.target + test caller.goal
NOT mapped (7 source field(s); values in import-report.json):
  eval[].messages[].content (1x)
  personality[].assistant.voice (1x)
  scenario[].evaluations[].metric (1x)
  scenario[].evaluations[].structuredOutputId (1x)
  scenario[].latencyExpectations (1x)
  scenario[].toolMocks (1x)
  suite[].slackWebhookUrl (1x)
note: 1 check(s) are only an id of a structured output kept in Vapi, so they were not written as criteria. Save GET https://api.vapi.ai/structured-output/{id} as a .json file next to the export and import that folder, or use --api. Ids: so_99
report: hotato-tests/vapi/import-report.json
NEEDS AN OPENING LINE: 2 of 4 test(s). The source describes the caller there but not what the caller says, and no line was made up.
  Write the caller's words in the field named under each file (add more turns after it if the call needs them):
    hotato-tests/vapi/scenarios/002-ask-opening-hours.scenario.json
      caller.script[0].say  (source: Ask when the clinic opens on Saturday.)
    hotato-tests/vapi/scenarios/004-legacy-refund-test.scenario.json
      caller.script[0].say  (source: You want a refund for a double charge.)
next, for a first result on your own agent:
  hotato check CALL.wav
    fastest: a recording of one of its calls, no endpoint and no imported file needed
  hotato simulate hotato-tests/vapi/scenarios/001-scheduling-maria-reschedules.scenario.json --chat http://127.0.0.1:8080/chat --out sim
    the imported caller against your agent: put your agent's chat endpoint in the URL (add --egress-opt-in when it is not on this machine)
  hotato judge run --rubrics hotato-tests/vapi/checks/001-scheduling-maria-reschedules.rubrics.json --transcript sim/chat-transcript.json
    then score that conversation (needs a local model)
hotato suite run is offline and never contacts your agent: it is not a test of your agent.
```

### ElevenLabs

Input: agent-test JSON.

```sh
hotato import elevenlabs tests/fixtures/import/elevenlabs --out hotato-tests/elevenlabs
```

```text
imported 4 test(s) from elevenlabs (tests/fixtures/import/elevenlabs)
  4 scenario(s) in hotato-tests/elevenlabs/scenarios/ and test(s) in hotato-tests/elevenlabs/tests/, listed in hotato-tests/elevenlabs/suite.json
  1 judge rubric(s) in hotato-tests/elevenlabs/rubrics.json
mapped 11 source field(s):
  test[].chat_history -> scenario caller.script (user turns)
  test[].dynamic_variables -> scenario variables + test caller.facts
  test[].failure_examples -> rubrics[].examples.fail
  test[].name -> test and scenario name
  test[].simulation_scenario -> scenario goal.target + test caller.goal
  test[].success_condition -> test rubric lane + checks/*.rubrics.json
  test[].success_conditions -> test rubric lane + checks/*.rubrics.json
  test[].success_examples -> rubrics[].examples.pass
  test[].tool_call_parameters.parameters[] -> test tool_call checks + scenario agent_mock.tools[].arguments
  test[].tool_call_parameters.referenced_tool -> test tool_call checks + scenario agent_mock.tools[].name
  test[].tool_call_parameters.verify_absence -> test rubric lane (never) + checks/*.rubrics.json
NOT mapped (5 source field(s); values in import-report.json):
  test[].chat_history[] (1x)
  test[].evaluation_model (1x)
  test[].simulation_max_turns (1x)
  test[].success_examples[] (1x)
  test[].tool_mock_config (1x)
report: hotato-tests/elevenlabs/import-report.json
NEEDS AN OPENING LINE: 1 of 4 test(s). The source describes the caller there but not what the caller says, and no line was made up.
  Write the caller's words in the field named under each file (add more turns after it if the call needs them):
    hotato-tests/elevenlabs/scenarios/003-refund-flow.scenario.json
      caller.script[0].say  (source: Angry customer wants a refund for a duplicate charge.)
next, for a first result on your own agent:
  hotato check CALL.wav
    fastest: a recording of one of its calls, no endpoint and no imported file needed
  hotato simulate hotato-tests/elevenlabs/scenarios/001-greets-politely.scenario.json --chat http://127.0.0.1:8080/chat --out sim
    the imported caller against your agent: put your agent's chat endpoint in the URL (add --egress-opt-in when it is not on this machine)
  hotato judge run --rubrics hotato-tests/elevenlabs/checks/001-greets-politely.rubrics.json --transcript sim/chat-transcript.json
    then score that conversation (needs a local model)
hotato suite run is offline and never contacts your agent: it is not a test of your agent.
```

### Cekura

Input: scenario and metric JSON.

```sh
hotato import cekura tests/fixtures/import/cekura --out hotato-tests/cekura
```

```text
imported 2 test(s) from cekura (tests/fixtures/import/cekura)
  1 scenario(s) in hotato-tests/cekura/scenarios/ and test(s) in hotato-tests/cekura/tests/, listed in hotato-tests/cekura/suite.json
  1 incomplete, not in the suite (no success criterion hotato can judge): hotato-tests/cekura/incomplete/; add one in the source and import again
  2 judge rubric(s) in hotato-tests/cekura/rubrics.json
mapped 14 source field(s):
  metric[].description -> rubrics[].criterion
  metric[].eval_type -> rubrics[].criterion
  metric[].name -> rubrics[].id
  metric[].prompt -> rubrics[].criterion
  scenario[].dynamic_variable_values -> scenario variables + test caller.facts
  scenario[].expected_outcome_prompt -> test rubric lane + checks/*.rubrics.json
  scenario[].first_message -> scenario caller.script
  scenario[].folder_path -> test and scenario name (prefix)
  scenario[].instructions -> scenario goal.target + test caller.goal
  scenario[].metrics -> rubrics.json (by name)
  scenario[].name -> test and scenario name
  scenario[].personality -> test caller.persona + personas/*.json
  scenario[].personality_name -> test caller.persona + personas/*.json
  scenario[].scenario_language -> test caller.persona + personas/*.json
NOT mapped (4 source field(s); values in import-report.json):
  metric[] (1x)
  metric[].simulation_enabled (1x)
  scenario[].conditional_actions (1x)
  scenario[].max_duration (1x)
note: metric CSAT: a numeric metric was written as a pass/fail rubric; edit its criterion to state the pass bar
report: hotato-tests/cekura/import-report.json
next, for a first result on your own agent:
  hotato check CALL.wav
    fastest: a recording of one of its calls, no endpoint and no imported file needed
  hotato simulate hotato-tests/cekura/scenarios/001-scheduling-reschedule-reschedule.scenario.json --chat http://127.0.0.1:8080/chat --out sim
    the imported caller against your agent: put your agent's chat endpoint in the URL (add --egress-opt-in when it is not on this machine)
  hotato judge run --rubrics hotato-tests/cekura/checks/001-scheduling-reschedule-reschedule.rubrics.json --transcript sim/chat-transcript.json
    then score that conversation (needs a local model)
hotato suite run is offline and never contacts your agent: it is not a test of your agent.
```

With `--api`, the key comes from the tool's environment variable and goes only
to that tool's API host; see [IMPORT.md](IMPORT.md#api-access) for each name.

## 2. Check recorded calls

Export call recordings from the platform (two channels, caller on one and agent
on the other, give the fullest report) and point `hotato check` at a file or a
folder. No account and no key; the audio stays on your machine.

```sh
hotato check --demo
```

```text
# the path line is shortened to <install path>; hotato prints the full absolute path
check --demo: the call bundled in this install
  <install path>/hotato/data/demo/failing/audio/fd-01-missed-interruption.example.wav
hotato check: fd-01-missed-interruption.example.wav  (6.5s, 2 channels, stereo)
  [CRITICAL] Did not stop when interrupted (barge-in)  t=2.00s  overlap=2.48s  agent did not go silent within 3.0s
      the caller took the floor and the agent kept talking over them for 2.48 s without going quiet within 3.0 s
      first setting to check (vapi): lower stopSpeakingPlan.voiceSeconds to 0.1 s if the caller was interrupting, not saying "mm-hm" (listen at 2.00 s); talked over the caller for 2.48 s without stopping; the audio shows that it kept going, not why, so this is the first setting to check
  1 incident: 1 critical, 0 warning
  report: hotato-output/local/listen-apx-6b6440627a76.html
  pin: apx-6b6440627a76  (incidents apx-6b6440627a76#1..#1)
```

`--demo` analyses a call bundled with hotato. For your own recordings:

```sh
hotato check calls/                        # one verdict line per call
hotato check call.wav --fail-on critical   # exit 1 on a critical incident, for CI
```

## 3. Comparison

Cells hold only what the linked page said when opened on 10 Dec 2026. An empty
cell means the page did not say.

| | hotato | Hamming | Coval | Cekura | Roark | Bluejay |
|---|---|---|---|---|---|---|
| Command-line tool | yes | | yes [2] | | yes [4] | |
| Fails a CI build on a finding or a score drop | yes (`--fail-on`) | yes [1] | | | | |
| Free way to start | free to install | | free trial [2] | | $50 credit [4] | free start [5] |
| Runs offline on your machine | yes | | | | | |
| MIT licence | yes | | | | | |

Sources, each opened on 10 Dec 2026:

1. Hamming home page, <https://hamming.ai>: "Run 50K+ concurrent calls in CI/CD and fail the build when scores drop."
2. Coval home page, <https://www.coval.ai/> (redirected from coval.dev): offers a "Start Free Trial" and says "To first simulation via CLI".
3. Cekura home page, <https://www.cekura.ai>: opened; it backs no cell in the table.
4. Roark home page, <https://roark.ai>: shows `roark get-started`, `roark config apply` and `roark simulation run`; offers "$50 in credit with a work email".
5. Bluejay home page, <https://getbluejay.ai>: offers "Start for Free".

The hotato column comes from this repository: the MIT `LICENSE`, the
`--fail-on` flag of `hotato check`, and the commands above.
