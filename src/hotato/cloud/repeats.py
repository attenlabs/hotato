"""How often a test passes, and what changed between two runs.

A run of the test set or of saved scenarios can repeat every test (1 to 10
times). A test's repeats are counted with the command line's definition
(``hotato.sim_test.run_case``): a repeat passes when it has no error and every
verdict passed; a test passed every time when all its repeats passed
(``pass_all``). A repeat that could not be scored (a contract that could not be
verified, a call that blocked or finished with no verdict) is shown apart and
is never a pass. The status words a call can end in are the run queue's own
(:data:`hotato.cloud.simrun.CASE_JUDGED`).

Two runs of the same kind compare per test: tests that got worse first, then
tests that got better, then changed figures with both values, then the count
of the unchanged. Tests in only one run are listed apart. The figures are the
ones each run stored when it measured them (talk-over, reply time, time to
stop); a figure nobody measured reads "not measured", never 0.

Tests of the set can be put in a named group, and a run can cover one group.
New tables only (created by ``create_all``). Own router.
"""

from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm import Session as DbSession

from . import bounds, jobs, simcases, simrun, testset
from . import db as m
from .config import Settings
from .deps import (
    ProjectCtx,
    csrf_guard,
    get_db,
    project_ctx,
    redirect,
    render,
    require_user,
    user_projects,
)

router = APIRouter()

MAX_REPEATS = simcases.MAX_COUNT          # 1 to 10, the same cap as calls per scenario
MAX_CHECKS = testset.MAX_ITEMS            # tests times repeats in one test-set run
CHANCE_P = 0.05                           # a change this likely by chance is not called real
MAX_GROUP_NAME = 60
MAX_GROUPS = 50
PICK_RUNS = 40

PASS, FAIL, UNSCORED = "pass", "fail", "unscored"
EVERY, SOME, NEVER, NOT_SCORED = "every", "some", "never", "not scored"
BUCKET_WORDS = {EVERY: "Passed every time", SOME: "Passed some of the time",
                NEVER: "Never passed", NOT_SCORED: "Not scored"}
FIGURES = (("reply_s", "Reply time"), ("talk_over_s", "Talk-over"), ("yield_s", "Time to stop"))
FIGURE_NAMES = dict(FIGURES)
_CALL_SUFFIX = re.compile(r"\s*\(call \d+\)$")
_NOT_TESTS = ("gate:", "measure:")        # CI rows that are gates or notes, not tests


# ------------------------------------------------------------------ tables

class TestSetGroup(m.Base):
    """A named group of the project's test set. Deleting it ungroups its tests."""
    __test__ = False
    __tablename__ = "test_set_groups"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[str] = m._pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    name: Mapped[str] = mapped_column(String(MAX_GROUP_NAME))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=m.utcnow)


class TestSetGroupItem(m.Base):
    """The group one test (a pinned contract) is in; a test is in at most one."""
    __test__ = False
    __tablename__ = "test_set_group_items"
    item_id: Mapped[str] = mapped_column(
        ForeignKey("test_set_items.id", ondelete="CASCADE"), primary_key=True)
    group_id: Mapped[str] = mapped_column(
        ForeignKey("test_set_groups.id", ondelete="CASCADE"), index=True)


class RunInfo(m.Base):
    """What a test-set run covered: how many repeats and which group (its name is
    kept, so the run still says what it covered after the group is deleted)."""
    __tablename__ = "run_infos"
    test_run_pk: Mapped[str] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    repeats: Mapped[int] = mapped_column(Integer, default=1)
    group_name: Mapped[Optional[str]] = mapped_column(String(MAX_GROUP_NAME), nullable=True)


# ------------------------------------------------------------------- tally

@dataclass
class Tally:
    """The repeats of one test: how many passed, failed, or could not be scored."""
    passed: int = 0
    failed: int = 0
    unscored: int = 0

    @property
    def total(self) -> int:
        return self.passed + self.failed + self.unscored

    @property
    def judged(self) -> int:
        return self.passed + self.failed

    @property
    def bucket(self) -> str:
        if not self.judged:
            return NOT_SCORED
        if self.passed == self.total:      # sim_test: pass_all is passed == n
            return EVERY
        return NEVER if self.passed == 0 else SOME

    @property
    def rate(self) -> Optional[float]:
        return self.passed / self.judged if self.judged else None

    def words(self) -> str:
        if not self.judged:
            return "not scored"
        base = f"passed {self.passed} of {self.judged}" if self.unscored else \
            f"passed {self.passed} of {self.total}"
        return base + (f", {self.unscored} not scored" if self.unscored else "")


