# Site spec: the daily turn-taking benchmark page

What this is: the brief for the hotato.dev page that shows the daily benchmark. The benchmark calls
LiveKit Agents and Pipecat, each at its own defaults, with the same fixed set of recorded callers
every day, and measures how each one takes turns. The page shows the newest numbers and how they
move over time. It reads two JSON files and nothing else.

## Data contract

| File | URL | Schema |
|---|---|---|
| Newest run | `https://raw.githubusercontent.com/attenlabs/hotato/bench-data/bench/latest.json` | `bench/schema/results.v1.json` (`hotato.bench.results.v1`) |
| History | `https://raw.githubusercontent.com/attenlabs/hotato/bench-data/bench/history.json` | `bench/schema/history.v1.json` (`hotato.bench.history.v1`) |

- `bench-data` is a results-only branch, written once a day (07:20 UTC) by the `hotato-bench` job.
- Fetch both at page load (`cache: "no-cache"`). Check `schema` before rendering; on a mismatch or a failed fetch, show the last build's copy.
- At build time, also copy both files into the site, so the page renders without the fetch.
- CSP: add `connect-src https://raw.githubusercontent.com` to the page (keep every other directive).

## Sections, top to bottom

1. **Header.** Title "Turn-taking benchmark". One line: "Two open-source voice stacks at their defaults, the same callers every day." "Data as of" = `latest.finished` in the reader's local time, plus `date`.
2. **Headline table.** One row per stack (`stacks[]`, ordered by `metrics.pass_rate.rate`, high first). Columns, one value each:
   - stack `label` and `version`
   - talk-over p50 (`metrics.talk_over_sec.p50_sec`, s)
   - time to yield p50 (`metrics.time_to_yield_sec.p50_sec`, s)
   - false barge-ins (`metrics.false_barge_in_rate.rate`, %, with `k/n`)
   - response gap p50 and p95 (`metrics.response_gap_sec`, s)
   - pass rate (`metrics.pass_rate.rate`, %, with `k/n`)
   - Lower is better for every column except pass rate. Say so in the column header tooltip. A `null` shows as "n/a".
3. **Trend charts.** One small chart per metric: pass rate, talk-over p50, false barge-ins, response gap p50. x = `rows[].date`, one line per `stack`. Filter rows to the profile of `latest.profile.profile`. Mark a point where a stack's `version` changed, with the new version in its tooltip. Hide a chart below 3 dates.
4. **Versions.** Table of `stacks[].packages` per stack (package, version), plus `hotato_version`, `battery.version` and `callers.manifest_sha256` (first 12 characters).
5. **Method box.** Taken from `latest.method` and `latest.profile`:
   - the agent setup (`method.agent`)
   - the services every stack gets (`profile.stt`, `profile.llm`, `profile.tts`: provider and model)
   - calls per scenario (`repeats`)
   - the pass rules (`method.pass_rules`, one line per probe kind)
   - false barge-in (`method.false_barge_in`)
   - Link the battery and method docs on GitHub (`docs/LEADERBOARD-METHOD.md`) and the raw JSON files.
6. **Footer.** Run cost (`cost.usd`, USD) and call counts (`stacks[].calls.scored` of `total`).

## Rules

- The page renders only results with `profile.profile == "google"` (the daily cloud run). The page build refuses any other profile (a local or dry run) and fails; at run time the page treats such a file like a failed fetch.
- When `complete` is false, show "N calls failed in the test rig and are left out" (`capture_failed`) under the headline table.

- Show only what the files hold. No editorial ranking beyond the table order.
- Numbers to 2 decimals (seconds) or whole percent. Every value carries its unit.
- A stack whose `calls.scored` is 0 shows its row with "no scored calls" and no numbers.
