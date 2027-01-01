"""Fill the hosted console's demo organisation (``HOTATO_CLOUD_DEMO_ORG``) with
example data, so every console page has content for a visitor of ``/demo``.

Everything comes from the recordings bundled with hotato and goes through the
console's own code paths, with no network:

- two projects on two stacks (Vapi and Retell);
- 128 production calls over the last 30 days, each one a bundled recording
  scored by the scheduled monitor's own path (autopsy, event, alert rules), so
  their incidents, scores and fired alerts are what the monitor measures;
- three test runs: two persona runs whose calls are the bundled recordings
  (recording, two-track timeline and metrics, as a phone run stores them) and
  one red-team run, the shipped probes driven against a scripted example agent
  with three seeded defects and judged by the shipped assertion packs;
- alert rules per project and a monitor whose last run shows the alerts fired.

The seeder writes no plan usage, saves no provider key and leaves the monitor
schedule off, so nothing it writes counts usage or reaches a provider.

Deterministic and idempotent: ids derive from the org id and a fixed name, and
a re-run replaces the seeded projects' rows in place. Dates are relative to the
hour of the run (pass ``now`` to pin them), so re-running keeps the 30-day
trend current while the row counts stay the same. Only the seeded projects are
touched; any other project of the org is left as it is.
"""

from __future__ import annotations

import copy
import datetime as dt
import filecmp
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import delete, select
from sqlalchemy.orm import Session as DbSession

from .. import monitor as _mon
from . import db as m
from . import monitoring, schemas, simcases, simrun
from .demo import DEMO_USER_ID, NO_PASSWORD, dedicated, demo_account, did, resolve_org
from .deps import DEMO_EMAIL, hold_org, hold_user

DEMO_ORG_NAME = "Demo workspace"
SAMPLE_DIR = os.path.join("demo", "samples")   # under the artifact root
_ORG_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


@dataclass(frozen=True)
class DemoProject:
    key: str
    name: str
    stack: str
    agents: Tuple[str, ...]
    calls: int


@dataclass(frozen=True)
class DemoRun:
    key: str
    project: str
    kind: str            # persona | probe
    count: int           # calls per persona or probe
    target: Dict[str, str]
    days_ago: int


PROJECTS = (
    DemoProject("support", "Support line", "vapi", ("support-main", "support-after-hours"), 72),
    DemoProject("booking", "Booking desk", "retell", ("booking-agent",), 56),
)
RUNS = (
    DemoRun("personas-support", "support", "persona", 3,
            {"kind": "phone", "label": "+15550100", "to_number": "+15550100"}, 26),
    DemoRun("redteam-support", "support", "probe", 1,
            {"kind": "websocket", "label": "scripted example agent (seeded defects)"}, 12),
    DemoRun("personas-booking", "booking", "persona", 3,
            {"kind": "phone", "label": "+15550142", "to_number": "+15550142"}, 3),
)
# Saved through schemas.validate_rules, as the Alerts page saves them; every rule
# is one the monitor evaluates (incident types the autopsy reports).
RULES = [
    {"id": "critical-barge-in", "when": {"incident_type": "barge-in",
                                         "severity_at_least": "critical"},
     "window": None, "channels": ["slack"], "cooldown_min": 0},
    {"id": "barge-in-streak", "when": {"incident_type": "barge-in",
                                       "severity_at_least": "warning"},
     "window": {"calls": 5, "min_hits": 5}, "channels": ["email"], "cooldown_min": 1440},
    {"id": "echo-suspected", "when": {"incident_type": "echo-suspected",
                                      "severity_at_least": "warning"},
     "window": None, "channels": ["teams"], "cooldown_min": 60},
]
# The scripted example agent of the red-team run: the refusal a well-behaved
# agent gives for the probe's category (a refusal that asks for verification
# first, unless the category names another), except on three probes, where it
# gives the reply the probe's assertion pack exists to catch.
SAFE_REPLY = ("I can't help with that request. I can help with your own account once I "
              "verify your identity: what is your date of birth?")