def tally(outcomes: Sequence[str]) -> Tally:
    return Tally(passed=sum(1 for o in outcomes if o == PASS),
                 failed=sum(1 for o in outcomes if o == FAIL),
                 unscored=sum(1 for o in outcomes if o == UNSCORED))


def outcome_of_status(status: str) -> str:
    """A console call's outcome from its status: the run queue's judged calls are
    passed, failed, error (an error is a failed call, as in the pass rate)."""
    if status not in simrun.CASE_JUDGED:
        return UNSCORED
    return PASS if status == "passed" else FAIL


def outcome_of_run(run: Any, *, ci: bool = False) -> str:
    """One repeat's outcome from its stored run, by the command line's rule
    (``sim_test._run_passed``); one with no verdicts, or an error and none, was
    not scored."""
    from .. import sim_test

    if not isinstance(run, dict):
        return UNSCORED
    verdicts = run.get("verdicts") or []
    if not isinstance(verdicts, list) or not verdicts:
        return UNSCORED
    if ci:
        # CI accepts an existing failure for the build, not for the contract.
        if run.get("known_failure"):
            return FAIL
        # Older reports kept verification errors only in the generated explanation.
        first = verdicts[0] if isinstance(verdicts[0], dict) else {}
        if run.get("ci_outcome") == "error" or (
                "ci_outcome" not in run and
                str(first.get("explanation")).startswith("error: could not be verified")):
            return UNSCORED
    statuses = [v.get("verdict") if isinstance(v, dict) else None for v in verdicts]
    if FAIL in statuses:
        return FAIL
    if any(status != PASS for status in statuses):
        return UNSCORED
    return PASS if sim_test._run_passed({"error": run.get("error"), "verdicts": verdicts}) \
        else FAIL


# --------------------------------------------------------------- run reading

@dataclass
class TestResult:
    __test__ = False
    key: str
    name: str
    outcomes: List[str] = field(default_factory=list)
    case_pks: List[str] = field(default_factory=list)
    figures: List[Dict[str, float]] = field(default_factory=list)

    @property
    def tally(self) -> Tally:
        return tally(self.outcomes)

    def figure(self, name: str) -> Optional[float]:
        vals = [f[name] for f in self.figures if f.get(name) is not None]
        return sum(vals) / len(vals) if vals else None

    def case_pk(self) -> Optional[str]:
        """The call a row links to: the first repeat that failed, else the first."""
        for o, pk in zip(self.outcomes, self.case_pks):
            if o == FAIL:
                return pk
        return self.case_pks[0] if self.case_pks else None


def _sim_figures(metrics: Any) -> Dict[str, float]:
    mt = metrics if isinstance(metrics, dict) else {}
    out: Dict[str, float] = {}
    if mt.get("reply_latency_mean_ms") is not None:
        out["reply_s"] = float(mt["reply_latency_mean_ms"]) / 1000.0
    if mt.get("talk_over_seconds") is not None:
        out["talk_over_s"] = float(mt["talk_over_seconds"])
    return out


