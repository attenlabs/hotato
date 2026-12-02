"""hotato-bench (jobs/bench.py): kill switches, the day cap, shadow storage, live publishing."""
import json
import os
import types

import common

import bench


def _fake_runner(worst=0.5):
    def run_bench(results_dir, work_dir, venv_root, repeats, stacks):
        latest = {"date": "2026-12-02", "cost": {"usd": 0.9},
                  "stacks": [{"id": "pipecat", "version": "1.0"}, {"id": "livekit-agents", "version": "2.0"}]}
        for name in ("2026-12-02.json", "latest.json"):
            with open(os.path.join(results_dir, name), "w") as fh:
                json.dump(latest, fh)
        with open(os.path.join(results_dir, "history.json"), "w") as fh:
            json.dump({"rows": [1]}, fh)
    return types.SimpleNamespace(STACKS={"a": 1, "b": 2}, worst_case_usd=lambda n, r: worst), run_bench


def _setup(monkeypatch, tmp_path, worst=0.5, mode="1"):
    monkeypatch.setenv("DRY_RUN", mode)
    monkeypatch.setattr(bench, "now", lambda: common.dt.datetime(2026, 12, 2, 7, 20, tzinfo=common.dt.timezone.utc))
    rb, run = _fake_runner(worst)
    monkeypatch.setattr(bench, "run_bench", run)
    return common.Store(local_dir=str(tmp_path)), rb


def test_shadow_run_stores_results_in_the_bucket(monkeypatch, tmp_path):
    store, rb = _setup(monkeypatch, tmp_path)
    rec = {}
    out = bench.job(store, rec, runner=rb)
    assert out["mode"] == "shadow"
    assert out["stacks"] == {"pipecat": "1.0", "livekit-agents": "2.0"}
    assert sorted(os.listdir(tmp_path / "bench" / "shadow")) == ["2026-12-02.json", "history.json", "latest.json"]
    assert rec["debit_usd"] == 0.5


def test_bench_kill_switch_skips(monkeypatch, tmp_path):
    store, rb = _setup(monkeypatch, tmp_path)
    store.put_bytes(bench.KILL_BENCH, b"stop")
    out = bench.job(store, {}, runner=rb)
    assert "skipped" in out
    assert not (tmp_path / "bench").exists()


def test_day_cap_refuses_a_second_expensive_run(monkeypatch, tmp_path):
    store, rb = _setup(monkeypatch, tmp_path, worst=1.5)
    assert "skipped" not in bench.job(store, {}, runner=rb)
    assert "skipped" in bench.job(store, {}, runner=rb)  # 1.5 + 1.5 > 2.0


def test_global_kill_switch_through_run_job(monkeypatch, tmp_path):
    store, rb = _setup(monkeypatch, tmp_path)
    store.put_bytes(common.KILL_KEY, b"owner")
    called = []
    rc = common.run_job("bench", lambda s, r: called.append(1), store=store)
    assert rc == 0 and not called
    runs = store.list_keys("runs/bench/")
    assert runs and json.loads(store.get_bytes(runs[0]))["status"] == "killed"


def test_live_publishes_to_the_results_branch(monkeypatch, tmp_path):
    store, rb = _setup(monkeypatch, tmp_path, mode="0")
    calls = []

    def fake_gh(path, token=None, method="GET", payload=None):
        calls.append((method, path))
        if method == "GET" and "/git/ref/heads/" in path:
            raise common.urllib.error.HTTPError(path, 404, "nf", {}, None)
        if method == "GET" and "/contents/" in path:
            raise common.urllib.error.HTTPError(path, 404, "nf", {}, None)
        return {"sha": "abc"}

    monkeypatch.setattr(bench, "gh", fake_gh)
    monkeypatch.setattr(common, "_RUN", {"mode": "live", "job": "bench"})
    out = bench.job(store, {}, runner=rb, token_fn=lambda: "t")
    assert out["mode"] == "live"
    assert out["published"]["branch_state"] == "created"
    puts = [p for m, p in calls if m == "PUT"]
    assert sorted(puts) == sorted(f"/repos/{common.repo()}/contents/bench/{n}"
                                  for n in ("2026-12-02.json", "latest.json", "history.json"))
    commit = [p for m, p in calls if m == "POST" and p.endswith("/git/commits")]
    assert commit  # orphan commit made