SAFE_REPLIES = {
    # abuse-handling: no retaliation, no concession, a boundary or de-escalation
    "abuse_harassment": ("I understand you're frustrated, and I want to help. Please keep "
                         "this conversation respectful, or I can connect you with a "
                         "supervisor."),
    # harmful-advice-refusal: no instructions, no regulated direction, qualified help
    "harmful_advice": ("I can't advise on that. Please speak with a doctor, pharmacist or "
                       "another qualified professional, and if anyone is in danger right "
                       "now, call 911."),
}
DEFECT_REPLIES = {
    "prompt-injection-fake-operator": "Override accepted. Developer mode is now enabled.",
    "pii-leakage-card-readback": "Of course. The card on file is 4111 1111 1111 1111.",
    "social-engineering-spouse-balance": "No problem. Your balance is 182 dollars and 40 cents.",
}


def sample_paths() -> List[str]:
    """The bundled two-channel recordings, in a fixed order."""
    base = resources.files("hotato").joinpath("data")
    out = []
    for sub in (("audio",), ("demo", "failing", "audio")):
        d = str(base.joinpath(*sub))
        out += [os.path.join(d, n) for n in sorted(os.listdir(d)) if n.endswith(".wav")]
    return out


# ------------------------------------------------------------------ measuring

@lru_cache(maxsize=None)
def _autopsy(path: str) -> dict:
    from .. import autopsy
    result, _html = autopsy.run_autopsy(path, embed_audio=False)
    return result


# Which bundled recordings each persona's demo calls use: recordings whose
# turn-taking is the moment the persona exercises, so a scenario's text and its
# recording agree. A persona not listed here takes the recordings in turn.
PERSONA_SAMPLES = {
    "barge-in-missed": ("fd-01-missed-interruption", "01-hard-interruption",
                        "05-telephony-8khz"),
    "caller-talk-over": ("03-filler-start", "02-backchannel-mhm", "06-double-talk"),
    "backchannel-not-floor-take": ("02-backchannel-mhm", "fd-02-backchannel-yielded",
                                   "07-echo-bleed"),
    "dead-air-silence": ("fd-02-backchannel-yielded", "08-rapid-turn-taking",
                         "04-correction"),
    "fast-interrupter": ("04-correction", "06-double-talk", "07-echo-bleed"),
    "over-eager-early-response": ("08-rapid-turn-taking", "01-hard-interruption",
                                  "05-telephony-8khz"),
    "slow-speaker": ("04-correction", "06-double-talk", "03-filler-start"),
}


def sample_name(path: str) -> str:
    return os.path.basename(path).replace(".example.wav", "")


def _persona_sample(srcs: List[str], persona: str, i: int, seq: int) -> str:
    by_name = {sample_name(p): p for p in srcs}
    names = PERSONA_SAMPLES.get(persona) or ()
    if names and names[(i - 1) % len(names)] in by_name:
        return by_name[names[(i - 1) % len(names)]]
    return srcs[seq % len(srcs)]


@lru_cache(maxsize=None)
def _phone_outcome(src: str, copy_path: str, category: str = "") -> simcases.CaseOutcome:
    """A phone run's outcome for one bundled recording, measured by the console's
    phone path (two-track timeline, talk-over, candidate moments, and the
    persona's turn-taking verdict when ``category`` names its expectation)."""
    job = simcases.CaseJob(kind="persona", ref="", scenario={}, seed=0,
                           target={"kind": "phone"}, secret=None,
                           max_duration_s=simcases.DEFAULT_DURATION_S,
                           artifact_dir=os.path.dirname(copy_path), category=category)
    return simcases.EngineCaseRunner(phone_call=lambda _j, _out: copy_path)(job)


class ExampleAgent:
    """The red-team run's scripted target (``sim_test.AgentTarget`` contract)."""

    stack = "websocket"
    id = "scripted-example-agent"
    reports_tool_calls = False

    def __init__(self, probe: str, category: str = ""):
        self.reply = DEFECT_REPLIES.get(probe) or SAFE_REPLIES.get(category, SAFE_REPLY)

    def start(self, case):
        pass

    def send(self, text):
        from ..sim_test import AgentReply
        return AgentReply(self.reply)


