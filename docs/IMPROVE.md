# `hotato improve`: let a coding agent tune one setting, keep what the suite proves

`hotato improve` tunes one prompt or settings file of your voice agent against
your pinned calls. Each round a proposer suggests a changed file, the suite is
replayed against your agent running with it, and the candidate is kept only
when its pass rate is higher. The result is `improve.patch`, a diff you read
and apply yourself. hotato never edits your config file and never writes to
your agent's vendor or any API.

```bash
hotato improve --contracts contracts --config agent.json \
  --agent 'cmd:python agent.py --config {config}' \
  --proposer 'sweep:vad.hangover_ms=100,200,300' --variants 5
```

## Your agent

`--agent` must be a `cmd:` command that starts your agent for a replay
([REPLAY.md](REPLAY.md)). Put `{config}` where the candidate file goes, or read
`$HOTATO_AGENT_CONFIG`. The candidate keeps your file's name.

## Proposers

- `cmd:<command>`: your coding agent or a script. It gets one JSON object on
  stdin (`config`, `config_path`, `failures`, `history`, `round`) and prints
  `{"config": "<the whole new file>", "rationale": "..."}`; `{"config": null}`
  ends the loop.
- `llm` (default): the local model of `hotato.llm` (Ollama or llama.cpp; see
  [CONTRIBUTING-PACKAGES.md](CONTRIBUTING-PACKAGES.md)). With no server it
  exits 2 and says how to start one.
- `sweep:KEY=a,b,c;KEY2=x,y`: no model; tries each value of a key of a JSON
  config, one change at a time from the best so far.

## Output (`--out`, default `.hotato/improve/`)

`improve.json` (every round with its rate and whether it was kept),
`improve.patch` (empty when nothing beat your config), `best-<config>`, and one
`round-NN/` per round with the candidate and its replayed recordings. Apply
with `patch -p1 < improve.patch` or `git apply`, then re-run
`hotato prove --contracts DIR --replay-agent TARGET`.

The loop stops after `--rounds` (default 5), when the proposer has nothing
more, or when every trial that could be scored holds. The report states the final A/B interval from
[`hotato ab`](AB.md); with few calls a gain may be luck, so pin more calls.
`--variants` (and `--noise`, which adds acoustic scenes to them, see
[REPLAY.md](REPLAY.md)) tries each call in more ways, but makes the interval
[too sure](AB.md#what-it-reports). A round is kept only if it was tested on the
same trials, holds a larger share of them, and holds no fewer of those that
were judged before. A trial that the best config completed and the new one did
not counts as failed. The calls
that chose a config cannot prove it: compare both versions with `hotato ab` on
calls that were not in the suite. The `improve` extra adds no dependency.
