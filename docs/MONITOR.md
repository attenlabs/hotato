# Production call monitoring: `hotato monitor`

Monitor every call on Vapi, Retell, Twilio, Telnyx, ElevenLabs, Cartesia,
Bland, Synthflow, Millis, Ultravox, Vocode, Daily, Plivo, Genesys Cloud, Amazon
Connect, Dialogflow CX, Kore.ai, LiveKit and Pipecat: the first pull scores the
history you choose, each new call is checked as it arrives, a rule that matches
(four default rules are on until you write your own) sends an alert to Slack,
Microsoft Teams, PagerDuty, email or a webhook, and a bad call becomes a
regression test with one command.

| Stack | `--stack` | Where calls come from | Score |
| --- | --- | --- | --- |
| Vapi | `vapi` | the Vapi API (`VAPI_API_KEY`) | per call |
| Retell | `retell` | the Retell API (`RETELL_API_KEY`) | per call |
| LiveKit Agents | `livekit` | `--sessions DIR`: the folders `HotatoReporter` writes | per session |
| Pipecat | `pipecat` | `--sessions DIR`: the folders `HotatoObserver` writes | per session |
| Twilio | `twilio` | the Twilio Recordings API (`TWILIO_ACCOUNT_SID` + `TWILIO_AUTH_TOKEN`, `--account-sid`/`--auth-token`,) | per call (dual-channel recordings) |
| Telnyx | `telnyx` | the Telnyx recordings API (`TELNYX_API_KEY`) | per call |
| ElevenLabs | `elevenlabs` | the ElevenLabs API; one combined channel, so `--allow-mono` and a null score; `--agent-id` narrows the list | incident rules only |
| Cartesia | `cartesia` | the Cartesia agents API, per agent (`--agent-id` or `CARTESIA_AGENT_ID`); one combined channel, so `--allow-mono` | incident rules only |
| Bland | `bland` | the Bland API; one combined channel, so `--allow-mono` | incident rules only |
| Synthflow | `synthflow` | the Synthflow API, per model (`--model-id` or `SYNTHFLOW_MODEL_ID`); one combined channel, so `--allow-mono` | incident rules only |
| Millis | `millis` | the Millis API; one combined channel, so `--allow-mono` | incident rules only |
| Ultravox | `ultravox` | the Ultravox API (`ULTRAVOX_API_KEY`); one combined channel, so `--allow-mono` | incident rules only |
| Vocode | `vocode` | the Vocode API (`VOCODE_API_KEY`); `--allow-mono` | incident rules only |
| Daily / Pipecat Cloud | `daily` | the Daily recordings API (`DAILY_API_KEY`); `--allow-mono` | incident rules only |
| Plivo | `plivo` | the Plivo recordings API (`PLIVO_AUTH_ID` + `PLIVO_AUTH_TOKEN`); `--allow-mono` | incident rules only |
| Genesys Cloud | `genesys` | the Genesys Cloud API (`GENESYS_CLIENT_ID` + `GENESYS_CLIENT_SECRET`); `--allow-mono` | incident rules only |
| Amazon Connect | `amazon-connect` | Amazon Connect contacts and their S3 recordings (`AWS_*`, `AMAZON_CONNECT_INSTANCE_ID`); customer left, agent right | per call |
| Dialogflow CX | `dialogflow-cx` | the Dialogflow CX conversation history (`GOOGLE_OAUTH_ACCESS_TOKEN`, `DIALOGFLOW_AGENT`); `--allow-mono` | incident rules only |
| Kore.ai | `kore` | the Kore.ai conversation history (`KORE_API_KEY`, `KORE_PROJECT_ID`); `--allow-mono` | incident rules only |

Credentials resolve as in `hotato scan --from`: the flag, then the connection
saved with `hotato connect <platform>`, then the environment variable.

`--all` instead of `--stack` polls every platform saved with `hotato connect`,
one after another each cycle, into one store: each platform keeps its own
cursor and retry queue (`state.json` `stacks.<platform>`), and the events,
rule state and alert log are shared, so `monitor trends`, `alerts` and
`promote` read them together. A saved platform that cannot be polled as
configured (a mono platform without `--allow-mono`, a Cartesia or Synthflow
connection without its agent or model id) is named on stderr and left out.
Give `--all` its own `--store`, not one a single-platform run already uses.