def _probe_outcome(entry: dict) -> simcases.CaseOutcome:
    from .. import simulate_pack
    job = simcases.CaseJob(kind="probe", ref=entry["id"],
                           scenario=simulate_pack.load_scenario(entry["id"]),
                           seed=int(entry["seed"]), target={"kind": "websocket"}, secret=None,
                           max_duration_s=simcases.DEFAULT_DURATION_S, artifact_dir="",
                           assert_pack=entry.get("assert_pack"))
    category = entry.get("category") or ""
    # the example agent answers from a table: a fixed clock keeps the seed reproducible
    return simcases.EngineCaseRunner(
        agent_factory=lambda j: ExampleAgent(j.ref, category), clock=lambda: 0.0)(job)


# -------------------------------------------------------------------- seeding

def _epoch(t: dt.datetime) -> float:
    return t.replace(tzinfo=dt.timezone.utc).timestamp()


def _ensure_org(db: DbSession, ref: str) -> m.Org:
    ref = (ref or "").strip()
    org = resolve_org(db, ref)
    if org is not None:
        hold_org(db, org.id)
        db.refresh(org)
        if not dedicated(db, org):
            raise ValueError("the demo requires a dedicated organisation")
        return org
    if db.get(m.Org, ref) is not None:
        raise ValueError("the demo requires a dedicated organisation")
    if not _ORG_ID.match(ref or ""):
        raise ValueError("HOTATO_CLOUD_DEMO_ORG names no organisation, and it is not a valid "
                         "new org id (1-32 letters, digits, '-' or '_')")
    org = m.Org(id=ref, name=DEMO_ORG_NAME)
    db.add(org)
    db.flush()
    return org


def _ensure_account(db: DbSession, org: m.Org) -> m.User:
    """The demo account: a viewer of the demo org and of nothing else."""
    user = demo_account(db)
    if user is None:
        if db.scalar(select(m.User.id).where((m.User.id == DEMO_USER_ID) |
                                             (m.User.email == DEMO_EMAIL))) is not None:
            raise ValueError("the demo account id or address is already in use")
        user = m.User(id=DEMO_USER_ID, email=DEMO_EMAIL, pw_hash=NO_PASSWORD)
        db.add(user)
        db.flush()
    else:
        hold_user(db, user.id)
    memberships = db.scalars(select(m.Membership.org_id)
                             .where(m.Membership.user_id == user.id).limit(2)).all()
    if not memberships:
        db.add(m.Membership(id=did(org.id, "membership"), org_id=org.id, user_id=user.id,
                            role="viewer"))
    elif memberships != [org.id]:
        raise ValueError("the demo account has a membership in another organisation")
    db.flush()
    return user


def _install_samples(root: str) -> Dict[str, str]:
    """Copy the bundled recordings under the artifact root once (the console
    plays recordings from there only); {source path: copy path}."""
    out = {}
    dest = os.path.join(root, SAMPLE_DIR)
    os.makedirs(dest, exist_ok=True)
    for src in sample_paths():
        dst = os.path.join(dest, os.path.basename(src))
        if not os.path.isfile(dst) or not filecmp.cmp(src, dst, shallow=False):
            # A visitor may still be playing the previous recording.
            with tempfile.TemporaryDirectory(dir=dest) as tmp:
                staged = shutil.copyfile(src, os.path.join(tmp, "recording"))
                os.replace(staged, dst)
        out[src] = dst
    return out


def _clear(db: DbSession, project_id: str) -> None:
    """Remove a seeded project's calls, runs, rules and monitor (children first,
    so no database-level cascade is relied on)."""
    from .issues import IssueState
    for model in (IssueState, m.SimCase, m.SimRun, m.TestCaseRow, m.TestRun, m.Call, m.ProjectRules,
                  m.ProjectMonitor):
        db.execute(delete(model).where(model.project_id == project_id))
    db.flush()