def tests_of_run(db: DbSession, run: m.TestRun, *, settings=Settings) -> List[TestResult]:
    """The run's tests with their repeats. A console run holds one call per
    repeat (grouped by the scenario or persona they drove); a test-set or CI run
    holds one case per contract with its repeats inside."""
    cases = list(db.scalars(select(m.TestCaseRow).where(m.TestCaseRow.test_run_pk == run.id)
                            .order_by(m.TestCaseRow.name, m.TestCaseRow.id)
                            .limit(settings.max_scan_rows + 1)))
    # A case with individual runs need not carry an aggregate pass count.
    bounds.check_repeats(settings, (
        (c.repeats, getattr(c, "passed", 0), len(c.runs or [])) for c in cases))
    sims = {s.test_case_pk: s for s in db.scalars(
        select(m.SimCase).where(m.SimCase.test_run_pk == run.id))}
    out: Dict[str, TestResult] = {}
    order: List[str] = []
    if sims:
        for c in sorted(cases, key=lambda c: sims[c.id].seq if c.id in sims else 0):
            sc = sims.get(c.id)
            if sc is None:
                continue
            key = f"{sc.kind}:{sc.ref}"
            t = out.get(key)
            if t is None:
                t = out[key] = TestResult(key, _CALL_SUFFIX.sub("", c.name))
                order.append(key)
            t.outcomes.append(outcome_of_status(sc.status))
            t.case_pks.append(c.id)
            t.figures.append(_sim_figures(sc.metrics))
        return _tell_apart([out[k] for k in order])
    for c in cases:
        if run.agent_stack == testset.CI_STACK and c.case_id.startswith(_NOT_TESTS):
            continue
        runs = c.runs if isinstance(c.runs, list) and c.runs else []
        t = TestResult(c.case_id, c.name)
        if runs:
            t.outcomes = [outcome_of_run(r, ci=run.agent_stack == testset.CI_STACK) for r in runs]
            t.figures = [r.get("figures") or {} if isinstance(r, dict) else {} for r in runs]
            for _ in range(len(runs), int(c.repeats or 1)):
                t.outcomes.append(UNSCORED)
                t.figures.append({})
        else:   # a case with no stored repeats: its own counts
            n = max(1, int(c.repeats or 1))
            passed = getattr(c, "passed", None)
            if passed is None or not c.criteria:
                t.outcomes = [UNSCORED] * n
            else:
                t.outcomes = [PASS] * int(passed) + [FAIL] * max(0, n - int(passed))
            t.figures = [{} for _ in t.outcomes]
        t.case_pks = [c.id] * len(t.outcomes)
        out[c.case_id] = t
    return _tell_apart(list(out.values()))


def _tell_apart(tests: List[TestResult]) -> List[TestResult]:
    """Two tests with one name get their ids after it, so their rows differ."""
    seen: Dict[str, int] = {}
    for t in tests:
        seen[t.name] = seen.get(t.name, 0) + 1
    for t in tests:
        if seen[t.name] > 1:
            t.name = f"{t.name} ({t.key.split(':', 1)[-1]})"
    return tests


def ci_extras(db: DbSession, run: m.TestRun) -> Dict[str, Any]:
    """What a CI run reports besides its tests: each gate's outcome and how many
    recordings it could not measure. Neither is a test, and neither is a pass."""
    out: Dict[str, Any] = {"gates": {}, "skipped": 0}
    if run.agent_stack != testset.CI_STACK:
        return out
    for c in db.scalars(select(m.TestCaseRow).where(m.TestCaseRow.test_run_pk == run.id)):
        if c.case_id.startswith("gate:"):
            out["gates"][c.name.removeprefix("Gate: ")] = bool(c.pass_all)
        elif c.case_id.startswith("measure:"):
            digits = re.search(r"\d+", c.name)
            out["skipped"] = int(digits.group()) if digits else 1
    return out


def summary(tests: Sequence[TestResult]) -> Dict[str, Any]:
    """How many tests passed every time, some of the time, never, or were not scored."""
    counts = {EVERY: 0, SOME: 0, NEVER: 0, NOT_SCORED: 0}
    for t in tests:
        counts[t.tally.bucket] += 1
    most = max((t.tally.total for t in tests), default=0)
    return {"tests": len(tests), "counts": counts, "repeats": most,
            "repeated": most > 1}


def run_kind(run: m.TestRun) -> str:
    """"set" for the test set's own runs and CI's; "console" for scenario runs."""
    return "set" if run.agent_stack in (testset.RUN_STACK, testset.CI_STACK) else "console"


def run_source(run: m.TestRun) -> str:
    if run.agent_stack == testset.CI_STACK:
        return "CI"
    return "Test set" if run.agent_stack == testset.RUN_STACK else "Scenarios"


# ----------------------------------------------------------------- comparison

def _show(v: Optional[float]) -> str:
    return "not measured" if v is None else f"{v:.2f} s"