A mono-only stack without `--allow-mono`, missing credentials, or a missing
agent / model id is refused (exit 2) with the flag and variable to set, before
any call is touched.

```
export VAPI_API_KEY=...
export HOTATO_SLACK_WEBHOOK_URL=<your incoming-webhook URL>
hotato monitor run --stack vapi --once --since 30d --store ./monitor  # 30 days of history
hotato monitor test-alert --preview --store ./monitor   # what the default rules fire on it
hotato monitor test-alert --rules rules.json  # prove the wiring first
hotato monitor run --stack vapi --every 5m --rules rules.json --store ./monitor
hotato monitor pin CALL_ID --store ./monitor  # a bad call -> a contract
hotato prove --contracts contracts
```

## What a cycle does

1. List calls and score those it has not scored. The first cycle lists the history
   window (below). Every later cycle lists from one hour before the time of the
   newest call seen so far, so a call that appears after a newer one is still found
   if its own time is at most one hour before that newer call's. No cycle lists
   calls from before the history window, or, with `--since skip`, from before the
   first start. On a platform that lists the newest calls first, the late call must
   be among the newest `--limit` calls.
2. Fetch each recording with the same adapters as `hotato scan --from`, so credentials
   resolve identically (flag, then the stored connection, then `VAPI_API_KEY` /
   `RETELL_API_KEY`). For LiveKit and Pipecat, copy the session's two-channel
   recording out of its folder (below).
3. Check it with the autopsy engine, unchanged.
4. Write `STORE/events/<call>.json`, evaluate every rule, send alerts.

A call is scored once: an existing event file means it is done, so restarting
resumes from the cursor without rescoring. A recording that cannot be fetched
yet (the call may still be running) is retried each cycle for 5 attempts, then
recorded with a null score. Alerts are at-least-once: a crash between a send and
the save that follows it can repeat that one alert; PagerDuty's dedup key absorbs
it there. If more than `--limit` calls arrive between cycles the oldest are
skipped and a warning says so.

### The first pull: history

| Flag | Meaning |
| --- | --- |
| `--since 7d` | how far back the first pull lists calls: any duration (`7d`, `30d`, `90d`, `12h`), a date `YYYY-MM-DD` (from 00:00 UTC), or `skip` to score only calls from now on. Default `7d` |
| `--history-limit N` | the most calls that listing takes (default 1000); when the window holds more, a warning says the oldest were left out |
| `--assistant ID` | repeatable: score only calls from these assistants (agents), on the first pull and every cycle after it. A call the platform lists with no assistant id is left out and counted on stderr. With one `--assistant` on ElevenLabs, Cartesia or Ultravox the list itself is scoped to that agent |

The history is scored oldest first, with the same rules as live calls, so each
rule pages at most once per agent and cooldown while it runs. It is resumable
and idempotent: every scored call has its event file, so a stopped first pull
started again lists the window again and scores only what it had not, and
`state.json` saves the rule state every 25 calls. Running the same window
again (even after deleting `state.json`) adds no call twice, to the store or
to the results store. `state.json` `history` records the window, the count
listed and the assistants.

In the team app the alert rule form builds every kind of rule the monitor
accepts: a metric against a threshold on each call, a statistic of the metric
(average, median, 90th, 95th or 99th percentile, highest) over the last N
calls, a trend (the average of the last N calls rises or falls by an amount,
or a percent, compared with the N calls before), or a fault. A rule can be
limited to chosen agents (`"agents": [ids]`; none means every agent) and can be
kept from resolving (`"resolve": false`; the default is to mark the alert
resolved after the cooldown with no new match). The form shows the rule as one
sentence while it is filled in. The retired stability score is not offered;
existing rules on it keep working.

In the team app, the monitor (scheduled pulls, "Pull calls now" and the
end-of-call webhooks) also:

- lets the owner choose the first import when a platform is connected: the
  last 7 days (the default), 30 or 90 days, a start date, or no history (only
  calls from then on). For Vapi and Retell, which list their agents, the owner
  can also pick the agents; a platform that does not list agents imports every
  agent. The first import takes up to 200 calls, newest first, and the result
  says when the window held more. A platform returns only the calls it still
  keeps. The page shows how many calls are stored while it runs.
- skips a call that started before the workspace's calls retention window. It
  is not fetched, scored, stored or alerted on, and opens no incident.
- keeps a scored call's recording, speech timeline and vendor transcript on the
  call page, under the recordings and transcripts retention windows.
- uploads the recording to the artifact bucket when one is configured. If the
  bucket refuses it twice, the bytes wait in the database (up to 25 MB a file
  and 500 MB a project), and the project's next run uploads them from any
  instance. Over those limits, or if the database write fails, the call keeps
  no recording and its page says "Recording not kept: storage was unavailable".

Mono recordings follow the project's usual rule: they are refused unless you
pass `--allow-mono`, and are then reported best-effort (silence timing only)
with `score: null`. Rules on `score` skip such calls; incident rules still
evaluate.

## LiveKit and Pipecat sessions

A self-hosted LiveKit or Pipecat agent has no call-listing API. Its sessions
are the folders hotato's in-process integration already writes, one per
finished session, under its `out_dir` (default `hotato-output`):

- LiveKit Agents: `HotatoReporter(out_dir=...).attach(session, ctx)` with
  `session.start(record=RECORD_AUDIO_ONLY)` writes `livekit-<sha>.wav`
  ([livekit-reporter.md](livekit-reporter.md));
- Pipecat: `PipelineWorker(..., observers=[HotatoObserver(out_dir=...)])`
  writes `session.wav` ([pipecat-observer.md](pipecat-observer.md)).

Point the monitor at that folder:

```
hotato monitor run --stack livekit --sessions ./hotato-output --every 30s \
  --rules rules.json --store ./monitor
hotato monitor run --stack pipecat --sessions ./hotato-output --every 30s \
  --rules rules.json --store ./monitor-pipecat
```

From there a session is a call: the same autopsy scoring, event file, rules,
windows, cooldowns, channels and `monitor pin`. What the adapter reads:

- a session is ready once its `summary.txt` exists (written last);
- its recording is the file named by `turn-taking.json` `source`, user on
  channel 0, agent on channel 1;
- `call_id` is `<folder>-<first 12 hex of the recording's sha256>`, so a
  labelled folder reused by the next session is a new call;
- `agent_id` is the integration's `label` when you set one, else null (rule
  windows and PagerDuty keys then group all sessions together);
- `started_at` is the `summary.txt` time minus the recording length.

Sessions not scored yet are taken oldest first, so a backlog larger than
`--limit` is caught up over the next cycles. The folder is read, never
changed. Run one store per stack (or `--all`, for the platforms saved with
`hotato connect`). Per-stage latency from OpenTelemetry spans
([LATENCY-STAGES.md](LATENCY-STAGES.md)) is a separate
report; the monitor's rules read the recording's timing (`latency_gap_s`,
`dead_air_s`, `talk_over_s`).

### When a channel does not take an alert

Each channel is tried on its own. One that fails is tried again on every cycle,
also when no new call came in or the platform did not answer, for up to 24 hours; the channels that took the
alert are not sent it again. A newer alert of the same rule and agent takes the
place of the waiting one, and so does the message that closes a PagerDuty
incident. At most 32 messages wait in one store; the oldest is dropped first. The alert
log says how each one ended: `RETRIED` (sent later) or `GAVE_UP`, with the reason
`expired`, `superseded`, `disabled` (the rule, its channel or its agent is gone from
the rules) or `capacity`. With `--all` a waiting alert goes out when its own
platform is polled.

One monitor works on a store at a time. A second one, also with `--once`, stops
with "another monitor is working on this store". The lock ends with the program,
also after a crash. On a folder that has no file locks, such as some network
folders, the monitor says so on stderr and runs without one.

## The store

