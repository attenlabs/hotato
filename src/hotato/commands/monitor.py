"""``hotato monitor`` (run, test-alert, pin, promote, trends, alerts) and ``hotato ingest``.

Production call monitoring: score every new call on a voice platform as it
arrives and send an alert to the channels you name. Nothing is sent anywhere
you did not configure: every alert target (Slack incoming webhook, email,
PagerDuty, Teams, generic webhook) is off until you pass its flag or set its
environment variable. The engine is :mod:`hotato.monitor`; this module only
parses arguments. Standard library only at import time.
"""

from __future__ import annotations

import argparse

from . import Command

# Kept in step with hotato.monitor.STACKS / hotato.ingest.STACKS by
# tests/test_monitor_command.py, so --help does not import the engine.
MONITOR_STACKS = ("vapi", "retell", "twilio", "telnyx", "elevenlabs", "cartesia",
                  "bland", "synthflow", "millis", "ultravox", "vocode", "daily", "plivo",
                  "genesys", "amazon-connect", "dialogflow-cx", "kore", "livekit", "pipecat")
INGEST_STACKS = ("vapi", "retell", "twilio", "livekit", "pipecat", "deepgram")

_FMT = dict(default="text", choices=["text", "json"], help="output format (default text)")

_EXIT = {
    "run": "0 ran the requested cycle(s) or was stopped by the operator; 2 usage error (bad rules, "
           "interval or history window, a rule naming a channel with no destination, missing "
           "credentials, a mono-only stack without --allow-mono, neither --stack nor --all, --all "
           "with no usable saved connection, an unusable store)",
    "test-alert": "0 every test alert delivered, or the preview printed; 1 at least one not "
                  "delivered; 2 unusable rules, a rule naming a channel with no destination, no "
                  "--rules without --preview, or --preview on a store that is not a monitor store",
    "pin": "0 pinned into a .hotato contract; 2 refused with the reason and no artifact",
    "promote": "0 every cluster pinned (now or earlier), or dry run, or nothing to promote; "
               "1 a cluster could not be pinned; 2 usage error",
    "trends": "0 printed; 2 not a monitor store, or a malformed --days / --end",
    "alerts": "0 printed; 2 not a monitor store, or a malformed --limit / --state",
}


def _dest_args(p):
    g = p.add_argument_group("alert targets (all off unless you set one)")
    g.add_argument("--slack-webhook-url", default=None, metavar="URL",
                   help="Slack incoming-webhook URL (else HOTATO_SLACK_WEBHOOK_URL)")
    g.add_argument("--email-to", default=None, metavar="ADDRS",
                   help="email recipients, comma separated (else HOTATO_ALERT_EMAIL_TO); sent "
                        "through the SMTP relay in HOTATO_SMTP_HOST / _PORT / _USER / _PASSWORD / "
                        "_FROM with STARTTLS")
    g.add_argument("--pagerduty-routing-key", default=None, metavar="KEY",
                   help="PagerDuty Events API v2 key (else HOTATO_PAGERDUTY_ROUTING_KEY)")
    g.add_argument("--webhook-url", default=None, metavar="URL",
                   help="generic JSON webhook URL (else HOTATO_MONITOR_WEBHOOK_URL)")
    g.add_argument("--teams-webhook-url", default=None, metavar="URL",
                   help="Microsoft Teams incoming-webhook URL (else HOTATO_TEAMS_WEBHOOK_URL)")


def _store_arg(p, what="the monitor store"):
    p.add_argument("--store", default="hotato-monitor", metavar="DIR",
                   help=f"{what} (default hotato-monitor)")