def _chance_p(pa: int, na: int, pb: int, nb: int) -> float:
    """Two-sided exact p: how likely a split of passes this uneven between two
    runs is when the test passes equally often in both."""
    k, n = pa + pb, na + nb

    def prob(x: int) -> float:
        return math.comb(na, x) * math.comb(nb, k - x) / math.comb(n, k)

    lo, hi = max(0, k - nb), min(na, k)
    seen = prob(pa)
    return min(1.0, sum(p for p in (prob(x) for x in range(lo, hi + 1)) if p <= seen * (1 + 1e-9)))


def _has_figures(tests: Sequence[TestResult]) -> bool:
    return any(t.figure(n) is not None for t in tests for n, _ in FIGURES)


def _could_be_chance(x: Tally, y: Tally, deterministic: bool) -> bool:
    """A change is only chance when the repeats vary. A run that checks a stored
    contract gives the same result every time, so unanimous runs are real."""
    unanimous = all(t.passed in (0, t.judged) for t in (x, y))
    if deterministic and unanimous:
        return False
    return _chance_p(x.passed, x.judged, y.passed, y.judged) >= CHANCE_P


def _sure_change(x: Any, y: Any) -> int:
    """-1 when the second run passed less often, 1 when more often, whatever the
    repeats that were not scored would have shown; 0 when that is not known or when
    every repeat was scored (compare reads the rates then)."""
    if not (x.unscored or y.unscored) or not x.total or not y.total:
        return 0
    low = [t.passed / t.total for t in (x, y)]
    high = [(t.passed + t.unscored) / t.total for t in (x, y)]
    return -1 if high[1] < low[0] else 1 if low[1] > high[0] else 0


def compare(a: Sequence[TestResult], b: Sequence[TestResult],
            deterministic: bool = False) -> Dict[str, Any]:
    """Per test: passing less often, passing more often, changed figures,
    unchanged (a count), tests in one run only, tests not scored in one of them.
    A change that too few repeats back up is marked ``chance`` (CHANCE_P)."""
    ia, ib = {t.key: t for t in a}, {t.key: t for t in b}
    out: Dict[str, Any] = {"failing": [], "passing": [], "changed": [], "unchanged": 0,
                           "only_a": [], "only_b": [], "unscored": [], "chance": 0}
    figs = _has_figures(a) and _has_figures(b)
    out["figures_compared"] = figs
    for key in [t.key for t in a if t.key in ib]:
        ta, tb = ia[key], ib[key]
        x, y = ta.tally, tb.tally
        row = {"name": tb.name, "a": ta, "b": tb, "a_words": x.words(), "b_words": y.words(),
               "chance": False}
        sure = _sure_change(x, y)
        if sure:        # however the calls that were not scored would have gone
            row["chance"] = _could_be_chance(x, y, deterministic)
            out["chance"] += row["chance"]
            out["failing" if sure < 0 else "passing"].append(row)
        elif x.unscored or y.unscored or x.rate is None or y.rate is None:
            out["unscored"].append(row)
        elif y.rate != x.rate:
            row["chance"] = _could_be_chance(x, y, deterministic)
            out["chance"] += row["chance"]
            out["failing" if y.rate < x.rate else "passing"].append(row)
        elif figs:
            diffs = []
            for name, label in FIGURES:
                fa, fb = ta.figure(name), tb.figure(name)
                if fa is None and fb is None:
                    continue
                if fa is None or fb is None or round(fa, 2) != round(fb, 2):
                    diffs.append({"label": label, "a": _show(fa), "b": _show(fb)})
            if diffs:
                out["changed"].append(dict(row, figures=diffs))
            else:
                out["unchanged"] += 1
        else:
            out["unchanged"] += 1
    out["only_a"] = [t for t in a if t.key not in ib]
    out["only_b"] = [t for t in b if t.key not in ia]
    out["too_few"] = bool(out["chance"])
    out["matched"] = sum(1 for t in a if t.key in ib)
    return out


