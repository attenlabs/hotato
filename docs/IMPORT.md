# Import tests from another platform

`hotato import <vendor>` reads tests written for another voice-agent testing
platform and writes them as hotato's own files. It works from a saved export
file, or from the vendor's API with `--api`. Every field it could not map is
listed in a report, together with its value and the reason, so nothing is
dropped without a record.

The importers are built from each vendor's published formats, not run against
live accounts. If an export of yours does not read, the error and
`import-report.json` name the field.

Supported vendors: Bluejay, Roark, Coval, Vapi, ElevenLabs and Cekura.

```sh
hotato import roark ./roark                      # a saved config directory
hotato import coval test-set.csv --out tests/coval
hotato import vapi --api                         # reads $VAPI_API_KEY
hotato import bluejay --api --id simulation:sim_123
```

Then get a first result on your own agent:

```sh
hotato check call.wav                            # fastest: one recorded call, no endpoint
hotato simulate hotato-tests/roark/scenarios/001-NAME.scenario.json \
  --chat http://127.0.0.1:8080/chat --out sim
hotato judge run --rubrics hotato-tests/roark/checks/001-NAME.rubrics.json \
  --transcript sim/chat-transcript.json
```

`hotato check` needs no imported file: it scores the timing of a recording of
one of your agent's calls. `hotato simulate --chat` plays an imported caller
against your agent's chat endpoint (or `--audio` for the caller's voice), and
`judge run` and `judge assert` score that transcript.

### Tests that need an opening line

Many tests describe the caller ("a patient who wants to rebook") and give no
words to say. hotato's caller says only what is written, and the import does not
make words up. Such a test is written with an empty first line:

```json
"caller": {"script": [{"say": ""}]}
```

The output lists each file under `NEEDS AN OPENING LINE` with the goal, and
`import-report.json` has the same under `needs_caller_lines`. Write what the
caller says first in `caller.script[0].say`, and add more turns after it if the
call needs them. A later turn the source only describes (a Roark
`CUSTOMER_TURN` such as "Takes the first slot") is left empty the same way and
named by its own field. Until then `simulate`, `scenario validate` and `suite run`
refuse that scenario (exit 2) and name the field.

### In the web app

The self-hosted app takes these files on its Scenarios page, under Import and
export. Choose `suite.json`, the files in `tests/` and the files in `scenarios/`
together, or a single test or caller script. A test and its caller script become
one saved scenario, with the criteria, the must-not lines and the expected tool
calls. A line nobody wrote yet stays as a visible blank, and the scenario does
not run until you fill it in. A file the app cannot read in full is refused, and
nothing is saved.

### Words the agent must or must not say

In a saved scenario, start a line with `says:` to check the agent's words, for
example `says: booked for Friday` under the expected outcome or `says: no refunds`
under must not. It matches whole words. An expected line has to stand inside one
agent reply. A must-not line is also found when the agent's words are split over
several replies, with no caller words and no end of a sentence between them, and the result shows each of
those replies. Capitals, spacing,
punctuation between words and the kind of apostrophe or hyphen don't matter. It
checks wording only: an agent that says "you're booked" has not proved that it
booked anything. A call without agent replies, or one that was cut short, is
shown as not judged, never as a pass.

### What `hotato suite run` says about an import

`suite run` is offline and never contacts your agent; `--agent` is a label.
It plays each scripted caller against the mock agent in the scenario file. An
imported test's mock makes the source test's expected tool calls, so matching
them says nothing about your agent and is reported INCONCLUSIVE. Model-judged
criteria are counted but not scored there. A freshly imported suite therefore
has no verdict and exits 2, with "YOUR AGENT WAS NOT TESTED" at the top.

## What it writes

Under `--out` (default `hotato-tests/<vendor>`):

| File | What it holds | Command that runs it |
|---|---|---|
| `scenarios/NNN-<name>.scenario.json` | one scripted caller per test (`scenario.v1`): the source's turns or opening line, else an empty line for you to fill, with the source's description in `goal.target`; `{{name}}` placeholders as variables; expected tool calls as the mock agent; `repeat` as repetitions | `hotato simulate` ([SIMULATE.md](SIMULATE.md)) |
| `tests/NNN-<name>.test.json` | one conversation-test per test: persona and goal, expected tool calls as `tool_call` checks, success criteria and forbidden behaviours as model-judged rubrics | `hotato suite run` (offline, mock agent) |
| `suite.json` | every written test (`suite.v1`) | `hotato suite run suite.json --agent ID` (offline, mock agent) |
| `checks/NNN-<name>.rubrics.json` | the test's success criteria and forbidden behaviours as a rubrics file | `hotato judge run --rubrics` ([JUDGE.md](JUDGE.md)) |
| `personas/<name>.json` | a persona with the accent, language, emotion, pace, interruption style or background the source names | `hotato simulate --persona` |
| `incomplete/NNN-<name>.json` | tests with no success criterion; add one, then import again | edit by hand |
| `assertions.json` | the vendor's exact and regex transcript checks (`assert.v1`) | `hotato judge assert --assertions` |
| `rubrics.json` | the vendor's LLM-judged metrics (`rubric.v1`) | `hotato judge run --rubrics` |
| `import-report.json` | every mapped field and the file it went to, every unmapped field with its value and reason, the files each test became, the tests that need an opening line, notes | you |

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
| Bluejay | `BLUEJAY_API_KEY` | `X-API-Key` | `https://api.getbluejay.ai` | required: `simulation:<id>` (default type), `agent:<id>`, `digital-human:<id>`, `custom-metric:<id>` (an underscore works too) |
| Roark | `ROARK_API_BEARER_TOKEN`, `ROARK_API_KEY` | `Authorization: Bearer` | `https://api.roark.ai` | flow names or ids to keep |
| Coval | `COVAL_API_KEY` | `X-API-Key` | `https://api.coval.dev` | test-set ids to keep |
| Vapi | `VAPI_API_KEY` | `Authorization: Bearer` | `https://api.vapi.ai` | simulation, simulation suite, eval or test-suite ids to keep |
| ElevenLabs | `ELEVENLABS_API_KEY`, `XI_API_KEY` | `xi-api-key` | `https://api.elevenlabs.io` | test ids (else every test is listed and fetched) |
| Cekura | `CEKURA_API_KEY` | `X-CEKURA-API-KEY` | `https://api.cekura.ai` | agent ids |

