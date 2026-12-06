> Retired: this page documents a command that goes in the next release. See [RETIRED.md](../RETIRED.md).

# optimize: improve an agent from its failing cases

`hotato optimize` takes the cases an agent fails and proposes the change that
makes them pass. It searches two spaces:

* **The prompt.** A reflection model reads the failing runs and proposes
  targeted edits to the agent's system prompt. Each candidate is scored
  through the same scenario runner `hotato test run` uses, and the search
  keeps a Pareto set of candidates across cases.
* **The platform's interruption settings.** Where a platform exposes the
  interruption gate as seconds or words, the search steps through those
  settings using the fix-plan table's bounded steps and documented bounds. It
  ranks every setting against your pinned contracts.

The output is a reviewable diff plus before/after pass rates for each case.
Nothing is applied to any agent or platform. Every candidate, every model
reply and every decision goes into an audit log.

```
hotato optimize --prompt agent-prompt.txt --cases cases/ --target llm
hotato optimize --contracts contracts/ --stack vapi --settings inspect.json
```

Both searches can run in one invocation.

## The prompt search

The loop follows the GEPA recipe (reflective prompt evolution with a Pareto
set):

1. **Score the current prompt** on every case. A case is a `hotato test run`
   case file (persona, goal, success criteria, forbidden behaviours, expected
   tool calls). `--cases` also accepts a `hotato.testrun.v1` result, and
   rebuilds the cases from it.
2. **Pick a parent from the Pareto set.** The Pareto set holds the candidates
   that tie for the best pass rate on at least one case and are not beaten on
   every case by another candidate. A parent is drawn with weight equal to
   the number of cases it leads, from an RNG seeded by `--seed`.
3. **Reflect.** The reflection model gets the parent prompt, the transcripts
   of the failing runs, the judge's verdict and explanation for each failed
   item, and the names of the cases that already pass. It replies with
   targeted edits:
   `{"op": "append", "text": ...}`,
   `{"op": "replace", "find": ..., "with": ...}` or
   `{"op": "delete", "find": ...}`.
   A reply of the form `{"prompt": "<full new prompt>"}` is accepted as a
   rewrite. A `replace` or `delete` applies only when its `find` text occurs
   exactly once in the prompt. Any other edit is skipped, and the skip and its reason
   go into the log.
4. **Gate on a minibatch.** The child is scored on `--minibatch` cases, the
   parent's failing cases first, topped up with passing ones so a regression
   shows early. A child that does not beat its parent on the minibatch is
   rejected. A child that does is scored on every case and joins the pool.
5. **Stop** when a candidate passes every case, when the next step would
   exceed the rollout budget (`--budget`), or when `--max-proposals`
   reflection calls have been made.

The best candidate is the one with the highest mean pass rate among the
candidates that regress no case against the current prompt. The current
prompt always qualifies, so the result never trades a passing case for a
failing one.

### Where a candidate runs (`--target`)

| Target | What runs the candidate prompt |
|---|---|
| `llm` (default) | An LLM plays the agent with the candidate as its system prompt. `--agent-model` picks the model. |
| `chat:URL` | Your chat agent, over the `hotato simulate --chat` HTTP contract. Each turn also carries `"agent_prompt": "<candidate>"`, so an agent that reads that key runs the candidate. A non-local URL needs `--egress-opt-in`. |
| `offline` | The offline rule agent: a deterministic agent that answers from the prompt's own rule lines. No model and no network for the agent side. |

The offline rule agent reads two kinds of line and ignores every other line:

```
When the caller mentions refund or money back, say: Your refund has been issued, and call tool issue_refund
Otherwise, say: Let me check on that for you.
```

The first rule whose phrase occurs in the caller's turn answers it, and
reports its tool call when it names one. `says`, `asks`, `asks about` and
`asks for` also work in place of `mentions`.

### Models: bring your own key

The simulated caller, the judge, the reflection step and the `llm` target all
use the provider layer `hotato test run` uses. The default is a local Ollama.
`--judge-provider openai|anthropic|gemini` reads `OPENAI_API_KEY` (or
`HOTATO_JUDGE_API_KEY`), `ANTHROPIC_API_KEY`, or `GEMINI_API_KEY` from the
environment. An off-box provider sends the prompts and conversations to that
provider, so it is refused unless you pass `--judge-egress-opt-in`.
`--reflection-model` and `--agent-model` pick a different model on the same
provider.

`--seed` fixes every choice the optimizer makes: parent draws, minibatches and
ordering. With the offline target and a deterministic model, a re-run with
the same seed produces the same candidates, scores and diff. With a hosted model, the audit log records every reply, so a run can
be read back step by step.

