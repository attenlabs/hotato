---
name: watch-production-calls
description: Use when the user wants to monitor a live voice agent's production calls (Vapi, Retell, Twilio, Telnyx, ElevenLabs, Cartesia, Bland, Synthflow, Millis, LiveKit, Pipecat), get alerts on talk-over, dead air or slow replies, see trends, or turn failing production calls into regression tests. Scores calls locally; alerts go only to targets the user configured.
license: MIT
---

# Watch production calls

1. Score the calls the store has not seen yet. The API key comes from the
   environment (for example `VAPI_API_KEY`); never ask for it in chat.

   ```bash
   hotato monitor run --stack vapi --once --rules rules.json --format json
   hotato monitor run --stack livekit --sessions hotato-output --once --format json
   ```

   Rules file format: docs/MONITOR.md. Without `--rules`, calls are scored and
   stored and nothing is sent.

2. Keep it running as a service the user owns (systemd, cron, a container):

   ```bash
   hotato monitor run --stack vapi --every 5m --rules rules.json
   ```

   Alerts go to Slack, email, PagerDuty, Teams or a webhook only when the user set
   `HOTATO_SLACK_WEBHOOK_URL` (or the others in `hotato monitor run --help`).
   Ask before sending a test alert: `hotato monitor test-alert --rules rules.json`.

3. Read what happened:

   ```bash
   hotato monitor trends --days 7 --format json
   hotato monitor alerts --state firing --format json
   ```

4. Turn failing calls into regression tests: list first, then pin.

   ```bash
   hotato monitor promote --dry-run --format json
   hotato monitor promote --format json
   hotato prove --contracts contracts --format json
   ```

5. For a person to look at calls with audio: `hotato ui`.

Rules: the yield/hold label on a pinned call is the person's call; ask before
`--expect hold`. Never delete or relabel a contract to turn CI green. MCP: the
same steps are the `monitor`, `prove` and `ui` tools (`monitor` never loops).