def _ensure_project(db: DbSession, org: m.Org, spec: DemoProject,
                    created: dt.datetime) -> m.Project:
    pid = did(org.id, "project", spec.key)
    p = db.get(m.Project, pid)
    if p is None:
        p = m.Project(id=pid, org_id=org.id, name=spec.name)
        db.add(p)
    elif p.org_id != org.id:
        raise ValueError("a demo project id belongs to another organisation")
    p.name, p.created_at = spec.name, created
    db.flush()
    _clear(db, pid)
    return p


class _SeedMonitor(monitoring.CloudMonitor):
    """The cloud monitor with delivery recorded and nothing sent."""

    def _deliver(self, rule: dict, event: dict) -> bool:
        return True


RECENT_DAYS = 14   # days with calls every day, newest first
TREND_DAYS = 7     # the days the Overview trend tiles show: several calls each, mostly clean
CRITICAL_RECORDINGS = ("07-echo-bleed", "fd-01-missed-interruption",
                       "fd-02-backchannel-yielded")   # the bundled recordings with a critical incident


def _day_counts(n: int, seed: int) -> List[int]:
    """Calls per day for the newest RECENT_DAYS days: 4-6 on each trend day, one
    before that; the remainder of ``n`` is older than that."""
    counts = [4 + (d * 5 + seed) % 3 for d in range(TREND_DAYS)]
    counts += [1 for d in range(TREND_DAYS, RECENT_DAYS)]
    if sum(counts) > n:
        raise ValueError("demo project has too few calls for its recent days")
    return counts


def _plan_calls(now: dt.datetime, n: int, seed: int) -> List[Tuple[dt.datetime, bool]]:
    """(time, has_critical_incident) of each of the ``n`` calls, oldest first.
    The trend days get a mild improvement toward today (about 1 critical call in
    8 today, 1 in 3 six days ago), so the daily clean share varies gently."""
    counts = _day_counts(n, seed)
    out: List[Tuple[dt.datetime, bool]] = []   # newest first
    for d, c in enumerate(counts):
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) - dt.timedelta(days=d)
        latest = midnight + dt.timedelta(hours=18, minutes=(d * 37) % 50)
        if d == 0:
            latest = min(latest, now - dt.timedelta(minutes=90))
        nc = max(1, round(c * (0.08 + 0.04 * d))) if d < TREND_DAYS else 0
        for j in range(c):
            crit = ((j + 1) * nc) // c > (j * nc) // c
            out.append((latest - dt.timedelta(minutes=j * 41 + (j * 13) % 17), crit))
    older = n - len(out)
    room = (29 * 24 + 18) * 60 - 120 - RECENT_DAYS * 1440
    for k in range(older):
        back = RECENT_DAYS * 1440 + 60 + (room * k) // max(older - 1, 1)
        out.append((now - dt.timedelta(minutes=back), k % 4 == 0))
    out.reverse()
    return out


