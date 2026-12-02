"""Bench: the daily turn-taking benchmark (hotato-bench), LiveKit Agents and Pipecat at their defaults.

One run: debit the run's worst-case cost against the day's cap, run bench/run_bench.py with the
``google`` profile (each stack's latest release, Google Cloud STT and TTS, Gemini on Vertex AI),
then publish the three result files:

  shadow  (DRY_RUN=1, the default) the state bucket, under bench/shadow/
  live    the orphan branch ``bench-data`` of $HOTATO_REPO, under bench/ (GitHub contents API),
          read by the site from raw.githubusercontent.com. A copy also goes to bench/live/.

The global kill switch (flags/kill) and this job's own (flags/kill-bench) skip the run. A refused
debit (cap reached) skips it too. Heartbeat, run record and promotion come from common.run_job.

  BENCH_DAILY_CAP_USD   per-day spend cap for this job (default 2)
  BENCH_REPEATS         calls per scenario per stack (default 5)
  BENCH_STACKS          comma-separated stack ids (default: every stack run_bench.py knows)
  BENCH_DATA_BRANCH     the results branch (default bench-data)
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import urllib.error

from common import alert, debit, dry_run, env_float, gh, main_guard, now, repo

JOB = "bench"
KILL_BENCH = "flags/kill-bench"
FILES = ("latest.json", "history.json")  # plus <date>.json
APP_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RUNNER = os.path.join(APP_ROOT, "bench", "run_bench.py")


def _runner():
    sys.path.insert(0, os.path.dirname(RUNNER))
    import run_bench  # noqa: E402 - lives in bench/, outside the jobs path
    return run_bench


def branch():
    return os.environ.get("BENCH_DATA_BRANCH", "bench-data")


# ---- GitHub: the results branch ------------------------------------------------------

def _get_file(path, token):
    try:
        return gh(f"/repos/{repo()}/contents/{path}?ref={branch()}", token)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def ensure_branch(token):
    """Create the orphan results branch (one commit, a README) when it does not exist."""
    try:
        gh(f"/repos/{repo()}/git/ref/heads/{branch()}", token)
        return "exists"
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    readme = ("# hotato bench data\n\nDaily turn-taking benchmark results, written by the hotato-bench job. "
              "Schemas: bench/schema/ on main.\n")
    tree = gh(f"/repos/{repo()}/git/trees", token, "POST",
              {"tree": [{"path": "README.md", "mode": "100644", "type": "blob", "content": readme}]})
    commit = gh(f"/repos/{repo()}/git/commits", token, "POST",
                {"message": "Start the bench results branch", "tree": tree["sha"], "parents": []})
    gh(f"/repos/{repo()}/git/refs", token, "POST",
       {"ref": f"refs/heads/{branch()}", "sha": commit["sha"]})
    return "created"


def put_file(path, data, message, token):
    old = _get_file(path, token)
    body = {"message": message, "branch": branch(),
            "content": base64.b64encode(data).decode()}
    if old and old.get("sha"):
        body["sha"] = old["sha"]
    return gh(f"/repos/{repo()}/contents/{path}", token, "PUT", body)


def remote_history(token):
    got = _get_file("bench/history.json", token)
    if not got or not got.get("content"):
        return None
    return json.loads(base64.b64decode(got["content"]))


# ---- run -------------------------------------------------------------------------------

def run_bench(results_dir, work_dir, venv_root, repeats, stacks):
    cmd = [sys.executable, RUNNER, "--profile", "google", "--install", "--fresh",
           "--venv-root", venv_root, "--work-dir", work_dir, "--results-dir", results_dir,
           "--repeats", str(repeats)]
    if stacks:
        cmd += ["--stacks", stacks]
    # stdout carries one JSON summary line per stack; Cloud Logging keeps them
    subprocess.run(cmd, check=True, timeout=3300)


def publish_shadow(store, results_dir, date):
    keys = []
    for name in (f"{date}.json",) + FILES:
        with open(os.path.join(results_dir, name), "rb") as fh:
            store.put_bytes(f"bench/shadow/{name}", fh.read())
        keys.append(f"bench/shadow/{name}")
    return keys


def publish_live(store, results_dir, date, token):
    made = ensure_branch(token)
    paths = []
    for name in (f"{date}.json",) + FILES:
        with open(os.path.join(results_dir, name), "rb") as fh:
            data = fh.read()
        put_file(f"bench/{name}", data, f"Bench results {date}: {name}", token)
        store.put_bytes(f"bench/live/{name}", data)
        paths.append(f"bench/{name}")
    return {"branch": branch(), "branch_state": made, "paths": paths}


def job(store, rec, runner=None, token_fn=None):
    rb = runner or _runner()
    if store.exists(KILL_BENCH):
        alert("kill_switch", "WARNING", "bench skipped: flags/kill-bench is set", JOB)
        return {"skipped": "flags/kill-bench is set"}
    date = now().date().isoformat()
    repeats = int(env_float("BENCH_REPEATS", 5))
    stacks = os.environ.get("BENCH_STACKS", "")
    n_stacks = len([s for s in stacks.split(",") if s.strip()]) or len(rb.STACKS)
    cap = env_float("BENCH_DAILY_CAP_USD", 2.0)
    worst = rb.worst_case_usd(n_stacks, repeats)
    rec["debit_usd"] = worst
    if not debit(store, f"bench-{date}", worst, cap):
        alert("bench_cap", "WARNING", f"bench skipped: ${worst} would pass the ${cap} day cap", JOB)
        return {"skipped": f"day cap ${cap} reached"}
    live = not dry_run()
    token = None
    with tempfile.TemporaryDirectory(prefix="bench-") as tmp:
        results_dir = os.path.join(tmp, "results")
        os.makedirs(results_dir)
        # seed the history so the run appends to it
        hist = None
        if live:
            token = (token_fn or _token)()
            hist = remote_history(token)
        else:
            hist = store.get_json("bench/shadow/history.json")
        if hist:
            with open(os.path.join(results_dir, "history.json"), "w", encoding="utf-8") as fh:
                json.dump(hist, fh)
        run_bench(results_dir, os.path.join(tmp, "work"), os.path.join(tmp, "venvs"), repeats, stacks)
        with open(os.path.join(results_dir, "latest.json"), encoding="utf-8") as fh:
            latest = json.load(fh)
        out = {"date": date, "mode": "live" if live else "shadow", "cost_usd": latest["cost"]["usd"],
               "complete": latest.get("complete"), "capture_failed": latest.get("capture_failed"),
               "stacks": {s["id"]: s["version"] for s in latest["stacks"]}}
        if live:
            out["published"] = publish_live(store, results_dir, date, token)
        else:
            out["stored"] = publish_shadow(store, results_dir, date)
    return out


def _token():
    from common import get_github_token
    return get_github_token(required=True)


if __name__ == "__main__":
    main_guard(JOB, job)