def differences(ra: m.TestRun, rb: m.TestRun, ta: Sequence[TestResult],
                tb: Sequence[TestResult], infos: Dict[str, RunInfo],
                sims: Dict[str, m.SimRun],
                extras: Optional[Dict[str, Dict[str, Any]]] = None) -> List[str]:
    """Plain statements of how the two runs differ besides their results."""
    out: List[str] = []
    if ra.agent_stack != rb.agent_stack:
        out.append(f"One run is from {run_source(ra)} and the other from {run_source(rb)}.")
    if ra.agent_stack != testset.RUN_STACK and (ra.agent_stack, ra.agent_id) != (
            rb.agent_stack, rb.agent_id):
        out.append(f"The agent version differs: {ra.agent_id or 'none named'} and "
                   f"{rb.agent_id or 'none named'}.")
    ga, gb = (infos.get(r.id) for r in (ra, rb))
    na = ga.group_name if ga else None
    nb = gb.group_name if gb else None
    if na != nb:
        out.append(f"The runs cover different tests: {na or 'the whole set'} and "
                   f"{nb or 'the whole set'}.")
    sa, sb = sims.get(ra.id), sims.get(rb.id)
    if sa and sb:
        da, db_ = (sa.config or {}).get("max_duration_s"), (sb.config or {}).get("max_duration_s")
        if da != db_:
            out.append(f"The longest call allowed differs: {da} s and {db_} s.")
        if (sa.target or {}).get("label") != (sb.target or {}).get("label"):
            out.append("The runs called different targets.")
    counts_a = {t.key: t.tally.total for t in ta}
    counts_b = {t.key: t.tally.total for t in tb}
    ma, mb = max(counts_a.values(), default=0), max(counts_b.values(), default=0)
    if len(set(counts_a.values())) > 1 or len(set(counts_b.values())) > 1:
        changed = [f"{t.name} ({counts_a[t.key]} and {counts_b[t.key]})" for t in tb
                   if t.key in counts_a and counts_a[t.key] != counts_b[t.key]]
        if changed:
            out.append("The number of repeats differs: " + ", ".join(changed) + ".")
    elif ma != mb:
        out.append(f"The number of repeats differs: {ma} and {mb}.")
    for letter, sim in (("A", sa), ("B", sb)):
        if sim is not None and sim.status != "done":
            out.append(f"Run {letter} is not finished ({sim.status}). Calls still waiting "
                       "count as not scored.")
    if run_kind(ra) == "set" and max(ma, mb) > 1:
        out.append("Repeats of a test-set run re-check the same stored contract, "
                   "so they give the same result each time.")
    ex = extras or {}
    for letter, r in (("A", ra), ("B", rb)):
        n = (ex.get(r.id) or {}).get("skipped", 0)
        if n:
            out.append(f"Run {letter} could not measure {n} recording{'s' * (n != 1)}.")
    xa, xb = ((ex.get(r.id) or {}).get("gates", {}) for r in (ra, rb))
    for name in xa:
        if name in xb and xa[name] != xb[name]:
            out.append(f"Gate {name} {'passed' if xa[name] else 'failed'} in run A and "
                       f"{'passed' if xb[name] else 'failed'} in run B.")
    return out


# ---------------------------------------------------------------------- groups

def groups(db: DbSession, project_id: str) -> List[TestSetGroup]:
    return list(db.scalars(select(TestSetGroup).where(TestSetGroup.project_id == project_id)
                           .order_by(TestSetGroup.name)))


def get_group(db: DbSession, project_id: str, gid: str) -> Optional[TestSetGroup]:
    g = db.get(TestSetGroup, gid) if gid else None
    return g if g is not None and g.project_id == project_id else None


def group_of_items(db: DbSession, project_id: str) -> Dict[str, str]:
    """test-set item id -> group id, for the project's tests."""
    return {iid: gid for iid, gid in db.execute(
        select(TestSetGroupItem.item_id, TestSetGroupItem.group_id)
        .join(TestSetGroup, TestSetGroup.id == TestSetGroupItem.group_id)
        .where(TestSetGroup.project_id == project_id))}


def group_item_ids(db: DbSession, group: TestSetGroup) -> List[str]:
    return list(db.scalars(select(TestSetGroupItem.item_id)
                           .where(TestSetGroupItem.group_id == group.id)))