## The turn-taking search

The cases are pinned contract bundles (`--contracts DIR`). Each bundle
carries:

* its human yield/hold label;
* the measured outcome;
* the pass limits;
* the stored frame evidence that the caller's speech length is read from.

Where a platform exposes these settings as numbers, the search covers:

* `interrupt_voice_seconds`: how long the caller must speak before the agent
  stops;
* `interrupt_min_words`: how many words the caller must say before the agent
  stops.

| Stack | Fields searched |
|---|---|
| `vapi` | `stopSpeakingPlan.voiceSeconds`, `stopSpeakingPlan.numWords` |
| `livekit` | `turn_handling.interruption.min_duration`, `turn_handling.interruption.min_words` |
| `pipecat` | `MinWordsUserTurnStartStrategy.min_words` |

Retell's interruption settings are unitless sensitivity scales with no
documented mapping to seconds, so the command refuses them (exit 2) and points
at `hotato fix trial`.

The current settings come from each bundle's
`source/stack_config_snapshot.json`, or from `--settings` (the output of
`hotato inspect --format json`, or a flat JSON object). A field with no
current value is not searched. The word-count field is searched only when a
case carries a caller word count.

### The interruption-gate model

Every setting is scored by a first-order model, and the results are labelled
**predicted**:

* the agent stops when the caller spoke for at least
  `interrupt_voice_seconds` and, when `interrupt_min_words` is above zero,
  said at least that many words;
* a case is used only when the model reproduces its captured outcome at the
  capture-time settings. Every other case is listed as unmodelled, with the
  reason;
* time to yield and talk-over shift one-for-one with
  `interrupt_voice_seconds` around the measured value. The rest of the delay
  is held at what was measured. For a case that did not stop at capture, that
  remainder is the median of the cases that did. If no case stopped, the
  timing is unknown. When a word-count gate is in force (above zero at
  capture or in the candidate), timing is unknown too, because the time the
  caller takes to say those words is not measured;
* an unknown result never counts as a pass. A case that passed as measured
  and comes back unknown counts as a regression.

Settings are tried in order of distance from the current config, measured in
fix-plan steps (`--turn-budget` caps how many). The best setting regresses no
case, passes the most cases, and is the smallest change. When every setting
regresses some case, the current settings stay. A predicted
improvement is a candidate for a re-drive (`hotato fix trial`,
`hotato drive`). It is not a verdict.

### Turn-cases file

Without bundles, `--turn-cases FILE` reads the same inputs from JSON:

```json
{
  "schema": "hotato.optimize.turn-cases.v1",
  "stack": "vapi",
  "settings": {"interrupt_voice_seconds": 0.4, "interrupt_min_words": 0},
  "cases": [
    {"id": "short-stop", "expect": "yield", "caller_speech_sec": 0.32,
     "measured": {"did_yield": false}},
    {"id": "uh-huh", "expect": "hold", "caller_speech_sec": 0.15,
     "caller_words": 1, "measured": {"did_yield": false}},
    {"id": "slow-yield", "expect": "yield", "caller_speech_sec": 1.2,
     "measured": {"did_yield": true, "seconds_to_yield": 0.6, "talk_over_sec": 0.55},
     "max_time_to_yield_sec": 0.55}
  ]
}
```

## Output

Files under `--out` (default `.hotato/optimize`):

| File | Contents |
|---|---|
| `optimize.json` | The `hotato.optimize.v1` document: both searches, every candidate with its status, the Pareto set, per-case before/after, and the exit code. |
| `audit.jsonl` | One JSON line per step: each candidate's full text and sha256, each reflection request and raw reply, each evaluation with its transcripts and verdicts, each accept or reject with its reason, and each turn-taking setting with its predictions. |
| `best-prompt.txt`, `prompt.diff` | The best prompt and its unified diff against the current prompt. |
| `best-settings.json` | The best interruption settings, the field changes with their documented basis, and the model's basis line. |

`--format json` prints the document to stdout.

## Exit codes

| Exit | Meaning |
|---|---|
| `0` | Every search that ran found a candidate that improves at least one failing case and regresses none, or every case already passed. |
| `1` | No candidate improved a failing case without regressing another within the budget. The current prompt or settings stay best. |
| `2` | Usage error or unusable input: no search requested, an unreadable prompt, cases or contracts, an off-box model without `--judge-egress-opt-in`, a budget below one scoring of the current prompt, or a stack the offline model cannot rank. |
