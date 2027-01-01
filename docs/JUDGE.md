# hotato judge

`hotato judge` scores what a call said, not when it said it. It has two lanes that never mix.

| Lane | Commands | Answer |
|---|---|---|
| Model-judged | `judge run`, `judge packs`, `judge calibrate` | a local model's verdict; labelled non-deterministic |
| Deterministic | `judge accuracy`, `judge assert`, `judge assert-packs` | measured word and character error rates or exact checks; same input, same answer |

Model-judged results are never merged into the timing verdicts of `hotato check`, never blended into a score, and advisory unless you pass `--gate`.

## Transcript accuracy: WER and CER

Supply a correct transcript (the reference) and the transcript to check
(the hypothesis). This measures differences **from text**. It does not
transcribe audio, judge meaning, contact a model or change a timing verdict.

```sh
printf 'Book a car now.\n' > correct.txt
printf '[{"role":"agent","text":"book a cab now"}]\n' > heard.json
hotato judge accuracy --reference correct.txt --transcript heard.json --max-wer 0.1
```

```text
Transcript accuracy (measured from text)
WER 25.00% (1/4; S=1 D=0 I=0)  FAIL (max 0.1)
  substitute ref[2]='car' hyp[2]='cab'
CER 9.09% (1/11; S=1 D=0 I=0)
  substitute ref[7]='r' hyp[7]='b'
```

One word out of four was wrong, above the 10% limit, so this exits **1**.
Use `--max-wer`, `--max-cer` or both. Limits are finite non-negative
fractions, compared before display rounding. Exit **0** if neither limit
is exceeded (also with no limits), **2** for unusable input or limits.

- Either file can be plain UTF-8 text. A `.json` file must contain a turn
  array, `{"segments":[...]}` or `{"transcript":{"segments":[...]}}`.
  All turns must have a string `text`. They are joined with spaces in file
  order, ignoring speakers and timestamps. Compare the same speakers on both sides.
- Both sides use Unicode case folding then NFC. Unicode punctuation
  (category P, including apostrophes and hyphens) becomes spaces. Split on
  runs of whitespace for words. Keep accents and symbols; `two` is not `2`.
  For CER, concatenate the words without spaces and count Unicode code points.
  Prefer CER for languages that don't separate words with spaces.
- Each rate is `(substitutions + deletions + insertions) / reference length`
  in its own units. Insertions can take a rate above 100%. An empty
  hypothesis is all deletions. An empty reference after normalization has
  no denominator and is refused (exit 2), even if both files are empty.
- Each alignment minimizes Levenshtein edits independently. Match common
  suffix then prefix first. Trace remaining ties from the end, preferring
  a diagonal step, then deletion, then insertion.

`--format json` gives `wer` and `cer` with numeric `rate`, counts, lengths
and ordered `differences`. Indices are zero-based in the normalized sequences.
A missing side is `null` (`None` in text); its index is the gap before that
position or at the end. **Differences can contain private transcript text.**
Two hours of speech (about 120,000 characters a side) takes tens of seconds.
The limit is 150,000 by 150,000 characters, or 1,000,000 in all, spaces left
out, counted from the first difference to the last. A longer comparison exits
**2** before the work starts: compare shorter parts.

The MCP `judge` tool takes `action: "accuracy"`, `reference` and `transcript`
file paths, and optional `max_wer` and `max_cer`.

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

### Pointing the judge at your own server

Both open judge clients accept a server on this machine without extra flags. Explicit endpoint arguments and `--judge` values take precedence over these environment variables.

For the default `OllamaJudge`, `HOTATO_JUDGE_ENDPOINT` changes the server; when unset it is `http://localhost:11434`:

```sh
HOTATO_JUDGE_ENDPOINT=http://127.0.0.1:11434 \
  hotato judge run --rubrics rubrics.yaml --transcript call.json --judge ollama:qwen3:4b-instruct-2507-q4_K_M
```

For an OpenAI-compatible server, `HOTATO_JUDGE_API_KEY` is sent as an `Authorization: Bearer` header when set; when unset no `Authorization` header is sent:

```sh
HOTATO_JUDGE_API_KEY=local-judge-key \
  hotato judge run --rubrics rubrics.yaml --transcript call.json \
  --judge openai-compat:http://127.0.0.1:8000/v1#qwen3-4b
```

A server on another machine is off-box egress and is refused by default. Give `hotato judge run` `--judge-egress-opt-in`, or set `HOTATO_JUDGE_EGRESS_OPT_IN=1` when Python code calls `judge_from_env` (with `$HOTATO_JUDGE` naming the judge).

Verdicts are cached by content; a cache hit replays byte for byte. `--no-cache` asks the model again and shows any difference. `--no-store` skips the cache.

## Assertions

```
hotato judge assert-packs
hotato judge assert --pack pii-leak --transcript call.json
hotato judge assert --assertions asserts.yaml --stereo call.wav
```

These are exact checks on a transcript, a trace or the call timing, and exit 1 when one fails.

When `hotato check` refuses the recording, assertions on its timing are INCONCLUSIVE and say why. An assertion that depends on them through `when` or a formula has no result either; one that the transcript or the trace decides alone keeps it. INCONCLUSIVE alone keeps exit code 0; `--inconclusive-policy fail` turns it into 1.

## Calibrate

`hotato judge calibrate --labeled DIR` scores a human-labelled folder and writes the agreement with a held-out split.