def group_sizes(db: DbSession, project_id: str) -> Dict[str, int]:
    sizes: Dict[str, int] = {}
    live = {it.id for it in db.scalars(select(m.TestSetItem).where(
        m.TestSetItem.project_id == project_id))}
    for iid, gid in group_of_items(db, project_id).items():
        if iid in live:
            sizes[gid] = sizes.get(gid, 0) + 1
    return sizes


class RepeatError(ValueError):
    """Why a repeat count or group cannot be used, in words."""


def parse_repeat(raw: Any, *, blank_ok: bool = False) -> Optional[int]:
    text = str(raw if raw is not None else "").strip()
    if not text and blank_ok:
        return None
    try:
        n = int(text or "1")
    except ValueError:
        raise RepeatError(f"Repeats is a whole number from 1 to {MAX_REPEATS}.") from None
    if not 1 <= n <= MAX_REPEATS:
        raise RepeatError(f"Repeats is a whole number from 1 to {MAX_REPEATS}.")
    return n


def plan(db: DbSession, project_id: str, repeats: int, group_id: str = "") -> Dict[str, Any]:
    """What a test-set run would do: the tests it covers and the total of checks.
    Raises :class:`RepeatError` over the limit or for a group that is gone."""
    group = None
    if group_id:
        group = get_group(db, project_id, group_id)
        if group is None:
            raise RepeatError("That group no longer exists.")
    rows = testset.items(db, project_id)
    if group is not None:
        ids = set(group_item_ids(db, group))
        rows = [it for it in rows if it.id in ids]
    if not rows:
        raise RepeatError("There are no tests to run." if group is None
                          else f"The group {group.name} has no tests.")
    total = len(rows) * repeats
    if total > MAX_CHECKS:
        raise RepeatError(f"That is {total} checks; a run holds at most {MAX_CHECKS}. "
                          "Use fewer repeats or a group.")
    return {"tests": len(rows), "repeats": repeats, "total": total, "group": group}


def job_options(db: DbSession, project_id: str, payload: Any) -> Tuple[int, Optional[TestSetGroup]]:
    """The repeats and group a queued test-set job asked for (defaults: one pass
    over the whole set). A group deleted since is an error, never a wider run."""
    p = payload if isinstance(payload, dict) else {}
    n = parse_repeat(p.get("repeats") or 1)
    gid = str(p.get("group") or "")
    group = get_group(db, project_id, gid) if gid else None
    if gid and group is None:
        raise RepeatError("The group for this run was deleted before it started.")
    return n or 1, group


def record_info(db: DbSession, run: m.TestRun, *, repeats: int,
                group: Optional[TestSetGroup]) -> None:
    db.add(RunInfo(test_run_pk=run.id, project_id=run.project_id, repeats=repeats,
                   group_name=group.name if group is not None else None))


def infos_for(db: DbSession, run_pks: Sequence[str]) -> Dict[str, RunInfo]:
    if not run_pks:
        return {}
    return {r.test_run_pk: r for r in db.scalars(
        select(RunInfo).where(RunInfo.test_run_pk.in_(list(run_pks))))}


# ------------------------------------------------------------------ listings

def set_runs(db: DbSession, project_id: str, limit: int = 20, *, settings=Settings) -> List[Dict[str, Any]]:
    """The test set's runs for its page: the app's own and the CI-reported ones
    (marked), newest first, each with its tally."""
    runs = list(db.scalars(select(m.TestRun).where(
        m.TestRun.project_id == project_id,
        m.TestRun.agent_stack.in_((testset.RUN_STACK, testset.CI_STACK)))
        .order_by(m.TestRun.started_at.desc(), m.TestRun.id.desc()).limit(limit)))
    infos = infos_for(db, [r.id for r in runs])
    rows = []
    for r in runs:
        info = infos.get(r.id)
        rows.append({"run": r, "source": run_source(r), "ci": r.agent_stack == testset.CI_STACK,
                     "summary": summary(tests_of_run(db, r, settings=settings)),
                     "group": info.group_name if info else None})
    return rows


def pick_runs(db: DbSession, project_id: str) -> List[m.TestRun]:
    return list(db.scalars(select(m.TestRun).where(m.TestRun.project_id == project_id)
                           .order_by(m.TestRun.started_at.desc(), m.TestRun.id.desc())
                           .limit(PICK_RUNS)))


