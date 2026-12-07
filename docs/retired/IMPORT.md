> Retired: this page documents a command that goes in the next release. See [RETIRED.md](../RETIRED.md).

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
hotato test run hotato-tests/roark/scenarios     # run what was imported
```

## What it writes

Under `--out` (default `hotato-tests/<vendor>`):

| File | What it holds | Used by |
|---|---|---|
| `scenarios/NNN-<name>.yaml` | one test case each: persona, goal, success criteria, forbidden behaviours, expected tool calls, variables, repeat, max turns | `hotato test run` ([TESTS.md](../TESTS.md)) |
| `incomplete/<name>.json` | cases with no success criterion; add one, then move the file into `scenarios/` | edit by hand |
| `assertions.json` | exact and regex transcript checks (`assert.v1`) | `hotato assert run --assertions` ([ASSERTIONS.md](../ASSERTIONS.md)) |
| `rubrics.json` | LLM-judged metrics as judge rubrics (`rubric.v1`) | `hotato rubric run --rubrics` ([RUBRIC.md](../RUBRIC.md)) |
| `import-report.json` | every mapped field, every unmapped field with its value and reason, warnings | you |

Each case keeps a `notes` list (for example "the persona is generic; Coval keeps
personas in its persona library") and the vendor's own id.

A second import into a non-empty `--out` is refused; pass `--force` to
replace it. `--format json` prints the report instead of the text summary.

Exit codes: 0 imported; 2 bad input (an unknown vendor, a missing or malformed
export, `--api` with no key, an API error, no tests found, or a non-empty
`--out` without `--force`).

## API access

`--api` reads the key from the environment and sends it only to the vendor's
API host (or to `--base-url`, for a regional or self-hosted endpoint). `--id`
narrows what is fetched; it can be repeated.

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
| one case per digital human x persona | one case |
| `digital_humans[].human_name`, simulation name | case name |
| `digital_humans[].description` | goal |
| `digital_humans[].success_criteria` | success criteria |
| `personas[].name`, `role_description`, `language`, `accent`, `gender`, behaviour fields | persona text |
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
| `kind: flow`, `type: improv`: the happy path and each edge case | one case each |
| `happyPath.prompt`, `openingLine`, edge-case prompt | goal |
| `expectations` | success criteria |
| `kind: flow`, `type: scripted`: customer turns | goal (turns in order) |
| scripted agent turns | success criteria ("The agent covers: ...") |
| `kind: persona`: language, accent, gender, age, emotion, pace, clarity, noise, `backstoryPrompt` | persona text |
| environment (background noise) | persona text |
| `kind: metric`, `calculationType: LLM_JUDGE` | judge rubric |
| `kind: simulationPlan`: `iterations` | `repeat` on its cases |
| THRESHOLD and HTTP_REQUEST metrics, silence nodes, idle messages, plan pass rates and schedules | not mapped, kept in the report |

## Coval

Input: a test-set `.csv` or `.xlsx` (<https://docs.coval.ai/concepts/test-sets/create>),
or API JSON (<https://docs.coval.ai/api-reference/v1/introduction>). API:
`GET /v1/test-cases` (paged by `page_token`) and `GET /v1/metrics`.

| Coval field | hotato |
|---|---|
| `input` / `input_str` | goal |
| `expected_behaviors` (JSON array, comma list or one string) | success criteria |
| `expected_output_str` | success criterion ("The agent's answer matches: ...") |
| `metadata`, `simulation_metadata_input`, extra columns | case variables |
| `METRIC_LLM_BINARY` and other LLM metrics | judge rubric |
| `METRIC_TRANSCRIPT_REGEX` | `assert.v1` regex check |
| audio and timing metrics, `metric_input`, rows with no input | not mapped, kept in the report |

Coval keeps personas in its persona library, not in the test set, so cases get
a generic persona and a note to edit it.

## Vapi

Input: Vapi API JSON saved to disk (<https://api.vapi.ai/api-json>,
<https://docs.vapi.ai/observability/simulations-overview>). API: the
`/eval/simulation/*` endpoints, `/eval` and, where the account still has it,
`/test-suite` (a 404 there is skipped).

| Vapi object / field | hotato |
|---|---|
| simulation (scenario x personality) | one case |
| scenario `instructions`, personality first message | goal |
| personality `assistant` system prompt | persona |
| scenario `evaluations[]` | success criteria |
| a scenario no simulation uses | one case, generic persona |
| chat eval user turns | goal (turns in order) |
| chat eval `judgePlan` exact / regex | `assert.v1` checks |
| chat eval `judgePlan` ai | success criteria |
| chat eval `toolCalls` | expected tool calls |
| test-suite test `script`, `scorers[].rubric`, `numAttempts` | goal, success criteria, repeat |
| tool mocks, latency expectations, hooks, tester voice, recorded assistant content, Slack webhooks | not mapped, kept in the report |

## ElevenLabs

Input: agent test JSON as `GET /v1/convai/agent-testing/{test_id}` returns it
(<https://elevenlabs.io/docs/eleven-agents/api-reference/tests/get>). API: lists
`/v1/convai/agent-testing` (cursor-paged), then fetches each test; folders are
skipped.

| ElevenLabs field | hotato |
|---|---|
| `name` | case name |
| `chat_history` user turns | goal ("Say: ...", in order) |
| `simulation_scenario` | goal |
| `success_condition`, `success_conditions[]` | success criteria |
| llm test: first success / failure example | judge rubric pass / fail example |
| tool test: `referenced_tool` + exact parameters | expected tool call |
| tool test: regex / llm parameter checks | success criteria |
| tool test: `verify_absence` | forbidden behaviour |
| `simulation_max_turns` | max turns |
| `dynamic_variables` | case variables |
| recorded agent turns, extra examples, tool mocks, model choices | not mapped, kept in the report |

Tool calls are named by their ElevenLabs tool id; rename them to the tool name
your agent reports (each such case carries a note).

## Cekura

Input: scenario, metric and personality JSON from
`cekura scenarios list --format json` or the API
(<https://docs.cekura.ai/cli-sdk/cli>, <https://docs.cekura.ai/openapi.json>).
API: `GET /test_framework/v2/scenarios/`, `/test_framework/v2/metrics/`,
`/test_framework/v1/personalities/`, page-numbered.

| Cekura field | hotato |
|---|---|
| scenario | one case |
| `folder_path` + `name` | case name |
| personality (by id, or `personality_name`), `scenario_language` | persona |
| `instructions`, `first_message` | goal |
| `expected_outcome_prompt` | success criteria |
| `dynamic_variable_values` | case variables |
| LLM metrics (`prompt`, `description`) | judge rubric |
| Python metrics (`custom_code`) | not mapped; the code is kept in the report to port to a custom metric ([CUSTOM-METRICS.md](../CUSTOM-METRICS.md)) |
| conditional actions, `max_duration`, telephony, mocked tools | not mapped, kept in the report |

## Notes

- YAML is read with PyYAML when it is installed, otherwise with hotato's own
  reader (block scalars included).
- A placeholder with no value (for example `{{customer_name}}` with no
  variable) is written as a visible `<customer_name>` with a note, so the case
  loads.
- Non-binary metrics (scales, enums) are written as pass/fail rubrics with a
  warning to state the pass bar.