def _configure_monitor(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="monitor_command", required=True,
                                metavar="run|test-alert|pin|promote|trends|alerts")
    fmt = argparse.RawDescriptionHelpFormatter

    r = sub.add_parser(
        "run", formatter_class=fmt,
        help="score new calls and fire alert rules, once or every interval",
        description="Each cycle: list calls newer than the stored cursor, fetch each recording, "
                    "score it, write STORE/events/<call>.json, evaluate the rules and send "
                    "alerts. The first cycle pulls the history window (--since, default 7 "
                    "days); a rerun skips every call already scored. Without --rules four "
                    "default rules are on (talk-over rate, dead air, slow reply P95, failed-call "
                    "rate). A mono recording needs --allow-mono and is then reported "
                    "best-effort with a null score.",
        epilog="Exit codes: " + _EXIT["run"] + "\n\nExamples:\n"
               "  hotato monitor run --stack vapi --once --since 30d\n"
               "  hotato monitor run --all --allow-mono --since 90d --every 5m\n"
               "  hotato monitor run --stack retell --every 5m --rules rules.json "
               "--slack-webhook-url $URL\n"
               "  hotato monitor run --stack vapi --since 2026-11-01 --assistant ID1 --assistant ID2\n"
               "  hotato monitor run --stack livekit --sessions hotato-output --every 30s")
    which = r.add_mutually_exclusive_group()
    which.add_argument("--stack", default=None, choices=list(MONITOR_STACKS),
                       help="the voice platform to monitor (all but vapi, retell, twilio, telnyx "
                            "and amazon-connect need --allow-mono; livekit and pipecat need "
                            "--sessions)")
    which.add_argument("--all", dest="all_connections", action="store_true",
                       help="poll every platform saved with hotato connect, in turn, into one "
                            "store (a mono platform needs --allow-mono, or it is left out)")
    r.add_argument("--sessions", default=None, metavar="DIR",
                   help="livekit/pipecat: the folder the reporter writes one folder per "
                        "finished session into")
    r.add_argument("--every", default="5m", metavar="INTERVAL",
                   help="time between cycles, e.g. 30s, 5m, 1h (default 5m)")
    r.add_argument("--once", action="store_true", help="run one cycle and exit")
    r.add_argument("--rules", default=None, metavar="FILE",
                   help="alert rules JSON (docs/MONITOR.md); without it the four default rules "
                        "are on, sending to every alert target you set")
    r.add_argument("--no-default-rules", action="store_true",
                   help="without --rules, score and record calls but evaluate no rule")
    _store_arg(r, "state, event and recording directory")
    r.add_argument("--since", default="7d", metavar="WINDOW",
                   help="history for the first pull, when the store has no cursor: 7d, 30d, "
                        "90d (any duration), a date YYYY-MM-DD, or skip (default 7d)")
    r.add_argument("--history-limit", type=int, default=1000, metavar="N",
                   help="most calls the first pull lists (default 1000)")
    r.add_argument("--assistant", action="append", default=None, metavar="ID",
                   help="score only calls from this assistant / agent id (repeatable)")
    r.add_argument("--limit", type=int, default=50, metavar="N",
                   help="maximum calls listed per cycle (default 50)")
    r.add_argument("--allow-mono", action="store_true",
                   help="also score a mono recording, best-effort (silence timing only)")
    r.add_argument("--api-key", default=None, help="vendor API key (else the stack's variable)")
    r.add_argument("--account-sid", default=None, metavar="SID", help="twilio account SID")
    r.add_argument("--auth-token", default=None, metavar="TOKEN", help="twilio auth token")
    r.add_argument("--agent-id", default=None, metavar="ID",
                   help="cartesia (required) / elevenlabs (optional) agent id")
    r.add_argument("--model-id", default=None, metavar="ID", help="synthflow model id")
    r.add_argument("--report-url-base", default=None, metavar="URL",
                   help="alerts link to URL/<report file> instead of a local path")
    _dest_args(r)
    r.add_argument("--format", **_FMT)

    t = sub.add_parser(
        "test-alert", formatter_class=fmt,
        help="send a labelled test alert through every channel the rules name, or preview "
             "what the rules would have fired on stored calls",
        description="Posts one clearly marked TEST alert per rule and channel. With --preview "
                    "it sends nothing: it replays every call in the store through the rules "
                    "(the default rules without --rules) and lists what would have fired and "
                    "resolved.",
        epilog="Exit codes: " + _EXIT["test-alert"] + "\n\nExamples:\n"
               "  hotato monitor test-alert --rules rules.json --slack-webhook-url $URL\n"
               "  hotato monitor test-alert --preview --store hotato-monitor\n"
               "  hotato monitor test-alert --preview --rules rules.json")
    t.add_argument("--rules", default=None, metavar="FILE",
                   help="alert rules JSON (required unless --preview)")
    t.add_argument("--preview", action="store_true",
                   help="send nothing; replay the store's calls through the rules")
    _store_arg(t, "the monitor store --preview replays")
    _dest_args(t)
    t.add_argument("--format", **_FMT)

    p = sub.add_parser(
        "pin", formatter_class=fmt, help="turn one monitored call into a failure contract",
        description="Resolves CALL_ID in the monitor store and pins its top critical incident "
                    "(or --incident N) through hotato pin.",
        epilog="Exit codes: " + _EXIT["pin"])
    p.add_argument("call_id", metavar="CALL_ID", help="a call id from STORE/events")
    _store_arg(p)
    p.add_argument("--incident", type=int, default=None, metavar="N",
                   help="1-based incident rank (default: top critical)")
    p.add_argument("--out", default="contracts", metavar="DIR",
                   help="contract directory (default contracts)")
    p.add_argument("--expect", choices=("yield", "hold"), default=None,
                   help="override the yield/hold decision (see hotato pin)")
    p.add_argument("--id", dest="contract_id", default=None, help="contract id")
    p.add_argument("--reviewer", default=None, help="accountable reviewer's name")
    p.add_argument("--force", action="store_true",
                   help="overwrite an existing bundle with the same id")
    p.add_argument("--format", **_FMT)

    pr = sub.add_parser(
        "promote", formatter_class=fmt,
        help="pin one failure contract per cluster of failing monitored calls",
        description="Groups the failing calls by agent and top critical incident type and pins "
                    "one contract per cluster from its worst call. STORE/monitor-promoted.json "
                    "records what was pinned, so a rerun only pins new clusters.",
        epilog="Exit codes: " + _EXIT["promote"])
    _store_arg(pr)
    pr.add_argument("--out", default="contracts", metavar="DIR",
                    help="contract directory (default contracts)")
    pr.add_argument("--call", action="append", default=None, metavar="ID",
                    help="consider only this call id (repeatable)")
    pr.add_argument("--since", default=None, metavar="WINDOW",
                    help="consider only calls scored within this window (e.g. 24h, 7d)")
    pr.add_argument("--dry-run", action="store_true",
                    help="list the clusters and the call each would pin; write nothing")
    pr.add_argument("--reviewer", default=None, help="accountable reviewer's name")
    pr.add_argument("--format", **_FMT)

    tr = sub.add_parser(
        "trends", formatter_class=fmt,
        help="per-day call counts, stability, incidents and drift status",
        description="Reads STORE/events and prints one row per day, plus each drift rule's "
                    "last status.",
        epilog="Exit codes: " + _EXIT["trends"])
    _store_arg(tr)
    tr.add_argument("--days", default=None, metavar="N", help="days to show (default 14)")
    tr.add_argument("--end", default=None, metavar="YYYY-MM-DD",
                    help="last day of the window (default today, UTC)")
    tr.add_argument("--agent", default=None, metavar="ID", help="only calls from this agent")
    tr.add_argument("--format", **_FMT)

    al = sub.add_parser(
        "alerts", formatter_class=fmt,
        help="the alert transitions the monitor recorded, newest first",
        description="Reads STORE/alerts.jsonl: every time a rule fired or resolved, with the "
                    "rule, the call that moved it and the channels sent.",
        epilog="Exit codes: " + _EXIT["alerts"])
    _store_arg(al)
    al.add_argument("--limit", default=None, metavar="N", help="most transitions (default 50)")
    al.add_argument("--rule", default=None, metavar="NAME", help="only this rule")
    al.add_argument("--state", default=None, choices=("firing", "resolved"),
                    help="only fire or only resolve transitions")
    al.add_argument("--format", **_FMT)