```
STORE/state.json            cursor, retry queues, call -> autopsy id, rule state
STORE/events/<call>.json    one event per call
STORE/alerts.jsonl          one line per alert transition (FIRING / RESOLVED) and per
                            message sent later or given up (RETRIED / GAVE_UP)
STORE/.monitor.lock         held by the monitor that is running
STORE/audio/                the downloaded recordings (hotato monitor pin needs them)
STORE/autopsy/              autopsy-<id>.html report and .json envelope
```

## Event schema `hotato.monitorevent.v1`

```json
{"schema": "hotato.monitorevent.v1", "call_id": "...", "stack": "vapi",
 "agent_id": "...", "started_at": "2026-11-26T10:00:00Z", "duration_s": 12.0,
 "score": 0.0,
 "incidents": [{"type": "barge-in", "severity": "critical", "at_s": 3.2, "detail": "..."}],
 "alerts_fired": ["rule-id"], "report_path": "STORE/autopsy/autopsy-apx-....html",
 "scored_at": "2026-11-26T10:05:00Z"}
```

`agent_id`, `started_at`, `duration_s`, `score` and `report_path` are `null`
when unknown. `type` is the autopsy kind: `barge-in`, `talk-over`, `dead-air`,
`latency-spike`, `echo-suspected`; `severity` is `warning` or `critical`.

`score` is the Voice Stability Score for one call: 100 when the call has no
critical incident, 0 when it has at least one. The Voice Stability Score that
`hotato scan --from vapi`, `hotato scan` reports and the site show is the share of
dual-channel calls with no critical incident, times 100, so the mean of the
monitored per-call scores is that same number. It is `null` for mono
recordings, where the score is not defined.

## Rules file

A JSON list (or `{"rules": [...]}`) of:

```json
[
  {"id": "low-score", "when": {"metric": "score", "op": "<", "value": 60},
   "channels": ["slack"], "cooldown_min": 30},
  {"id": "dead-air", "when": {"incident_type": "dead-air", "severity_at_least": "critical"},
   "channels": ["slack", "pagerduty"]},
  {"id": "barge-in-rate", "when": {"incident_type": "barge-in", "severity_at_least": "warning"},
   "window": {"calls": 20, "min_hits": 5}, "channels": ["pagerduty", "webhook"]}
]
```

A `barge-in` (or `any`) rule counts only interruptions the agent did not yield to: a barge-in whose detail reads "agent went silent after ..." is a yield, and no rule fires on it.

| Field | Meaning |
| --- | --- |
| `id` | unique name; part of the PagerDuty dedup key |
| `when` | a metric test, an incident test, or a drift test |
| `window` | optional, over the agent's last N calls: `{"calls": N, "min_hits": M}` fires when at least M of them hit; `{"calls": N, "min_rate": R}` when at least the share R (above 0, at most 1) of them hit; with a `stat`, `{"calls": N}` is the calls the statistic is taken over. A rate or statistic window judges nothing until it holds `min_calls` calls (default 10, or N when smaller) |
| `channels` | any of `slack`, `pagerduty`, `webhook`, `teams`, `email` |
| `cooldown_min` | minutes after an alert before the rule alerts again, and minutes without a match before an open incident resolves (default 15) |

