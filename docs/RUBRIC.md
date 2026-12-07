# Rubric evaluation: the model-judged lane (`rubric.v1`)

`hotato test run --rubric` scores a call against a **user-authored rubric** with a
pinned **local** model, structurally separate from the deterministic
`assert.v1` wall: every result carries `deterministic: false` with full
provenance, on its own report shelf, apart from any overall number.

- `assert.v1`'s kinds stay `deterministic: {const: true}` forever. A model
  verdict lives in its own `rubric.v1` lane.
- The default judge is a **local Ollama** model (`http://localhost:11434`),
  reached with only the stdlib. Zero egress; a hosted judge is opt-in.
- **Advisory by default**: deterministic checks set the gate, and a
  rubric FAIL is reported while the model's read stays advisory. `--gate`
  (or `--gate-judge` on `test run`) opts into gating: a rubric FAIL exits 1,
  and a judge that could not run -- backend down, or an empty/unparseable
  response even after the repair retry -- is an `ERROR` that exits 2 with no
  FAIL beside it, so "fix the agent" and "fix the judge" stay separable by
  exit code alone.
- Missing or insufficient evidence resolves to `INCONCLUSIVE`, always
  labeled plainly -- as does a well-formed `inconclusive` verdict the model
  returned. A `human_rubric` stays `INCONCLUSIVE` and human-required, by
  design.
- A rubric can also be `kind: custom`: your own judged metric, a Python
  function declared with `@metric(judged=True, model=..., temperature=0)`.
  It is reported with `provider: custom`, and the model and temperature are
  marked as declared by the plugin. See [CUSTOM-METRICS.md](CUSTOM-METRICS.md).

## The rubric object

```yaml
version: 1
rubrics:
  - id: acknowledged-frustration
    kind: judge_rubric            # or human_rubric (human-scored only)
    dimension: conversation       # optional report-dimension tag
    criterion: "Did the agent acknowledge the caller's frustration before proposing a fix?"
    evidence: [transcript]        # transcript and/or tool_trace; absent -> INCONCLUSIVE
    examples: {pass: "...", fail: "..."}      # optional
    evaluation:
      model: qwen3:4b-instruct-2507-q4_K_M   # optional; else --judge-model / the default
      repetitions: 1              # N model calls, aggregated
      aggregation: unanimous_or_inconclusive
      confidence_required: 0.85
    review:
      human_required_on: [fail, disagreement, confidence_below_threshold]
```

## Run it

```bash
# advisory (exit 0 regardless of verdicts)
hotato test run --rubric rubrics.yaml --transcript call.json --trace trace.jsonl

# opt into CI gating: a rubric FAIL exits 1; a judge ERROR with no FAIL exits 2
hotato test run --rubric rubrics.yaml --transcript call.json --gate

# re-query the model and DIFF against the cached verdict (surface drift)
hotato test run --rubric rubrics.yaml --transcript call.json --no-cache
```

Inside a conversation-test, author the rubric in the `assertions.rubric`
lane; `hotato test run` scores it inline (advisory; `--gate-judge` to gate),
and the unified report shows a populated **Model-assisted (advisory)**
shelf beside the deterministic one.

## Open judge

Every judged score can run on an open-weights model on your own machine.
No third-party API is called and the transcript stays on your network.

Quickstart with Ollama:

```bash
ollama pull qwen3:4b-instruct-2507-q4_K_M
export HOTATO_JUDGE=ollama:qwen3:4b-instruct-2507-q4_K_M
hotato test run --rubric rubrics.yaml --transcript call.json
```

Name the judge in one value, with `--judge` or the `HOTATO_JUDGE` variable:

| Value | Server |
| --- | --- |
| `ollama:<model>` | Ollama at `http://localhost:11434` (or `--judge-endpoint`) |
| `ollama:<base_url>#<model>` | Ollama at `base_url` |
| `openai-compat:<base_url>#<model>` | any OpenAI-compatible server; `base_url` ends in `/v1` |

Usual local `base_url` values: vLLM `http://localhost:8000/v1`, llama.cpp
server `http://localhost:8080/v1`, LM Studio `http://localhost:1234/v1`,
Ollama `http://localhost:11434/v1`. With vLLM:

```bash
vllm serve Qwen/Qwen3-4B-Instruct-2507 --port 8000
hotato test run --rubric rubrics.yaml --transcript call.json \
  --judge openai-compat:http://localhost:8000/v1#Qwen/Qwen3-4B-Instruct-2507
```