def _dump(obj) -> str:
    from .. import errors as _errors
    return _errors.safe_json_dumps(obj, indent=2)


def _dest(args):
    from .. import monitor as _monitor
    return _monitor.Destinations(
        slack_url=args.slack_webhook_url, pagerduty_key=args.pagerduty_routing_key,
        webhook_url=args.webhook_url, teams_url=args.teams_webhook_url,
        email_to=args.email_to, report_url_base=getattr(args, "report_url_base", None))


def _run_monitor(args) -> int:
    from .. import monitor as _monitor
    from .. import monitor_trends as _trends
    from .. import pincmd as _pincmd

    cmd = args.monitor_command
    if cmd == "run":
        # runs, scored calls and fired alerts also go to the shared results store
        # (hotato.store), so they show in `hotato ui` dashboards and trends
        from .. import store as _store
        if not args.stack and not args.all_connections:
            raise ValueError("monitor run needs --stack PLATFORM, or --all for every "
                             "platform saved with hotato connect")
        with _store.open_store() as results:
            return _monitor.run_monitor(
                args.stack, every=args.every, once=args.once, rules_path=args.rules,
                store=args.store, api_key=args.api_key, allow_mono=args.allow_mono,
                since=args.since, limit=args.limit, dest=_dest(args), fmt=args.format,
                sessions=args.sessions, account_sid=args.account_sid,
                auth_token=args.auth_token, agent_id=args.agent_id,
                model_id=args.model_id, results=results,
                all_connections=args.all_connections, history_limit=args.history_limit,
                assistants=args.assistant, use_default_rules=not args.no_default_rules)
    if cmd == "test-alert":
        if args.preview:
            return _monitor.run_alert_preview(args.rules, store=args.store, fmt=args.format,
                                              dest=_dest(args))
        if not args.rules:
            raise ValueError("test-alert needs --rules FILE (or --preview to replay the "
                             "store's calls through the default rules)")
        return _monitor.run_test_alert(args.rules, dest=_dest(args), fmt=args.format)
    if cmd == "pin":
        result = _monitor.run_monitor_pin(
            args.call_id, store=args.store, incident=args.incident, out_dir=args.out,
            expect=args.expect, contract_id=args.contract_id, reviewer=args.reviewer,
            force=args.force)
        print(_dump(result) if args.format == "json" else _pincmd.render_text(result))
        return 0
    if cmd == "promote":
        result = _monitor.run_monitor_promote(
            store=args.store, out_dir=args.out, call_ids=args.call, since=args.since,
            dry_run=args.dry_run, reviewer=args.reviewer)
        print(_dump(result) if args.format == "json" else _monitor.render_promote_text(result))
        return 1 if result["counts"]["refused"] else 0
    if cmd == "trends":
        model = _trends.build_monitor_trends(args.store, days=args.days, end=args.end,
                                             agent=args.agent)
        print(_dump(model) if args.format == "json" else _trends.render_trends_text(model))
        return 0
    if cmd == "alerts":
        model = _trends.build_monitor_alerts(
            args.store, limit=args.limit, rule=args.rule,
            state=args.state.upper() if args.state else None)
        print(_dump(model) if args.format == "json" else _trends.render_alerts_text(model))
        return 0
    raise ValueError(f"unknown monitor command {cmd!r}")