Metric test: `{"metric", "op", "value"}`; `op` is `<`, `>`, `<=` or `>=`.
Metrics: `score`, `incident_count`, `critical_count`, `warning_count`,
`dead_air_s` (longest dead-air silence), `latency_gap_s` (longest dead-air or
latency-spike gap), `talk_over_s` (longest barge-in or talk-over overlap),
`duration_s`, `reply_p50_s` (the call's typical, median reply time) and
`reply_max_s` (its slowest reply); the two reply times are measured on
two-channel calls only. Add `"stat"` (`mean`, `p50`, `p90`, `p95`, `p99`,
`max`) to judge that statistic of the metric over the rule's window instead of
one call: `{"metric": "reply_p50_s", "stat": "p95", "op": ">", "value": 2}`
with `"window": {"calls": 50}` fires when the P95 over the agent's last 50
calls is above 2 s (percentiles are nearest-rank, so always a measured value).
Incident test: `{"incident_type", "severity_at_least"}`, where
`incident_type` is a kind above or `any`, and severity defaults to `warning`.
A call with no data for a metric (unscored, or a score on a mono call) is neither
a hit nor a clear. A rule naming a channel with no destination is refused (exit
2) before any call is touched.

Drift test: `{"drift": {"metric", "baseline_calls", "recent_calls", "delta"
or "delta_pct"}}`. Per agent, it compares the mean of the metric over the last
`recent_calls` calls with the mean over the `baseline_calls` calls before them.
The sign of the threshold is the direction: `"delta": -20` fires when the
recent mean is 20 or more below the baseline, `"delta_pct": 50` when it is 50%
or more above it. Until both windows are full the status is `INCONCLUSIVE` and
the rule neither fires nor clears; a call with no value for the metric leaves
the series unchanged. A drift rule takes no `window`. Its last status
(`INCONCLUSIVE`, `STEADY` or `DRIFTING`, with both means) is kept in the rule
state and shown by `hotato monitor trends`.

```json
{"id": "score-drop", "channels": ["slack"],
 "when": {"drift": {"metric": "score", "baseline_calls": 50,
                    "recent_calls": 10, "delta": -20}}}
```

### Default rules

Without `--rules`, `monitor run` keeps four rules on, per agent, sending to every
alert target you set (none set: each transition is still written to
`alerts.jsonl` and the results store, so `monitor alerts` and `hotato ui` show it).
`--no-default-rules` turns them off. The console runs them too for a project that
has not saved rules of its own.

| Rule | Fires when | Cooldown |
| --- | --- | --- |
| `talk-over-rate` | a talk-over in 20% or more of the last 20 calls | 60 min |
| `dead-air` | dead air in 10% or more of the last 20 calls | 60 min |
| `slow-reply-p95` | the P95 of each call's typical reply time over the last 50 calls is above 2 s | 60 min |
| `failed-call-rate` | a critical fault (a failed check) in 25% or more of the last 20 calls | 60 min |

Each judges nothing before 10 calls, and resolves on its own once it has not
matched for its cooldown. The call that makes the window complete can bring the
alert even if that call itself is clean: one dead-air fault in the first ten
calls is 10%. A share leaves out a two-channel call that is too unclear to judge
and has no critical finding: it is neither a fault nor a clean call.

### Alert state

State is per rule and agent. A rule alerts when it matches and is not within its
cooldown; a delivery that fails does not start the cooldown, so the next call
retries it. An open incident resolves once its last scored call was clean and
`cooldown_min` has passed since the rule last matched, checked on each call and
at the end of every cycle, so it resolves without waiting for another call. A
rule that flaps (a match, a clean call, a match) inside its cooldown stays one
incident.

A rule whose `when` or `window` changed starts afresh for every agent, also when it
keeps its `id`: earlier calls no longer count, an open incident of the old rule is
closed (unless the rule says `"resolve": false`) and its waiting messages are given
up. If the message that closes it cannot be sent, it is tried again like any other. A change of the channels, agents or cooldown keeps the history.

## Channels

Every channel is off until you configure it. With no destination set, calls are scored and written to the store and nothing leaves your machine.

| Channel | Destination | Behaviour |
| --- | --- | --- |
| `slack` | `--slack-webhook-url` or `HOTATO_SLACK_WEBHOOK_URL` | Block Kit message: rule, call id, stack and agent, score, incidents, report link |
| `pagerduty` | `--pagerduty-routing-key` or `HOTATO_PAGERDUTY_ROUTING_KEY` (Events API v2) | `trigger` with `dedup_key` `hotato-<rule id>-<agent id>`; `resolve` with the same key when the incident resolves (see above) |
| `webhook` | `--webhook-url` or `HOTATO_MONITOR_WEBHOOK_URL` | JSON via the same sender as `--notify`: `kind: "monitor-alert"`, rule, call, agent, score, incidents, report path |
| `teams` | `--teams-webhook-url` or `HOTATO_TEAMS_WEBHOOK_URL` (a Teams incoming webhook) | MessageCard: rule, call id, stack and agent, score, incidents, an "Open in hotato" button when the report link is a URL |
| `email` | `--email-to` or `HOTATO_ALERT_EMAIL_TO` (comma separated, up to 20), plus the SMTP relay below | Plain-text message, subject `Hotato alert: <rule> on call <id>`: rule, call, score, incidents, report link |

Email goes through one SMTP relay set in the environment: `HOTATO_SMTP_HOST`
and `HOTATO_SMTP_FROM` (required), `HOTATO_SMTP_PORT` (default 587),
`HOTATO_SMTP_USER` and `HOTATO_SMTP_PASSWORD` (optional login). The connection
always upgrades with STARTTLS and verifies the relay's certificate; a relay
without STARTTLS is a failed delivery. Logs name only the relay's host and port.

`HOTATO_PAGERDUTY_EVENTS_URL` overrides the Events API URL (for example the EU
service region). `--report-url-base URL` makes alerts link to `URL/<report file>`
instead of a local path. URLs and keys are never written to logs. Delivery is
fail-open: a down receiver logs one line and the monitor keeps running. Alerts
carry timing numbers only, never audio, credentials or transcript text. See
`docs/EGRESS.md`.

## Test the wiring, preview a rule

`hotato monitor test-alert --rules rules.json` sends one labelled TEST alert per
rule and channel (PagerDuty gets a trigger and an immediate resolve of a
test-only key). Exit 0 when every send was delivered, 1 when any failed.

`hotato monitor test-alert --preview --store DIR [--rules rules.json]` sends
nothing: it replays every call in the store, oldest first, through the rules
(the default rules without `--rules`) with fresh rule state, on the calls' own
times, so windows, cooldowns and auto-resolve behave as they would have. It
prints, per rule, how many times it would have fired and resolved and on which
calls (`--format json` adds every transition). Metrics come from each call's
autopsy envelope in the store; a call whose envelope is gone has its score,
counts and length only. The store is read, never changed.

## Pin a bad call

`hotato monitor pin CALL_ID --store DIR [--incident N] [--out contracts]` pins the
call's top critical incident (or incident N) through `hotato pin`, with all of its
refusals: a mono recording, a call with no critical incident, or a changed source
file exits 2 with the reason.

## Promote failing calls

`hotato monitor promote --store DIR [--out contracts] [--since 24h] [--call ID]
[--dry-run]` groups the store's failing dual-channel calls by agent and by the
type of their top critical barge-in or talk-over incident, and pins one
contract per group from its worst call (most critical incidents first) through
`monitor pin`, with every pin refusal kept; a refused call is skipped for the
next-worst. `OUT/monitor-promoted.json` records each group's contract, so a
rerun pins only new groups. Mono calls and calls whose critical incidents carry
no yield/hold decision (dead air, latency spikes) are listed as skipped with the
reason. `--dry-run` lists what would be pinned and writes nothing.

## Trends and the alert log

`hotato monitor trends --store DIR [--days 14] [--end YYYY-MM-DD] [--agent ID]`
prints one row per UTC day: calls, the Voice Stability Score over that day's
dual-channel calls, critical incidents, alerts fired, and each drift rule's
status. A day with no monitored call reads "no data", never 0.

`hotato monitor alerts --store DIR [--limit 50] [--rule ID] [--state
firing|resolved]` prints the alert transitions from `STORE/alerts.jsonl`,
newest first, and the rules that are firing now. The log holds rule, agent,
call, score and whether the send was delivered; never a destination, a
credential, audio or transcript text.

## Exit codes

`monitor run`: 0 after the requested cycle(s) or when stopped; 2 usage error
(including neither `--stack` nor `--all`, or `--all` with no usable saved
connection).
`monitor test-alert`: 0 all delivered or the preview printed, 1 any failed, 2
usage error.
`monitor pin`: 0 pinned, 2 refused.
`monitor promote`: 0 every group pinned (or a dry run), 1 a group whose every
call was refused, 2 usage error.
`monitor trends`, `monitor alerts`: 0 printed, 2 usage error.