List calls are paged to the end. For Vapi, whose lists do not all say where they
end, a list that may be incomplete is named in the output. Requests are GETs only; nothing is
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
| `digital_humans[].description` | goal; the test needs an opening line |
| `digital_humans[].success_criteria` | success criteria |
| `personas[].name`, `role_description`, `language`, `accent`, `gender` | persona text; accent and language also in `personas/` |
| `custom_metrics[].prompt` | judge rubric criterion |
| `agents[]` (system prompt, voice, tools) | not mapped: the agent is what hotato tests |
| personas no digital human uses, unknown fields | not mapped, kept in the report |

## Roark

Two routes, depending on where your tests live:

- **You keep them as config files** (the folder `roark config apply` reads):
  import that folder, or one YAML file from it
  (<https://docs.roark.ai/documentation/config-as-code/overview>, schema
  <https://roark.ai/roark-config.schema.json>). `file://` references are resolved
  against the config root.
- **You built them in the dashboard**: use `--api` with your Roark key.

API: `GET /v1/persona`, `/v1/customer-flow`,
`/v1/metric/definitions`, `/v1/simulation/plan`, cursor-paged.

| Roark field | hotato |
|---|---|
| `kind: flow`, `type: improv`: the happy path and each edge case | one test each |
| `happyPath.prompt`, edge-case prompt | goal |
| `openingLine` | the caller's opening line |
| `expectations` | success criteria |
| `kind: flow`, `type: scripted`: `CUSTOMER_VERBATIM_TURN`, `CUSTOMER_FIRST_MESSAGE`, including nested `steps` | caller script (turns in order) |
| scripted `CUSTOMER_TURN` (describes the turn) | an empty turn in the caller script for you to write, with the description in the report |
| scripted branches after the first | not mapped; add them as `branches` in the scenario ([SIMULATE.md](SIMULATE.md)) |
| scripted agent turns | success criteria ("The agent covers: ...") |
| `kind: persona`: language, accent, gender, age, emotion, pace, clarity, noise, `backstoryPrompt` | persona text; language, accent, emotion, pace, interruptions and noise also in `personas/` |
| environment (background noise) | persona text and `personas/` background |
| `kind: metric`, `calculationType: LLM_JUDGE` | judge rubric |
| a plan metric with no definition in the input | not mapped; add its `kind: metric` file |
| `kind: simulationPlan`: `iterations` | repetitions on its tests |
| THRESHOLD and HTTP_REQUEST metrics, silence nodes, idle messages, plan pass rates and schedules | not mapped, kept in the report |

## Coval

Input: a test-set `.csv` or `.xlsx` (<https://docs.coval.ai/concepts/test-sets/create>),
or API JSON (<https://docs.coval.ai/api-reference/v1/introduction>). API:
`GET /v1/test-cases` (paged by `page_token`) and `GET /v1/metrics`.

| Coval field | hotato |
|---|---|
| `input` / `input_str` | goal; lines labelled with a speaker (`User: ...`) are the caller script, anything else needs an opening line |
| `script_turns` (spoken turns) | caller script (in order) |
| `expected_behaviors` (JSON array, comma list or one string) | success criteria |
| `expected_output_str` | success criterion ("The agent's answer matches: ...") |
| `metadata`, `simulation_metadata_input`, extra columns | test `caller.facts`; also a scenario variable when the caller says it |
| `type`, `input_type` | `TRANSCRIPT` replays the caller's turns; `SCENARIO` and `SCRIPT` need nothing; any other value is listed as not mapped |
| `METRIC_LLM_BINARY` and other LLM metrics | judge rubric |
| `METRIC_TRANSCRIPT_REGEX` | `assert.v1` regex check |
| audio and timing metrics, `metric_input`, rows with no input | not mapped, kept in the report |

Coval keeps personas in its persona library, not in the test set, so tests get
a generic persona and a note to edit it.

## Vapi

Input: Vapi API JSON saved to disk (<https://api.vapi.ai/api-json>,
<https://docs.vapi.ai/observability/simulations-overview>). API: the
`/eval/simulation/*` endpoints, `/eval` and, where the account still has it,
`/test-suite` (a 404 there is skipped). An evaluation that names its check by
`structuredOutputId` holds only an id. `--api` reads the definition from
`GET /structured-output/{id}`; for a file import, save that JSON in the same
folder as the export. Without it the check is listed as not mapped, with the id.

| Vapi object / field | hotato |
|---|---|
| simulation (scenario x personality) | one test |
| scenario `instructions` | goal |
| personality first message | the caller's opening line |
| personality `assistant` system prompt | persona |
| scenario `evaluations[]`, with the structured output's definition | success criteria |
| a scenario no simulation uses | one test, generic persona; a scenario with no id is kept too |
| an evaluation's `required: false`, the rest of its extraction `schema` | not mapped, kept in the report |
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
| `simulation_scenario` | goal; without user turns the test needs an opening line |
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
| a scenario's metric id with no definition in the input | not mapped; save `cekura metrics list --format json` in the same folder |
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
