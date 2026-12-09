# Import tests from another platform

`hotato import <vendor>` reads tests written for another voice-agent testing
platform and writes them as hotato's own files. It works from a saved export
file, or from the vendor's API with `--api`. Every field it could not map is
listed in a report, together with its value and the reason, so nothing is
dropped without a record.

Supported vendors: Bluejay, Roark, Coval, Vapi, ElevenLabs and Cekura.

```sh
hotato import roark ./roark                      # a saved config directory
hotato import coval test-set.csv --out tests/coval
hotato import vapi --api                         # reads $VAPI_API_KEY
hotato import bluejay --api --id simulation:sim_123
```

Then run what was imported:

```sh
hotato suite run hotato-tests/roark/suite.json --agent my-agent --no-registry
hotato simulate hotato-tests/roark/scenarios/001-NAME.scenario.json \
  --chat http://127.0.0.1:8080/chat --out sim
hotato judge run --rubrics hotato-tests/roark/checks/001-NAME.rubrics.json \
  --transcript sim/chat-transcript.json
```

`suite run` is offline: each test's scripted caller plays against a mock
agent that makes the source test's expected tool calls, so it checks that
every imported test loads, renders and is wired to its checks; the
model-judged criteria are scored by your local model (advisory). To test your
agent, drive it with `simulate --chat` (or `--audio` for the caller's voice)
and score the transcript with `judge run` and `judge assert`.

## What it writes

Under `--out` (default `hotato-tests/<vendor>`):

| File | What it holds | Command that runs it |
|---|---|---|
| `scenarios/NNN-<name>.scenario.json` | one scripted caller per test (`scenario.v1`): the source's turns or opening line, else its goal as the opening line; `{{name}}` placeholders as variables; expected tool calls as the mock agent; `repeat` as repetitions | `hotato simulate` ([SIMULATE.md](SIMULATE.md)) |
| `tests/NNN-<name>.test.json` | one conversation-test per test: persona and goal, expected tool calls as `tool_call` checks, success criteria and forbidden behaviours as model-judged rubrics | `hotato suite run` |
| `suite.json` | every written test (`suite.v1`) | `hotato suite run suite.json --agent ID` |
| `checks/NNN-<name>.rubrics.json` | the test's success criteria and forbidden behaviours as a rubrics file | `hotato judge run --rubrics` ([JUDGE.md](JUDGE.md)) |
| `personas/<name>.json` | a persona with the accent, language, emotion, pace, interruption style or background the source names | `hotato simulate --persona` |
| `incomplete/NNN-<name>.json` | tests with no success criterion; add one, then import again | edit by hand |
| `assertions.json` | the vendor's exact and regex transcript checks (`assert.v1`) | `hotato judge assert --assertions` |
| `rubrics.json` | the vendor's LLM-judged metrics (`rubric.v1`) | `hotato judge run --rubrics` |
| `import-report.json` | every mapped field and the file it went to, every unmapped field with its value and reason, the files each test became, notes | you |

A source persona trait with no hotato voice setting (age, gender, clarity) stays
in the test's `caller.persona` text and is listed in that test's notes. A
variable the caller never says stays in the test's `caller.facts`. A turn cap
(`max_turns`) is not mapped: a scenario's length is its caller script.

A second import into a non-empty `--out` is refused; pass `--force` to
replace it. `--format json` prints the report instead of the text summary.

Exit codes: 0 imported; 2 bad input (an unknown vendor, a missing or malformed
export, `--api` with no key, an API error, no tests found, or a non-empty
`--out` without `--force`).

## API access

`--api` reads the key from the environment and sends it only to the vendor's
API host (or to `--base-url`, for a regional or self-hosted endpoint: https,
or http only to localhost). The key is never printed; an error message that
echoes it shows `[redacted]`. With no key, the import exits 2 and names the
variable. `--id` narrows what is fetched; it can be repeated.

| Vendor | Key (first set wins) | Auth header | Base URL | `--id` |
|---|---|---|---|---|
| Bluejay | `BLUEJAY_API_KEY` | `X-API-Key` | `https://api.getbluejay.ai` | required: `simulation:<id>` (default type), `agent:<id>`, `digital_human:<id>`, `custom_metric:<id>` |
| Roark | `ROARK_API_BEARER_TOKEN`, `ROARK_API_KEY` | `Authorization: Bearer` | `https://api.roark.ai` | flow names or ids to keep |
| Coval | `COVAL_API_KEY` | `X-API-Key` | `https://api.coval.dev` | test-set ids to keep |
| Vapi | `VAPI_API_KEY` | `Authorization: Bearer` | `https://api.vapi.ai` | simulation, simulation suite, eval or test-suite ids to keep |
| ElevenLabs | `ELEVENLABS_API_KEY`, `XI_API_KEY` | `xi-api-key` | `https://api.elevenlabs.io` | test ids (else every test is listed and fetched) |
| Cekura | `CEKURA_API_KEY` | `X-CEKURA-API-KEY` | `https://api.cekura.ai` | agent ids |

All list calls are paged to the end. Requests are GETs only; nothing is
written to the vendor.

## Bluejay

Input: a Bluejay as Code YAML file, or a directory of them
(<https://docs.getbluejay.ai/bluejay-as-code/overview>). API:
`GET /v1/bluejay-as-code/{root_type}/{root_id}` returns the same YAML. There is
no documented list call, so `--api` needs `--id`.

| Bluejay field | hotato |
|---|---|
| one test per digital human x persona | one test |
| `digital_humans[].human_name`, simulation name | test name |
| `digital_humans[].description` | goal (the caller's opening line) |
| `digital_humans[].success_criteria` | success criteria |
| `personas[].name`, `role_description`, `language`, `accent`, `gender` | persona text; accent and language also in `personas/` |
| `custom_metrics[].prompt` | judge rubric criterion |
| `agents[]` (system prompt, voice, tools) | not mapped: the agent is what hotato tests |
| personas no digital human uses, unknown fields | not mapped, kept in the report |

## Roark

Input: the Roark config directory, or one YAML file
(<https://docs.roark.ai/documentation/config-as-code/overview>, schema
<https://roark.ai/roark-config.schema.json>). `file://` references are resolved
against the config root. API: `GET /v1/persona`, `/v1/customer-flow`,
`/v1/metric/definitions`, `/v1/simulation/plan`, cursor-paged.

| Roark field | hotato |
|---|---|
| `kind: flow`, `type: improv`: the happy path and each edge case | one test each |
| `happyPath.prompt`, edge-case prompt | goal |
| `openingLine` | the caller's opening line |
| `expectations` | success criteria |
| `kind: flow`, `type: scripted`: customer turns | caller script (turns in order) |
| scripted agent turns | success criteria ("The agent covers: ...") |
| `kind: persona`: language, accent, gender, age, emotion, pace, clarity, noise, `backstoryPrompt` | persona text; language, accent, emotion, pace, interruptions and noise also in `personas/` |
| environment (background noise) | persona text and `personas/` background |
| `kind: metric`, `calculationType: LLM_JUDGE` | judge rubric |
| `kind: simulationPlan`: `iterations` | repetitions on its tests |
| THRESHOLD and HTTP_REQUEST metrics, silence nodes, idle messages, plan pass rates and schedules | not mapped, kept in the report |

## Coval

Input: a test-set `.csv` or `.xlsx` (<https://docs.coval.ai/concepts/test-sets/create>),
or API JSON (<https://docs.coval.ai/api-reference/v1/introduction>). API:
`GET /v1/test-cases` (paged by `page_token`) and `GET /v1/metrics`.

| Coval field | hotato |
|---|---|
| `input` / `input_str` | goal (the caller's opening line) |
| `expected_behaviors` (JSON array, comma list or one string) | success criteria |
| `expected_output_str` | success criterion ("The agent's answer matches: ...") |
| `metadata`, `simulation_metadata_input`, extra columns | test `caller.facts` |
| `METRIC_LLM_BINARY` and other LLM metrics | judge rubric |
| `METRIC_TRANSCRIPT_REGEX` | `assert.v1` regex check |
| audio and timing metrics, `metric_input`, rows with no input | not mapped, kept in the report |

Coval keeps personas in its persona library, not in the test set, so tests get
a generic persona and a note to edit it.

## Vapi

Input: Vapi API JSON saved to disk (<https://api.vapi.ai/api-json>,
<https://docs.vapi.ai/observability/simulations-overview>). API: the
`/eval/simulation/*` endpoints, `/eval` and, where the account still has it,
`/test-suite` (a 404 there is skipped).

| Vapi object / field | hotato |
|---|---|
| simulation (scenario x personality) | one test |
| scenario `instructions` | goal |
| personality first message | the caller's opening line |
| personality `assistant` system prompt | persona |
| scenario `evaluations[]` | success criteria |
| a scenario no simulation uses | one test, generic persona |
| chat eval user turns | caller script (turns in order) |
| chat eval `judgePlan` exact / regex | `assert.v1` checks |
| chat eval `judgePlan` ai | success criteria |
| chat eval `toolCalls` | `tool_call` checks and the mock agent |
| test-suite test `script`, `scorers[].rubric`, `numAttempts` | goal, success criteria, repetitions |
| tool mocks, latency expectations, hooks, tester voice, recorded assistant content | not mapped, kept in the report |
| Slack webhooks, API keys, bearer tokens | not mapped; masked in the report |

## ElevenLabs

Input: agent test JSON as `GET /v1/convai/agent-testing/{test_id}` returns it
(<https://elevenlabs.io/docs/eleven-agents/api-reference/tests/get>). API: lists
`/v1/convai/agent-testing` (cursor-paged), then fetches each test; folders are
skipped.

| ElevenLabs field | hotato |
|---|---|
| `name` | test name |
| `chat_history` user turns | caller script (in order) |
| `simulation_scenario` | goal |
| `success_condition`, `success_conditions[]` | success criteria |
| llm test: first success / failure example | judge rubric pass / fail example |
| tool test: `referenced_tool` + exact parameters | `tool_call` check and the mock agent |
| tool test: regex / llm parameter checks | success criteria |
| tool test: `verify_absence` | forbidden behaviour |
| `simulation_max_turns` | not mapped (a scenario's length is its script) |
| `dynamic_variables` | scenario variables when the caller says them, else test `caller.facts` |
| recorded agent turns, extra examples, tool mocks, model choices | not mapped, kept in the report |

Tool calls are named by their ElevenLabs tool id; rename them to the tool name
your agent reports (each such test carries a note).

## Cekura

Input: scenario, metric and personality JSON from
`cekura scenarios list --format json` or the API
(<https://docs.cekura.ai/cli-sdk/cli>, <https://docs.cekura.ai/openapi.json>).
API: `GET /test_framework/v2/scenarios/`, `/test_framework/v2/metrics/`,
`/test_framework/v1/personalities/`, page-numbered.

| Cekura field | hotato |
|---|---|
| scenario | one test |
| `folder_path` + `name` | test name |
| personality (by id, or `personality_name`), `scenario_language` | persona text; a non-English language also in `personas/` |
| `instructions` | goal |
| `first_message` | the caller's opening line |
| `expected_outcome_prompt` | success criteria |
| `dynamic_variable_values` | scenario variables when the caller says them, else test `caller.facts` |
| LLM metrics (`prompt`, `description`) | judge rubric |
| Python metrics (`custom_code`) | not mapped; the code is kept in the report to port to a custom metric (`hotato judge run --metrics`) |
| conditional actions, `max_duration`, telephony, mocked tools | not mapped, kept in the report |

## Notes

- YAML is read with PyYAML when it is installed, otherwise with hotato's own
  reader (block scalars included).
- A placeholder with no value (for example `{{customer_name}}` with no
  variable) is written as a visible `<customer_name>` with a note, so the
  scenario loads.
- Non-binary metrics (scales, enums) are written as pass/fail rubrics with a
  warning to state the pass bar.