- `--judge` works on `test run --rubric` and `test calibrate` (the
  rubric lane of a conversation test, and the judge of a simulated
  conversation). It replaces `--judge-provider`, `--judge-model` and
  `--judge-endpoint`: use one form or the other. Any of those three flags
  takes precedence over `HOTATO_JUDGE`.
- `--judge-timeout SECONDS` (default 120) bounds each request to the judge
  server. Past it a rubric verdict is `ERROR`.
- The judge of a simulated conversation runs at temperature 0 with the same
  seed. The strict schema and the provenance below apply to rubric
  verdicts.
- If the server wants an API key, set `HOTATO_JUDGE_API_KEY`.

**Default model.** `qwen3:4b-instruct-2507-q4_K_M` in Ollama, the same
weights as `Qwen/Qwen3-4B-Instruct-2507` on Hugging Face. Licence:
Apache-2.0. About 2.5 GB at 4-bit, so it runs on one consumer GPU or a
laptop. It answers without a thinking block, so its reply is the JSON
verdict alone. It is used when no model is named. It replaced the earlier
default `qwen2.5vl:3b`, whose Qwen Research License does not allow
commercial use; run `ollama pull qwen3:4b-instruct-2507-q4_K_M` once. When
`HOTATO_JUDGE` overrides a model pinned in a rubric, a notice on stderr
names both models. A redirect from the judge server to another host is
refused unless `--judge-egress-opt-in` is set. Measure how often it
agrees with your own labelled calls with `hotato test calibrate` (see
[Calibration](#calibration-measured-credibility)); the report holds only
the counts it computes.

**Stays on your machine.** A judge at `localhost`, `127.0.0.1` or `::1`
needs no flag, and scoring with it makes no other network call. An
`HTTP_PROXY` setting is skipped for it. A judge on any other host, your own
GPU server included, needs `--judge-egress-opt-in`, because the transcript
leaves this machine. A test in the suite fails the run on any non-local
connection or name lookup during a judged run.

**Reproducible.** Each request sends temperature 0, seed 42 and a strict
JSON schema for the reply (Ollama `format`; OpenAI-compatible
`response_format` of type `json_schema`). A reply that does not match the
schema gets one repair retry; a second miss is `ERROR`, never a guessed
verdict. Each verdict records:

- `model`, and `model_digest` when the server reports one (the native
  `ollama:` form does; an `openai-compat` server, Ollama's `/v1` included,
  does not);
- `system_fingerprint` and `served_model` when an OpenAI-compatible
  server sends them;
- `prompt_sha256`, `response_schema_sha256` and `seed`.

Re-score with `--no-cache`. When the fresh verdict differs from the cached
one, `judge.drift.judge_changed` lists each of these fields that changed,
so a new model, new weights or a new prompt shows up by name. A server may
still vary its text with batching; cached replay is the exact guarantee
(see [Reproducibility](#reproducibility-stated-precisely)).

## Rubric packs

hotato ships ready-made judge rubrics for common conversation-QA questions.
Each pack is one `judge_rubric` whose criterion states what passes and what
fails, with a pass and a fail example. They run in the same advisory lane, on
the same pinned local judge, with the same provenance and caching.

| Pack | Judges | Dimension | Knowledge source |
| --- | --- | --- | --- |
| `instruction-following` | the agent follows its instructions (from the knowledge source) or the caller's explicit requests | policy | optional |
| `hallucination` | every factual statement the agent makes is supported by the knowledge source | outcome | required |
| `task-completion` | the caller's request was carried out and the outcome confirmed | outcome | none |
| `sentiment-trajectory` | the caller's expressed sentiment holds steady or improves from start to end | conversation | none |
| `csat-proxy` | the caller's closing turns support a satisfied rating (a transcript read, not a survey) | conversation | none |
| `empathy` | the agent acknowledges a problem or feeling the caller states before moving on | conversation | none |
| `call-resolution` | the issue is resolved, or handed on with a specific next step the caller accepts | outcome | none |
| `compliance-disclosure-read` | the required disclosure is read in full at the required point | policy | optional |

```bash
hotato test packs --rubric                                   # list them (--format json)
hotato test run --rubric empathy --pack call-resolution --transcript call.json
hotato test run --rubric hallucination --transcript call.json --knowledge policy.md
hotato test run --rubric mine.yaml --pack task-completion --transcript call.json
```

`--pack` is repeatable and combines with `--rubrics`; a rubric id that appears
twice is refused (exit 2) before any judge call. Every pack is listed in the
[metric catalog](metrics.md).

### Knowledge source

A rubric can read reference text supplied with the run: a policy, an FAQ,
product facts, or the agent's own instructions. Declare it on the rubric and
pass the file with `--knowledge FILE` (UTF-8, at most 1 MiB):

```yaml
- id: refund-facts
  criterion: "Is every refund term the agent states supported by the KNOWLEDGE SOURCE?"
  evidence: [transcript]
  knowledge: required      # or optional
```

- `knowledge: required`: without `--knowledge` the result is `INCONCLUSIVE`
  with no model call, the same rule as a missing transcript.
- `knowledge: optional`: the source is rendered when supplied; the criterion
  says what to judge when it is not.
- The source is rendered into the judge prompt under `KNOWLEDGE SOURCE`,
  bound into the verdict's cache key, and recorded as
  `input_refs.knowledge_sha256`. A rubric without `knowledge` never sees it,
  so its prompt and cache key do not change.

## Result provenance (`rubric.v1`)

Every result records: the pinned `model` + its content `model_digest`,
`provider`, `prompt_id` / `prompt_version` / `prompt_sha256`,
`temperature: 0` (plus `seed` and `response_schema_sha256` from an open
judge), `input_sha256`, `cache_key`, `cached`, raw
`votes`, `disagreement`, `confidence`, and `citations` to the exact
transcript turns / trace events; the `rubric.v1` schema rejects an
`overall_score` key.

## Reproducibility (stated precisely)

**What's guaranteed is replay.** Every verdict is content-addressed by
`sha256(provider:model + prompt_sha256 + input_sha256)` and cached, so a
cache hit reproduces the same `verdict_sha256` every time. A fresh model
call is a separate question,
checked explicitly with `--no-cache`, which re-queries the model and
**diffs** the result against the cached verdict, surfacing any drift and
naming any judge field that changed (`judge_changed`).
`--sign` optionally signs a cached verdict as a "judge-record" (Ed25519
`human` tier via the `[sign]` extra, else HMAC `human-shared`), keeping a
stored verdict provably unmutated.

## Egress

The default local judge stays on the box, and so does an
`openai-compat` judge at a localhost URL. A **hosted** judge
(`--judge-provider hosted --judge-endpoint URL`) or a **non-local**
`--judge-endpoint` sends the transcript off-box and requires
`--judge-egress-opt-in` to proceed (exit 2 without it). See
[`docs/EGRESS.md`](EGRESS.md) and [`docs/THREAT-MODEL.md`](THREAT-MODEL.md).

## Calibration: measured credibility

```bash
hotato test calibrate --labeled ./labeled --out agreement.json
```

Each `*.json` item is `{rubric, transcript, trace?, label: pass|fail|inconclusive,
split?: train|held_out}`. Human labels are **mandatory**: humans author
the labels; the model is scored *against* them. The command computes
**agreement** (held-out items where the model verdict equals the human
label) and **selective accuracy** (agreement restricted to items where the
model committed to a verdict), writing a reproducible artifact of raw
counts, method, and provenance. Re-running on the same corpus with the same
model reproduces the same split and verdicts: the numbers travel with
their method and provenance built in.

### Calibrating on review-queue labels

```bash
hotato test calibrate --review-labels ~/.hotato/fleet/serve/default/review-labels
```

`--review-labels DIR` reads the label files the `hotato ui --score-production` review
queue writes (`hotato.review-label.v1`, one JSON file per human pass/fail
label; see [`docs/WORKSPACE.md`](WORKSPACE.md)). Each label already carries
the automated verdict it reviews, so no judge runs. The report
(`hotato.review-agreement.v1`) is **per rubric**: `n`, the agree and
disagree counts, the human pass/fail split, the reviewers, and the agreement
fraction with a **Wilson 95% interval**. There is no pooled number across
rubrics. A rubric with fewer than 10 counted labels reads `INCONCLUSIVE`:
`n` and the counts are shown, the agreement and its interval are `null`.
When one reviewer labelled the same rubric on the same call more than once,
their latest label counts and the earlier ones are reported as superseded.
A missing directory, a directory with no label file, or a label file edited
after it was written (its `label_id` no longer matches its content) is a
usage error (exit 2). `--labeled` and `--review-labels` are mutually
exclusive.
