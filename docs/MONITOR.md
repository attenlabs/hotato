# Production call monitoring: `hotato monitor`

Monitor every call on Vapi, Retell, Twilio, Telnyx, ElevenLabs, Cartesia,
Bland, Synthflow, Millis, LiveKit and Pipecat: each new call is
checked as it arrives, a rule that matches sends an alert to Slack, Microsoft
Teams, PagerDuty, email or a webhook, and a bad call becomes a regression test
with one command.

| Stack | `--stack` | Where calls come from | Score |
| --- | --- | --- | --- |
| Vapi | `vapi` | the Vapi API (`VAPI_API_KEY` or `hotato connect vapi`) | per call |
| Retell | `retell` | the Retell API (`RETELL_API_KEY` or `hotato connect retell`) | per call |
| LiveKit Agents | `livekit` | `--sessions DIR`: the folders `HotatoReporter` writes | per session |
| Pipecat | `pipecat` | `--sessions DIR`: the folders `HotatoObserver` writes | per session |
| Twilio | `twilio` | the Twilio Recordings API (`TWILIO_ACCOUNT_SID` + `TWILIO_AUTH_TOKEN`, `--account-sid`/`--auth-token`, or `hotato connect twilio`) | per call (dual-channel recordings) |
| Telnyx | `telnyx` | the Telnyx recordings API (`TELNYX_API_KEY` or `hotato connect telnyx`) | per call |
| ElevenLabs | `elevenlabs` | the ElevenLabs API; one combined channel, so `--allow-mono` and a null score; `--agent-id` narrows the list | incident rules only |
| Cartesia | `cartesia` | the Cartesia agents API, per agent (`--agent-id` or `CARTESIA_AGENT_ID`); one combined channel, so `--allow-mono` | incident rules only |
| Bland | `bland` | the Bland API; one combined channel, so `--allow-mono` | incident rules only |
| Synthflow | `synthflow` | the Synthflow API, per model (`--model-id` or `SYNTHFLOW_MODEL_ID`); one combined channel, so `--allow-mono` | incident rules only |
| Millis | `millis` | the Millis API; one combined channel, so `--allow-mono` | incident rules only |

A mono-only stack without `--allow-mono`, missing credentials, or a missing
agent / model id is refused (exit 2) with the flag and variable to set, before
any call is touched.

```
export VAPI_API_KEY=...                       # or: hotato connect vapi
export HOTATO_SLACK_WEBHOOK_URL=<your incoming-webhook URL>
hotato monitor test-alert --rules rules.json  # prove the wiring first
hotato monitor run --stack vapi --every 5m --rules rules.json --store ./monitor
hotato monitor pin CALL_ID --store ./monitor  # a bad call -> a contract
hotato prove --contracts contracts
```

## What a cycle does

1. List calls newer than the stored cursor (the first cycle looks back
   `--since`, default 1h).
2. Fetch each recording with the same adapters as `hotato scan --from`, so credentials
   resolve identically (flag, then `hotato connect`, then `VAPI_API_KEY` /
   `RETELL_API_KEY`). For LiveKit and Pipecat, copy the session's two-channel
   recording out of its folder (below).
3. Check it with the autopsy engine, unchanged.
4. Write `STORE/events/<call>.json`, evaluate every rule, send alerts.

A call is scored once: an existing event file means it is done, so restarting
resumes from the cursor without rescoring. A recording that cannot be fetched
yet (the call may still be running) is retried each cycle for 5 attempts, then
recorded with a null score. Alerts are at-least-once: a crash between a send and
the event write can repeat that one alert; the cooldown and PagerDuty's dedup
key absorb it. If more than `--limit` calls arrive between cycles the oldest are
skipped and a warning says so.

In the team app, the monitor (scheduled pulls, "Pull calls now" and the
end-of-call webhooks) also:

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

Sessions are taken oldest first after the cursor, so a backlog larger than
`--limit` is caught up over the next cycles. The folder is read, never
changed. Run one store per stack. Per-stage latency from OpenTelemetry spans
(`hotato trace latency`, [LATENCY-STAGES.md](LATENCY-STAGES.md)) is a separate
report; the monitor's rules read the recording's timing (`latency_gap_s`,
`dead_air_s`, `talk_over_s`).

## The store

```
STORE/state.json            cursor, retry queue, call -> autopsy id, rule state
STORE/events/<call>.json    one event per call
STORE/alerts.jsonl          one line per alert transition (FIRING / RESOLVED)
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
| `window` | optional, `{"calls": N, "min_hits": M}`: fire only when at least M of the last N calls (per agent) hit |
| `channels` | any of `slack`, `pagerduty`, `webhook`, `teams`, `email` |
| `cooldown_min` | minutes after an alert before the rule alerts again, and minutes without a match before an open incident resolves (default 15) |

Metric test: `{"metric", "op", "value"}`; `op` is `<`, `>`, `<=` or `>=`.
Metrics: `score`, `incident_count`, `critical_count`, `warning_count`,
`dead_air_s` (longest dead-air silence), `latency_gap_s` (longest dead-air or
latency-spike gap), `talk_over_s` (longest barge-in or talk-over overlap),
`duration_s`. Incident test: `{"incident_type", "severity_at_least"}`, where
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

State is per rule and agent. A rule alerts when it matches and is not within its
cooldown; a delivery that fails does not start the cooldown, so the next call
retries it. An open incident resolves once its last scored call was clean and
`cooldown_min` has passed since the rule last matched, checked on each call and
at the end of every cycle, so it resolves without waiting for another call. A
rule that flaps (a match, a clean call, a match) inside its cooldown stays one
incident.

## Channels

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

## Test the wiring

`hotato monitor test-alert --rules rules.json` sends one labelled TEST alert per
rule and channel (PagerDuty gets a trigger and an immediate resolve of a
test-only key). Exit 0 when every send was delivered, 1 when any failed.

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

Both are also pages in the local workspace: `hotato ui --monitor-store DIR`
(or `hotato ui --score-production --monitor-store DIR`) adds `/monitor` (trends and drift)
and `/alerts` (the monitor's alert log, next to the production alert
transitions when `--production-db` is set), each with a `?format=json` mirror.

## Exit codes

`monitor run`: 0 after the requested cycle(s) or when stopped; 2 usage error.
`monitor test-alert`: 0 all delivered, 1 any failed, 2 usage error.
`monitor pin`: 0 pinned, 2 refused.
`monitor promote`: 0 every group pinned (or a dry run), 1 a group whose every
call was refused, 2 usage error.
`monitor trends`, `monitor alerts`: 0 printed, 2 usage error.