def _configure_ingest(p: argparse.ArgumentParser) -> None:
    from ..channels import parse_channel
    p.add_argument("--stack", required=True, choices=list(INGEST_STACKS),
                   help="voice stack the webhook came from (deepgram: the agent's own event "
                        "log and recording)")
    p.add_argument("--event", metavar="PAYLOAD.json",
                   help="the platform webhook payload (JSON, or a form-encoded body for "
                        "Twilio); untrusted data, never executed")
    p.add_argument("--call-id", metavar="ID", help="[vapi|retell] a call id instead of --event")
    p.add_argument("--recording-sid", metavar="RE...",
                   help="[twilio] a Recording SID instead of --event")
    p.add_argument("--allow-mono", action="store_true",
                   help="fetch a mono-only recording (retell/twilio); reported not scorable")
    p.add_argument("--caller-channel", type=parse_channel,
                   help="caller side (left/right); default left, and the report says when it was assumed")
    p.add_argument("--agent-channel", type=parse_channel)
    p.add_argument("--top", type=int, default=20,
                   help="cap the listing by salience; 0 shows all (default 20)")
    p.add_argument("--min-gap", type=float, default=2.0,
                   help="minimum response gap in seconds to surface (default 2.0)")
    p.add_argument("--format", **_FMT)
    p.add_argument("--out", default=None, metavar="report.html",
                   help="also write an HTML candidate report here")
    p.add_argument("--stereo", default=None, metavar="FILE", help="[deepgram] two-channel WAV")
    p.add_argument("--caller", default=None, metavar="FILE", help="[deepgram] caller mono WAV")
    p.add_argument("--agent", default=None, metavar="FILE", help="[deepgram] agent mono WAV")
    p.add_argument("--aligned", action="store_true",
                   help="[deepgram] attest that both mono files start together (required if lengths differ by >0.5 s)")
    p.add_argument("--keep", default=None, metavar="DIR",
                   help="[deepgram] write deepgram__<id>.wav and its call record into DIR")


