#!/usr/bin/env python3
"""mutcheck in `make ready`: do the tests on this commit catch a broken guard in the lines it changed?

`make ready` proves the tests pass, not that they are strong: tests that pass on broken code stamp
green. After the tests pass, this runs `mutcheck`, a mutation tester installed outside this repo
(deterministic, zero model calls), on the HEAD commit's changed lines and sorts every surviving mutant:

  guard (rule)   the file is a guard file: its whole file name is in GUARD_FILES below (an explicit list,
                 not a substring match). The rule decides.
  advisory       every other survivor: printed and logged, never blocks.

The judge (a local model server) is NOT part of the decision: it measured weak on this classification,
so the rule floor carries it. Its P(the changed line is part of a check that blocks,
refuses, raises or protects) is only logged as a shadow note (judge_note: guard-like / below-cut / unjudged,
plus judge_p) for the two weeks of review. Any exception from the judge is caught and counts as unjudged.

Mode (HOTATO_MUTCHECK_MODE):
  shadow (default, the first two weeks) -- prints the survivors, writes one summary line into the
         stamp (after the sha, so a reader of its first word sees no change) and appends one JSONL record
         per survivor to the shadow log next to the current behaviour ("stamp written, not blocked").
         Exit is always 0.
  live   -- `make ready` refuses to stamp only when a survivor sits in a guard file (the rule floor).
         The judge can neither cause nor lift a block.

Shadow note cut: THRESHOLD = 0.8 on the judge's P(guard), question mutcheck_guard_v2. Measured 9 Dec 2026 on
41 labelled seeded mutants of hotato's own gate code (tests/data/mutcheck_cases.json): at 0.8, 11 of 11
flagged are guards, 11 of 16 guards found, accuracy 0.88. THESE FIGURES ARE IN-SAMPLE: the v2 class examples
were written from the same cases' labels. On a held-out set of 24 fresh mutants (verified independently) the
same wording gives accuracy 0.67 and recall 0.43 at 0.8, which is why the judge does not decide here.
Weak class: a mutant of a `return <verdict>` line (the redaction result, the gate's exit code) scores
low in both wordings; the rule floor carries it.

Failure modes (all open: this is a quality gate, not an outward or irreversible step):
  mutcheck missing, timed out, load too high, or errored -> "mutcheck: not run (<why>)" in the stamp,
  ready is not blocked. The judge down or raising -> survivors are noted "unjudged", nothing else changes.

Override (logged): HOTATO_MUTCHECK_OVERRIDE="<reason>" lets a live-mode stamp through despite
guard-file survivors; the reason goes into the stamp line and every shadow record. MUTCHECK=0 skips
the run entirely and writes "mutcheck: skipped (MUTCHECK=0)" into the stamp.

Environment: MUTCHECK_BIN (default: ~/Projects/*/bin/mutcheck), MUTCHECK_MAX (20),
MUTCHECK_BUDGET_S (3600), MUTCHECK_LOG (default $XDG_STATE_HOME/hotato/mutcheck-ready-shadow.jsonl),
DECIDE_URL / DECIDE_TOKEN(_FILE) for the judge. Where ~/bin/bg-run and ~/bin/bg-wait exist the run goes
through them (--hw cpu --budget 1h, queue label MUTCHECK_LANE, default hotato); elsewhere (CI) it runs
directly under the same budget.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

# The rule floor: a survivor in one of these files is a guard survivor without asking anyone.
# Whole file names from an explicit list, never a substring (a substring rule caught aggregate.py and
# investigate.py through "gate"). A new guard file is added here by name.
GUARD_FILES = ("check_dist_no_leak.py", "private_banlist.py", "truth_check.py", "redact.py", "scangate.py",
               "gate.py", "emailauth.py")
GUARD_PATH = re.compile(r"(^|/)(" + "|".join(re.escape(n) for n in GUARD_FILES) + r")$")
# The cut on the judge's P(guard): chosen on the calibration fixture (see module docstring and the fixture).
THRESHOLD = 0.8
QUESTION_NAME = "mutcheck_guard_v2"

_ASK = ("A mutation test changed one line of this Python code and every test still passed. Is the changed line "
        "part of a check that blocks, refuses, raises an error, fails a run, exits non-zero, or protects data "
        "(redaction, leak scan, path safety, input validation), so that the surviving mutant means a guard "
        "can silently stop working?")
QUESTIONS = {
    "mutcheck_guard_v1": {"type": "noul", "instructions": _ASK},
    "mutcheck_guard_v2": {"type": "noul", "instructions": _ASK, "criteria": {
        "true": "yes for: a condition that appends a FORBIDDEN/leak finding, raises on bad input, returns an "
                "error exit code, returns the verdict of a scan or a gate's pass/fail code, decides whether data "
                "is redacted, or rejects an unsafe path or a mismatched record",
        "false": "no for: argument plumbing, retry or timeout policy, caching or engine selection, config "
                 "defaults, sorting, display or wording of output, trimming text, choosing which input to "
                 "read, compatibility routing, and the `if __name__ == \"__main__\"` dispatch"}},
}

TEST_PATH = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$|conftest\.py$)")


def sh(cmd, cwd=None, timeout=60):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def state_for(s: dict) -> str:
    """The text the judge judges for one survivor (also used by the calibration replay)."""
    text = (f"file: {s['file']}\nfunction: {s.get('func', '?')}\nmutation ({s['kind']}): "
            f"{s['original']}  ->  {s['mutant']}")
    if s.get("context"):
        text += "\ncode around the line:\n" + s["context"]
    return text


def context_for(repo: Path, rev: str, path: str, line: int) -> str:
    rc, out, _ = sh(["git", "-C", str(repo), "show", f"{rev}:{path}"])
    if rc:
        return ""
    src = out.splitlines()
    return "\n".join(f"{i + 1}: {src[i]}" for i in range(max(0, line - 3), min(len(src), line + 2)))


def ask_judge(states: list[str], question: str = QUESTION_NAME, timeout: float = 120.0) -> list[float] | None:
    """P(guard) per state from the judge in one batch request at batch priority; None when the judge is down."""
    if not states:
        return []
    url = os.environ.get("DECIDE_URL", "http://127.0.0.1:8102").rstrip("/") + "/v1/systemone/batch"
    token = os.environ.get("DECIDE_TOKEN")
    if not token:
        try:
            token = Path(os.path.expanduser(os.environ.get("DECIDE_TOKEN_FILE", "~/.decide-local/token"))
                         ).read_text().strip()
        except OSError:
            token = None
    body = {"model": "decide-local-1", "questions": {"guard": QUESTIONS[question]}, "states": states}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "X-Decide-Client": "hotato/make-ready-mutcheck",
        "X-Decide-Priority": "batch"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            res = json.loads(r.read())
        items = res if isinstance(res, list) else (res.get("results") or res.get("items") or [])
        return [float(i["answers"]["guard"]["noul"]) for i in items]
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
        return None


def classify(survivors: list[dict], judge=ask_judge) -> list[dict]:
    """Rule floor first; the judge only for survivors the rule does not settle."""
    out = [dict(s, rule="guard-file" if GUARD_PATH.search(s["file"]) else "none") for s in survivors]
    # one batch for every survivor; on a guard file the answer is only logged (the rule already decided)
    try:
        ps = judge([state_for(r) for r in out]) if out else []
    except Exception:  # noqa: BLE001 - any judge failure means unjudged, never a crash or a block
        ps = None
    for i, r in enumerate(out):
        p = None if ps is None or i >= len(ps) else ps[i]
        r["judge_p"] = p
        if r["rule"] == "guard-file":
            r["cls"] = "guard (rule)"
        else:
            r["cls"] = "advisory"      # the decision never rests on the judge (it is weak here)
        # Shadow note only: what the judge thought, for the two weeks of review. Never read by a gate.
        r["judge_note"] = "unjudged" if p is None else ("guard-like" if p >= THRESHOLD else "below-cut")
    return out


def changed(repo: Path, rev: str) -> tuple[list[str], list[str]]:
    _, out, _ = sh(["git", "-C", str(repo), "diff", "--name-only", "--diff-filter=AM", f"{rev}^1", rev, "--", "*.py"])
    names = out.split()
    src = [n for n in names if not TEST_PATH.search(n)]
    tests = [n for n in names if TEST_PATH.search(n) and Path(n).name.startswith("test_")]
    for n in src:  # tests/test_<module>.py for each changed module, when it exists
        t = f"tests/test_{Path(n).stem}.py"
        if t not in tests and (repo / t).exists():
            tests.append(t)
    return src, tests


def find_mutcheck() -> str:
    """MUTCHECK_BIN, else the first ~/Projects/*/bin/mutcheck, else "" (not installed here)."""
    named = os.environ.get("MUTCHECK_BIN")
    if named is not None:
        return os.path.expanduser(named)
    return next(iter(sorted(glob.glob(os.path.expanduser("~/Projects/*/bin/mutcheck")))), "")


