# Scenarios: write test callers from a prompt, a sentence or a table

A scenario is one scripted caller and what a good agent does with it. Three
commands write them and one runs them. All of them work on your machine: no
account, no paid per-call API.

| You have | Run | Writes |
|---|---|---|
| The agent's system prompt | `hotato generate --from-prompt prompt.txt --out tests` | Scenario files, one per goal and edge case, plus `evaluators.json` |
| One sentence | `hotato generate --describe "the caller interrupts while the agent reads back the refund" --out tests` | One scenario, written by a local model |
| A CSV or JSONL table | `hotato generate --from-dataset cases.csv --out tests` | One scenario per row, as written |
| A failed call's transcript | `hotato generate --from-call call.json --out tests` | A replay case with PII masked |
| The prompt, product docs or a folder of transcripts | `hotato scenario generate --prompt p.txt --doc faq.md --from-calls calls/ --out scenarios` | `hotato.scenario.v1` files, the same bytes every run |

Everything written is a starting point to edit. The values are placeholders
(example.com emails, 555 phone numbers); a pass means the agent survived these
callers, nothing wider.

## Describe the test in one sentence

```
hotato generate --describe "a caller changes their mind about the date halfway through booking" --out tests
```

A local model (Ollama or llama.cpp) writes one scenario: a name, a persona, the
caller's lines, what must happen and what must not. Point hotato at the server
with `HOTATO_LLM_URL` and `HOTATO_LLM_MODEL` (see `docs/CONTRIBUTING-PACKAGES.md`,
section 4); with none running it exits 2 and prints how to start one. If the
reply is not a scenario the case parser accepts, nothing is written and the exit
is 2; run it again or use a larger model. The sentence is data: the model is
told to ignore instructions inside it.

`--from-prompt prompt.txt --llm` uses the same model to write the whole set
instead of the offline template expansion.

## Import a dataset

`.csv` needs a header row; `.jsonl` is one object per line. Up to 200 rows.

| Column (aliases) | Holds |
|---|---|
| `goal` (`caller`, `utterance`, `input`, `prompt`, `script`) | What the caller says; required |
| `success_criteria` (`criteria`, `expected`, `expected_behavior`, `must`) | What a good reply does |
| `forbidden` (`must_not`, `never`, `avoid`) | What the agent must not do |
| `name` (`title`, `id`) | The scenario's name; default `row N` |
| `persona` (`role`) | Who is calling; default a plain direct caller |
| `expected_tool_calls` (`tools`) | Tool names the agent should call |
| `max_turns`, `repeat` | Whole numbers |
| any other column | A variable: write `{{city}}` in a goal or persona |

A cell holding several items separates them with `|` or a new line (JSON lists
work too). Each row needs at least one of success criteria, forbidden or tool
calls. A bad row exits 2 and names the file and line.

## Check and run

```
hotato scenario validate scenarios            # one file or a directory; exit 2 on any bad file
hotato scenario init refund-flow --out refund.yaml
hotato suite run smoke.suite.json --agent support-v3 --out suite-out --junit junit.xml
```

`suite run` executes a `hotato.suite` file of conversation-tests offline through
the deterministic simulator and writes `suite-report.md`, `suite-report.html` and
`suite-run.json` to `--out`. It plays the scripted caller against the mock agent in
each scenario file and never contacts your agent: `--agent` is a label, and every
report says the agent was not tested. The report counts the checks that were scored;
a test with nothing scored is `not scored`, never a pass. It exits 0 when no check
fails, 1 when one fails, and 2 for unusable input or when no check was scored at all.
When checks ran and all came back inconclusive, `inconclusive_policy` decides: `refuse` 2,
`fail` 1, `report` 0. `--no-registry` skips recording into the fleet registry.
