# hotato judge

`hotato judge` scores what a call said, not when it said it. It has two lanes that never mix.

| Lane | Commands | Answer |
|---|---|---|
| Model-judged | `judge run`, `judge packs`, `judge calibrate` | a local model's verdict; labelled non-deterministic |
| Deterministic | `judge assert`, `judge assert-packs` | same input, same answer |

Model-judged results are never merged into the timing verdicts of `hotato check`, never blended into a score, and advisory unless you pass `--gate`.

## What it judges

| Question | Pack | Needs |
|---|---|---|
| Did the agent finish the task? | `task-completion` | transcript |
| Did it state anything the knowledge file does not support? | `hallucination` | transcript, `--knowledge FILE` |
| How did the caller's sentiment move? | `sentiment-trajectory` | transcript |
| Did it follow its instructions? | `instruction-following` | transcript |
| Resolution, empathy, CSAT proxy, disclosure read | `call-resolution`, `empathy`, `csat-proxy`, `compliance-disclosure-read` | transcript |

`hotato judge packs` lists them. Your own rubrics go in a file given with `--rubrics`.

## Run

```
hotato judge run --pack task-completion --transcript call.json
hotato judge run --pack hallucination --transcript call.json --knowledge policy.md
hotato judge run --rubrics rubrics.yaml --transcript call.json --trace spans.jsonl --gate
```

The transcript is a JSON array of `{"role", "text"}` turns. Exit codes: 0 ran (advisory), 1 a FAIL under `--gate`, 2 unusable input or the judge could not run.

`--save` records each result in the local results store (`judgments` table, with the model name).

## The model

The judge is a local model server with an OpenAI-compatible API (Ollama, llama.cpp, vLLM, LM Studio), found through `HOTATO_LLM_URL` and `HOTATO_LLM_MODEL` (see `docs/CONTRIBUTING-PACKAGES.md`). `--judge openai-compat:URL#MODEL` or `$HOTATO_JUDGE` names one directly. A host off this machine is refused unless `--judge-egress-opt-in`. No hosted per-call service is used.

Verdicts are cached by content; a cache hit replays byte for byte. `--no-cache` asks the model again and shows any difference. `--no-store` skips the cache.

## Assertions

```
hotato judge assert-packs
hotato judge assert --pack pii-leak --transcript call.json
hotato judge assert --assertions asserts.yaml --stereo call.wav
```

These are exact checks on a transcript, a trace or the call timing, and exit 1 when one fails.

## Calibrate

`hotato judge calibrate --labeled DIR` scores a human-labelled folder and writes the agreement with a held-out split.