def run_mutcheck(repo: Path, rev: str, tests: list[str], py: str, budget: int) -> tuple[dict | None, str]:
    mut = find_mutcheck()
    if not os.access(mut, os.X_OK):
        return None, "mutcheck not found"
    jdir = Path(tempfile.mkdtemp(prefix="mutcheck-ready-"))
    jout = jdir / "verdict.json"
    cmd = [mut, "--repo", str(repo), "--rev", rev, "--tests", *tests, "--python", py,
           "--max", os.environ.get("MUTCHECK_MAX", "20"), "--json-out", str(jout)]
    bgrun, bgwait = (os.path.expanduser("~/bin/bg-run"), os.path.expanduser("~/bin/bg-wait"))
    try:
        if os.access(bgrun, os.X_OK) and os.access(bgwait, os.X_OK) and os.environ.get("MUTCHECK_BG", "1") != "0":
            name = f"mutcheck-ready-{rev[:8]}-{os.getpid()}"
            rc, out, err = sh([bgrun, "--lane", os.environ.get("MUTCHECK_LANE", "hotato"), "--name", name,
                               "--budget", "1h", "--hw", "cpu", "--cwd", str(repo), "--", *cmd], timeout=120)
            unit = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else ""
            if not unit:
                return None, f"bg-run refused ({(err or out).strip()[:120]})"
            sh([bgwait, "unit", unit], timeout=budget)
        else:
            sh(cmd, cwd=str(repo), timeout=budget)
    except subprocess.TimeoutExpired:
        return None, f"timed out after {budget}s"
    try:
        return json.loads(jout.read_text()), ""
    except (OSError, ValueError):
        return None, "mutcheck wrote no verdict (load, refusal or crash)"
    finally:
        shutil.rmtree(jdir, ignore_errors=True)