def _run_ingest(args) -> int:
    from .. import ingest as _ingest
    return _ingest.run_ingest(
        args.stack, event=args.event, call_id=args.call_id, recording_sid=args.recording_sid,
        caller_channel=args.caller_channel, agent_channel=args.agent_channel,
        allow_mono=args.allow_mono, out=args.out, fmt=args.format, top=args.top,
        min_gap=args.min_gap, stereo=args.stereo, caller=args.caller, agent=args.agent,
        keep=args.keep, aligned=args.aligned)


COMMANDS = [
    Command(
        name="monitor",
        exit_codes=((0, "completed or stopped"),
                    (1, "test alert delivery or cluster promotion failed"),
                    (2, "invalid configuration or unusable input")),
        help="score every new call on your voice platform as it arrives and alert Slack, email "
             "or a webhook on your rules",
        description="Production call monitoring. `monitor run` lists new calls on a Vapi, "
                    "Retell, Twilio, Telnyx, ElevenLabs, Cartesia, Bland, Synthflow, Millis, "
                    "Ultravox, Vocode, Daily, Plivo, Genesys Cloud, Amazon Connect, Dialogflow "
                    "CX or Kore.ai account (or new finished LiveKit / Pipecat sessions; --all "
                    "polls every saved connection), fetches each recording, checks it, writes "
                    "one event file per call and fires the alert rules in your rules file, or "
                    "four default rules without one. The first pull takes the history window "
                    "you choose (--since). A call is scored once; a restart resumes from "
                    "the stored cursor. Alert targets are off until you set a flag or "
                    "environment variable: HOTATO_SLACK_WEBHOOK_URL (Slack incoming webhook), "
                    "HOTATO_ALERT_EMAIL_TO with the HOTATO_SMTP_* relay settings, "
                    "HOTATO_PAGERDUTY_ROUTING_KEY, HOTATO_TEAMS_WEBHOOK_URL, "
                    "HOTATO_MONITOR_WEBHOOK_URL. Format and rules: docs/MONITOR.md.",
        epilog="Exit codes: 0 = ran and finished, or the report printed; 1 = test-alert "
               "delivered nothing to a channel, or promote could not pin a cluster; "
               "2 = usage error (bad rules, missing credentials, unusable store).",
        configure=_configure_monitor, run=_run_monitor),
    Command(
        name="ingest",
        exit_codes=((0, "listed candidates (possibly none)"),
                    (2, "unusable input, fetch error or unscorable recording")),
        help="point a call-completed webhook at hotato to scan each call for candidate moments",
        description="Parses a platform webhook payload for the call id or recording locator, "
                    "fetches the dual-channel recording the way `hotato scan --from` does and "
                    "lists candidate turn-taking moments. Discovery, never a verdict: promote "
                    "a candidate with `hotato pin`. You own the trigger (a webhook handler or "
                    "a cron). Docs: docs/INGEST.md.",
        epilog="Exit codes: 0 = candidates listed (or none found); 2 = usage error: an "
               "unusable payload, missing credentials, or a recording that cannot be scored.",
        configure=_configure_ingest, run=_run_ingest),
]