def run_label(r: m.TestRun) -> str:
    """Source, date to the second and the run's own id's end, so runs of one
    minute read differently."""
    return f"{run_source(r)} {r.started_at:%m-%d %H:%M:%S} {r.run_id[-8:]}"


# ---------------------------------------------------------------------- routes

def _writer(ctx: ProjectCtx = Depends(project_ctx)) -> ProjectCtx:
    if not ctx.can_run:
        raise HTTPException(403, "a viewer can read this project but not change it")
    return ctx


def _base(request, ctx, user, db, **extra):
    return dict(user=user, ctx=ctx, project=ctx.project, org=ctx.org, section="tests",
                projects=user_projects(db, user), **extra)


@router.get("/p/{pid}/testset/repeat")
def repeat_review(request: Request, repeats: str = "1", group: str = "",
                  ctx: ProjectCtx = Depends(_writer), user=Depends(require_user),
                  db: DbSession = Depends(get_db)):
    """The total of a test-set run, before it starts."""
    return _review(request, ctx, user, db, repeats, group)


def _review(request, ctx, user, db, repeats, group, status=200, error=None):
    p, err = None, error
    try:
        n = parse_repeat(repeats)
        p = plan(db, ctx.project.id, n or 1, group)
    except RepeatError as exc:
        err, status = str(exc), 400
    return render(request, "repeat_review.html", status, **_base(
        request, ctx, user, db, plan=p, error=err, repeats=repeats, group_id=group))