def log_records(path: Path, records: list[dict]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            for r in records:
                fh.write(json.dumps(r) + "\n")
    except OSError:
        pass


def main(argv=None, verdict=None, judge=ask_judge) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--rev", default="HEAD")
    ap.add_argument("--out", help="file the one-line summary is written to (make ready appends it to the stamp)")
    ap.add_argument("--python", default=sys.executable)
    args = ap.parse_args(argv)
    mode = os.environ.get("HOTATO_MUTCHECK_MODE", "shadow")
    override = os.environ.get("HOTATO_MUTCHECK_OVERRIDE", "").strip()
    state = Path(os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")))
    logp = Path(os.environ.get("MUTCHECK_LOG", state / "hotato" / "mutcheck-ready-shadow.jsonl"))
    repo = Path(sh(["git", "rev-parse", "--show-toplevel"])[1].strip() or ".").resolve()
    sha = sh(["git", "-C", str(repo), "rev-parse", args.rev])[1].strip()

    def done(line: str, code: int = 0) -> int:
        print(line)
        if args.out:
            try:
                Path(args.out).write_text(line + "\n")
            except OSError:
                pass
        return code

    try:
        if os.environ.get("MUTCHECK", "1") == "0":
            log_records(logp, [{"ts": now(), "sha": sha, "event": "skipped", "by": "MUTCHECK=0"}])
            return done("mutcheck: skipped (MUTCHECK=0)")
        if verdict is None:
            src, tests = changed(repo, sha)
            if not src:
                return done("mutcheck: nothing to mutate (no non-test Python file changed)")
            if not tests:
                log_records(logp, [{"ts": now(), "sha": sha, "event": "not-run", "why": "no test", "files": src}])
                return done(f"mutcheck: not run (no changed or matching test for {len(src)} changed file(s))")
            verdict, why = run_mutcheck(repo, sha, tests, os.path.abspath(args.python),
                                        int(os.environ.get("MUTCHECK_BUDGET_S", "3600")))
            if verdict is None:
                log_records(logp, [{"ts": now(), "sha": sha, "event": "not-run", "why": why}])
                return done(f"mutcheck: not run ({why})")
        if verdict.get("exit") == 2:
            why = "; ".join(verdict.get("evidence") or [])[:160]
            log_records(logp, [{"ts": now(), "sha": sha, "event": "not-run", "why": why}])
            return done(f"mutcheck: not run ({why})")
        surv = verdict.get("survived") or []
        for s in surv:
            s.setdefault("context", context_for(repo, sha, s["file"], int(s["line"])))
        rows = classify(surv, judge=judge)
        guard = [r for r in rows if r["cls"] == "guard (rule)"]
        would_block = bool(guard) and not override
        blocks = mode == "live" and would_block
        current = ("stamp refused (live, guard-file survivor)" if blocks
                   else "stamp written, ready not blocked" + (" (shadow)" if mode != "live" else ""))
        log_records(logp, [{
            "ts": now(), "sha": sha, "event": "survivor", "mode": mode, "file": r["file"], "line": r["line"],
            "kind": r["kind"], "original": r["original"], "mutant": r["mutant"], "rule": r["rule"],
            "judge_question": QUESTION_NAME, "judge_p": r["judge_p"], "threshold": THRESHOLD,
            "judge_answer": None if r["judge_p"] is None else r["judge_p"] >= THRESHOLD, "judge_note": r["judge_note"],
            "cls": r["cls"],
            "would_block_live": r["cls"] == "guard (rule)" and not override, "current_behaviour": current,
            "override": override or None} for r in rows] or [{
            "ts": now(), "sha": sha, "event": "clean", "mode": mode, "tested": verdict.get("tested"),
            "killed": verdict.get("killed"), "coverage": verdict.get("coverage")}])
        for r in rows:
            p = "-" if r["judge_p"] is None else f"{r['judge_p']:.2f}"
            print(f"  survived [{r['cls']}, judge note {r['judge_note']} {p}] {Path(r['file']).name}:{r['line']} {r['kind']}: "
                  f"{r['original'][:50]} -> {r['mutant'][:50]}")
        counts = {c: sum(r["cls"] == c for r in rows) for c in ("guard (rule)", "advisory")}
        line = (f"mutcheck: {verdict.get('tested', 0)} tested, {verdict.get('killed', 0)} killed, {len(rows)} survived"
                + (" (" + ", ".join(f"{v} {k}" for k, v in counts.items() if v) + ")" if rows else "")
                + f"; coverage {verdict.get('coverage', '?')}; mode {mode}"
                + (f"; override: {override}" if override and guard else ""))
        if blocks:
            return done(line + "; NOT STAMPED: add a test that kills the guard-file survivors, or set "
                        "HOTATO_MUTCHECK_OVERRIDE=<reason>", 1)
        return done(line)
    except Exception as e:  # noqa: BLE001 - fail open: a quality gate never blocks on its own crash
        log_records(logp, [{"ts": now(), "sha": sha, "event": "not-run", "why": f"{type(e).__name__}: {e}"[:200]}])
        return done(f"mutcheck: not run ({type(e).__name__})")


if __name__ == "__main__":
    sys.exit(main())