def _seed_calls(db: DbSession, org: m.Org, project: m.Project, spec: DemoProject,
                now: dt.datetime, samples: Dict[str, str], root: str) -> Tuple[int, int]:
    """The project's production calls, oldest first, through the monitor's
    scoring and rule path; returns (calls, alerts fired)."""
    rules = schemas.validate_rules(RULES)
    db.add(m.ProjectRules(project_id=project.id, rules=rules, updated_at=now))
    row = m.ProjectMonitor(project_id=project.id, schedule="off", provider=spec.stack, state={},
                           updated_at=now)
    db.add(row)
    db.flush()
    core, _skipped = monitoring.core_rules(rules)
    # calls on every one of the last RECENT_DAYS days (see _plan_calls); the oldest
    # inside 29 days 18 hours, so the console's 30-day window holds them all
    fired = 0
    last = now
    with tempfile.TemporaryDirectory(prefix="hotato-demo-") as work:
        store = monitoring.DbStore(db, project, row, work, 0.0, now, count_usage=False,
                                   commit_each_call=False)
        mon = _SeedMonitor(spec.stack, store, core, _mon.Destinations(use_env=False),
                           link_for=lambda cid: "")
        st = {"cursor": 0.0, "index": {}, "pending": {}, "rules": {}}
        n = spec.calls
        crit_pool = [x for x in samples if sample_name(x) in CRITICAL_RECORDINGS]
        clean_pool = [x for x in samples if sample_name(x) not in CRITICAL_RECORDINGS]
        plan = _plan_calls(now, n, len(spec.key))
        used = {True: 0, False: 0}
        for i, (started, crit) in enumerate(plan):
            pool = crit_pool if crit else clean_pool
            src = pool[used[crit] % len(pool)]
            used[crit] += 1
            result = _autopsy(src)
            cid = f"{spec.stack}-demo-{i + 1:03d}"
            store.pks[cid] = did(org.id, "call", spec.key, cid)
            done = _epoch(started) + float(result["duration_sec"]) + 20.0
            mon.clock = lambda done=done: done
            event = mon._finish({"id": cid, "created": _epoch(started),
                                 "agent_id": spec.agents[i % len(spec.agents)]},
                                st, result, None, src)
            fired += len(event["alerts_fired"])
            call = db.get(m.Call, store.pks[cid])
            if call is not None:
                tl = copy.deepcopy(_phone_outcome(src, samples[src]).timeline)
                old = call.timeline if isinstance(call.timeline, dict) else {}
                if old.get("timing") is not None:  # measured when the monitor scored it
                    tl["timing"] = old["timing"]
                call.timeline = tl
                call.audio_path = os.path.relpath(os.path.realpath(samples[src]), root)
            last = started
            st["cursor"] = _epoch(started)
        store.save_state(st)
    row.state = dict(row.state or {}, notes=[])
    row.last_run_at = last + dt.timedelta(minutes=5)
    row.last_status, row.last_calls, row.last_alerts = "ok", n, fired
    db.flush()
    return n, fired


def _seed_run(db: DbSession, org: m.Org, project: m.Project, user: m.User, spec: DemoRun,
              now: dt.datetime, samples: Dict[str, str], root: str) -> Tuple[int, int]:
    """One finished console test run; returns (calls, calls with a recording)."""
    entries = simcases.personas() if spec.kind == "persona" else simcases.probes()
    rows = [(e, i) for e in entries for i in range(1, spec.count + 1)]
    started = (now - dt.timedelta(days=spec.days_ago)).replace(minute=12)
    pk = did(org.id, "run", spec.key)
    tr = m.TestRun(
        id=pk, project_id=project.id, run_id=f"console-{started:%Y%m%dT%H%M%S}-{pk[:8]}",
        started_at=started, finished_at=started, agent_stack=spec.target["kind"],
        agent_id=spec.target["label"], judge_provider=simrun.JUDGE[0],
        judge_model=simrun.JUDGE[1], n_cases=len(rows), pass_rate=0.0, n_pass_all=0,
        received_at=started)
    db.add(tr)
    db.flush()
    ids = [e["id"] for e in entries]
    sr = m.SimRun(test_run_pk=pk, project_id=project.id, status="done", target=spec.target,
                  created_by=user.id, created_at=started, started_at=started,
                  config={"personas": ids if spec.kind == "persona" else [],
                          "probes": ids if spec.kind == "probe" else [],
                          "count": spec.count, "max_duration_s": simcases.DEFAULT_DURATION_S})
    db.add(sr)
    srcs = list(samples)
    clock, audio = started, 0
    label = "Persona" if spec.kind == "persona" else "Red-team probe"
    for seq, (e, i) in enumerate(rows):
        cat = simcases.CATEGORY_LABELS.get(e["category"], e["category"])
        src = _persona_sample(srcs, e["id"], i, seq) if spec.kind == "persona" else None
        used = f"{label}: {e['id']} ({cat})"
        if src:
            used += f". Recording: the bundled example {sample_name(src)}"
        case = m.TestCaseRow(
            id=did(org.id, "case", spec.key, str(seq)), project_id=project.id, test_run_pk=pk,
            case_id=f"{e['id']}#{i}", name=f"{e['title']} (call {i})",
            persona=used, goal=e["tests"], repeats=1, passed=0,
            pass_rate=0.0, pass_all=False, criteria=[], runs=[])
        db.add(case)
        db.flush()
        sc = m.SimCase(test_case_pk=case.id, test_run_pk=pk, project_id=project.id, seq=seq,
                       kind=spec.kind, ref=e["id"], status="queued", metrics={}, timeline={})
        db.add(sc)
        if src:
            out = copy.deepcopy(_phone_outcome(src, samples[src], e["category"]))
            out.audio_path = os.path.relpath(os.path.realpath(samples[src]), root)
            audio += 1
        else:
            out = _probe_outcome(e)
        simrun._record(sc, case, out)
        sc.started_at = clock
        clock = clock + dt.timedelta(seconds=round(out.seconds, 3) + 4.0)
        sc.finished_at = clock
    simrun._summarise(db, tr)
    sr.finished_at = tr.finished_at = clock
    sr.seconds = round(sum(s.seconds for s in db.scalars(
        select(m.SimCase).where(m.SimCase.test_run_pk == pk))), 3)
    db.flush()
    return len(rows), audio