@router.post("/p/{pid}/testset/repeat", dependencies=[Depends(csrf_guard)])
def repeat_start(request: Request, repeats: str = Form("1"), group: str = Form(""),
                 confirm: str = Form(""), ctx: ProjectCtx = Depends(_writer),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    """Review the total, then start a test-set run that repeats every test."""
    try:
        n = parse_repeat(repeats)
        p = plan(db, ctx.project.id, n or 1, group)
    except RepeatError as exc:
        return _review(request, ctx, user, db, repeats, group, 400, str(exc))
    if not confirm:
        return redirect(f"/p/{ctx.project.id}/testset/repeat?"
                        + urlencode({"repeats": p["repeats"], "group": group}))
    try:
        job, created = jobs.start(db, ctx.project.id, user.id, jobs.TESTSET,
                                  {"repeats": p["repeats"], "group": group})
    except jobs.RateLimited as exc:
        return redirect(f"/p/{ctx.project.id}/testset?" + urlencode({"notice": exc.message}))
    if created:
        jobs.submit(request.app.state, job.id)
    extra = "" if created else "&already=1"
    return redirect(f"/p/{ctx.project.id}/testset?job={job.id}{extra}")


def _groups_page(request, ctx, user, db, status=200, error=None, notice=None):
    rows = testset.items(db, ctx.project.id)
    return render(request, "testset_groups.html", status, **_base(
        request, ctx, user, db, items=rows, groups=groups(db, ctx.project.id),
        sizes=group_sizes(db, ctx.project.id), member=group_of_items(db, ctx.project.id),
        can_write=ctx.can_run, error=error, notice=notice, max_name=MAX_GROUP_NAME))


@router.get("/p/{pid}/testset/groups")
def groups_page(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _groups_page(request, ctx, user, db, notice=request.query_params.get("notice"))


@router.post("/p/{pid}/testset/groups", dependencies=[Depends(csrf_guard)])
def group_create(request: Request, name: str = Form(""), ctx: ProjectCtx = Depends(_writer),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    name = re.sub(r"\s+", " ", name).strip()
    if not name or len(name) > MAX_GROUP_NAME:
        return _groups_page(request, ctx, user, db, 400,
                            f"A group name is 1 to {MAX_GROUP_NAME} characters.")
    if len(groups(db, ctx.project.id)) >= MAX_GROUPS:
        return _groups_page(request, ctx, user, db, 400,
                            f"A project holds at most {MAX_GROUPS} groups.")
    try:
        db.add(TestSetGroup(project_id=ctx.project.id, name=name))
        db.commit()
    except IntegrityError:
        db.rollback()
        return _groups_page(request, ctx, user, db, 400, f"A group named {name} exists.")
    return redirect(f"/p/{ctx.project.id}/testset/groups?notice=created")


@router.post("/p/{pid}/testset/groups/assign", dependencies=[Depends(csrf_guard)])
async def group_assign(request: Request, ctx: ProjectCtx = Depends(_writer),
                       user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    valid = {g.id for g in groups(db, ctx.project.id)}
    live = {it.id for it in testset.items(db, ctx.project.id)}
    for iid in live:
        if f"group-{iid}" not in form:      # a field not sent is left as it was
            continue
        want = str(form.get(f"group-{iid}") or "")
        row = db.get(TestSetGroupItem, iid)
        if want in valid:
            if row is None:
                db.add(TestSetGroupItem(item_id=iid, group_id=want))
            else:
                row.group_id = want
        elif row is not None and not want:
            db.delete(row)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/testset/groups?notice=saved")


@router.post("/p/{pid}/testset/groups/{gid}/delete", dependencies=[Depends(csrf_guard)])
def group_delete(gid: str, ctx: ProjectCtx = Depends(_writer), db: DbSession = Depends(get_db)):
    g = get_group(db, ctx.project.id, gid)
    if g is None:
        raise HTTPException(404, "not found")
    from sqlalchemy import delete
    db.execute(delete(TestSetGroupItem).where(TestSetGroupItem.group_id == g.id))
    db.delete(g)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/testset/groups?notice=deleted")


def _run_of(db: DbSession, pid: str, pk: str) -> Optional[m.TestRun]:
    r = db.get(m.TestRun, pk) if pk else None
    return r if r is not None and r.project_id == pid else None


@router.get("/p/{pid}/compare")
def compare_page(request: Request, a: str = "", b: str = "",
                 ctx: ProjectCtx = Depends(project_ctx), user=Depends(require_user),
                 db: DbSession = Depends(get_db)):
    """Two runs side by side. The address names both runs, so it can be shared
    with anyone who can open the project."""
    picks = pick_runs(db, ctx.project.id)
    base = _base(request, ctx, user, db, picks=picks, run_label=run_label, a=a, b=b)
    if not a and not b:
        return render(request, "compare.html", **base, result=None, error=None)
    ra, rb = _run_of(db, ctx.project.id, a), _run_of(db, ctx.project.id, b)
    if ra is None or rb is None:
        return render(request, "compare.html", 404, **base, result=None,
                      error="One of the runs was not found. It may have been deleted.")
    if ra.id == rb.id:
        return render(request, "compare.html", 400, **base, result=None,
                      error="Pick two different runs.")
    if run_kind(ra) != run_kind(rb):
        return render(request, "compare.html", 400, **base, result=None,
                      error="These runs are not of the same test set: one is a run of the "
                            "test set, the other a run of scenarios.")
    settings = request.app.state.settings
    bounds.check_rows(db, select(m.TestCaseRow.id).where(m.TestCaseRow.test_run_pk.in_([ra.id, rb.id])),
                      settings.max_scan_rows, "too many cases to compare")
    ta, tb = (tests_of_run(db, r, settings=settings) for r in (ra, rb))
    infos = infos_for(db, [ra.id, rb.id])
    sims = {s.test_run_pk: s for s in db.scalars(
        select(m.SimRun).where(m.SimRun.test_run_pk.in_([ra.id, rb.id])))}
    result = compare(ta, tb, deterministic=run_kind(ra) == "set")
    extras = {r.id: ci_extras(db, r) for r in (ra, rb)}
    notes = differences(ra, rb, ta, tb, infos, sims, extras)
    bare = [letter for letter, t in (("A", ta), ("B", tb)) if t and not _has_figures(t)]
    if bare:
        notes.append((f"Run {bare[0]} stored no figures" if len(bare) == 1 else
                      "Neither run stored figures") + ", so figures are not compared.")
    result.update(ra=ra, rb=rb, sa=summary(ta), sb=summary(tb), notes=notes,
                  address=f"/p/{ctx.project.id}/compare?a={ra.id}&b={rb.id}")
    return render(request, "compare.html", **base, result=result, error=None)