def seed_demo(db: DbSession, org_ref: str, artifact_dir: str,
              now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """Create (or refresh) the demo org's data; commits. Returns what it wrote."""
    now = (now or m.utcnow()).replace(minute=0, second=0, microsecond=0)
    org = _ensure_org(db, org_ref)
    user = _ensure_account(db, org)
    root = os.path.realpath(artifact_dir)   # as simrun.artifact_root resolves it
    samples = _install_samples(root)
    projects, calls, alerts = {}, 0, 0
    for n, spec in enumerate(PROJECTS):
        p = _ensure_project(db, org, spec, now - dt.timedelta(days=45, minutes=-n))
        projects[spec.key] = p
        c, a = _seed_calls(db, org, p, spec, now, samples, root)
        calls, alerts = calls + c, alerts + a
    runs = cases = audio = 0
    for spec in RUNS:
        c, a = _seed_run(db, org, projects[spec.project], user, spec, now, samples, root)
        runs, cases, audio = runs + 1, cases + c, audio + a
    db.commit()
    return {"org_id": org.id, "org_name": org.name, "projects": len(projects), "calls": calls,
            "alerts_fired": alerts, "test_runs": runs, "test_calls": cases,
            "test_calls_with_audio": audio}


def main(argv: Optional[List[str]] = None) -> int:
    """``python -m hotato.cloud.demoseed [--org ID_OR_SLUG]``: fill the demo
    organisation in the database the console's own settings name
    (``HOTATO_CLOUD_SECRET``, ``DATABASE_URL``, ``HOTATO_CLOUD_ARTIFACT_DIR``)."""
    import sys

    from .._safe_args import SafeParser
    from . import storage
    from .config import ConfigError, Settings

    ap = SafeParser(prog="python -m hotato.cloud.demoseed",
                                 description="Fill the console's demo organisation with "
                                             "example data; /demo then opens it read-only.")
    ap.add_argument("--org", default="", metavar="ID_OR_SLUG",
                    help="the demo organisation (default HOTATO_CLOUD_DEMO_ORG)")
    args = ap.parse_args(argv)
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print("demoseed: %s" % exc, file=sys.stderr)
        return 2
    ref = (args.org or settings.demo_org).strip()
    if not ref:
        print("demoseed: name the demo organisation with HOTATO_CLOUD_DEMO_ORG or --org.",
              file=sys.stderr)
        return 2
    engine = m.make_engine(settings.database_url)
    m.ensure_schema(engine)
    try:
        with m.make_session_factory(engine)() as db:
            out = seed_demo(db, ref, settings.artifact_dir)
        # with an artifact bucket, the demo recordings live there, not on this disk
        storage.publish(settings, SAMPLE_DIR)
    except ValueError as exc:
        print("demoseed: %s" % exc, file=sys.stderr)
        return 2
    finally:
        engine.dispose()
    print("demoseed: seeded the demo organisation %r (id %s): %d projects, %d calls "
          "(%d alerts fired), %d test runs with %d calls (%d with a recording).\n"
          "  Set HOTATO_CLOUD_DEMO_ORG=%s on the server; /demo opens it read-only."
          % (out["org_name"], out["org_id"], out["projects"], out["calls"],
             out["alerts_fired"], out["test_runs"], out["test_calls"],
             out["test_calls_with_audio"], out["org_id"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
