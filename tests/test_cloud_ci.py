# ruff: noqa: F811  (fixtures imported from test_cloud_callpage are used by name)
"""hotato cloud, the CI loop: the test set a GitHub Action fetches by project token, the
two sets (expected-pass and known-failing), the run it reports back, the worker's
test-set schedule and the gates. Skips cleanly without the cloud extra; no network."""

from __future__ import annotations

import datetime as dt
import io
import json
import re
import zipfile

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import testset, worker  # noqa: E402
from tests._hang import run_process  # noqa: E402
from tests.test_cloud_callpage import (  # noqa: E402,F401
    BARGE,
    PW,
    Browser,
    alice,
    app,
    call_pk,
    event,
    keep_recording,
    push,
)


def auth(b):
    return {"Authorization": f"Bearer {b.token}"}


def pin(app, alice, call_id="pin-1"):
    push(alice, event(call_id, score=0.0, incidents=[BARGE]))
    keep_recording(app, call_id)
    page = f"/p/{alice.pid}/calls/{call_pk(app, call_id)}"
    r = alice.post(f"{page}/testset", {"expect": "yield", "at_s": "1.99"}, form_page=page)
    assert r.status_code == 303, r.text


def test_a_pinned_failure_is_a_known_failure_not_a_regression(app, alice):
    pin(app, alice)
    r = alice.c.get(f"/api/v1/projects/{alice.pid}/testset", headers=auth(alice))
    assert r.status_code == 200
    man = r.json()
    (row,) = man["contracts"]
    assert row["id"] == "call-pin-1-2000ms" and row["set"] == testset.KNOWN_FAILING
    assert man["dirs"] == {"expected-pass": "contracts", "known-failing": "contracts-known-failing"}
    with app.state.sessions() as db:
        run = db.scalar(select(m.TestRun).where(m.TestRun.agent_stack == testset.RUN_STACK))
        (case,) = db.scalars(select(m.TestCaseRow).where(m.TestCaseRow.test_run_pk == run.id))
    # still a fail in the app's own run (the evidence is frozen), but marked as known
    assert case.pass_all is False and case.runs[0]["known_failure"] is True
    assert case.runs[0]["set"] == "known-failing"
    assert "known failing" in alice.page(f"/p/{alice.pid}/testset").text


def test_the_bundle_zip_follows_the_sprint_kit_layout(app, alice):
    pin(app, alice)
    z = alice.c.get(f"/api/v1/projects/{alice.pid}/testset/bundle.zip", headers=auth(alice))
    assert z.status_code == 200 and z.headers["content-type"] == "application/zip"
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert "manifest.json" in names
    assert "contracts-known-failing/call-pin-1-2000ms.hotato/contract.json" in names
    assert not [n for n in names if n.startswith("contracts/")]


def test_the_set_needs_a_token_of_this_project(app, alice):
    pin(app, alice)
    assert alice.c.get(f"/api/v1/projects/{alice.pid}/testset").status_code == 401
    assert alice.c.get("/api/v1/projects/deadbeef/testset", headers=auth(alice)).status_code == 404


REPORT = {
    "run_id": "gh-1001-1", "repo": "acme/agent", "ref": "refs/heads/main", "sha": "0123456789abcdef",
    "results": [
        {"id": "call-a-1ms", "set": "expected-pass", "outcome": "fail", "expect": "yield",
         "detail": "did not yield"},
        {"id": "call-b-2ms", "set": "known-failing", "outcome": "known-failing"}],
    "gates": [{"name": "reply time P95", "passed": False, "limit_text": "at most 1.2 s",
               "detail": "P95 1.80 s"},
              {"name": "talk-over", "passed": True}]}


def test_a_reported_run_shows_under_tests(app, alice):
    url = f"/api/v1/projects/{alice.pid}/testset/runs"
    r = alice.c.post(url, json=REPORT, headers=auth(alice))
    assert r.status_code == 201, r.text
    assert r.json()["cases"] == 4 and r.json()["passed"] == 2
    page = alice.page(f"/p/{alice.pid}/tests").text
    assert "gh-1001-1" in page
    # a re-sent run replaces itself
    assert alice.c.post(url, json=REPORT, headers=auth(alice)).status_code == 201
    with app.state.sessions() as db:
        assert len(db.scalars(select(m.TestRun).where(m.TestRun.agent_stack == "CI")).all()) == 1
        cases = db.scalars(select(m.TestCaseRow).where(m.TestCaseRow.project_id == alice.pid)).all()
    assert {c.case_id: c.pass_all for c in cases} == {
        "call-a-1ms": False, "call-b-2ms": True, "gate:reply-time-p95": False, "gate:talk-over": True}


@pytest.mark.parametrize("patch", [
    {"run_id": "bad id"}, {"results": [{"id": "x", "set": "nope", "outcome": "pass"}]},
    {"results": [{"id": "x", "set": "expected-pass", "outcome": "maybe"}]},
    {"gates": [{"passed": True}]}])
def test_a_malformed_report_is_refused(app, alice, patch):
    r = alice.c.post(f"/api/v1/projects/{alice.pid}/testset/runs", json=dict(REPORT, **patch),
                     headers=auth(alice))
    assert r.status_code == 422 and r.json()["error"] == "invalid_artifact"


def test_the_worker_queues_a_due_schedule_once(app, alice):
    pin(app, alice)
    with app.state.sessions() as db:
        before = len(db.scalars(select(m.TestRun).where(m.TestRun.agent_stack == "test set")).all())
        testset.save_config(db, alice.pid, schedule="daily", max_reply_p95_s="1.5")
        db.commit()
        cfg = testset.config(db, alice.pid)
        assert cfg.next_run_at > m.utcnow() and cfg.max_reply_p95_s == 1.5
        cfg.next_run_at = m.utcnow() - dt.timedelta(minutes=1)
        db.commit()
    out = worker.run_once(app.state, phases=("jobs",))
    assert out["ok"] and out["phases"][0]["result"].get("scheduled_testsets") == 1
    with app.state.sessions() as db:
        assert len(db.scalars(select(m.TestRun).where(m.TestRun.agent_stack == "test set")).all()) == before + 1
        assert testset.config(db, alice.pid).next_run_at > m.utcnow()
    # not due again until the next interval
    out = worker.run_once(app.state, phases=("jobs",))
    assert "scheduled_testsets" not in out["phases"][0]["result"]


def test_config_refuses_bad_values(app, alice):
    with app.state.sessions() as db:
        for kw in ({"schedule": "yearly"}, {"schedule": "off", "max_reply_p95_s": "abc"},
                   {"schedule": "off", "max_talk_over_per_min": "-1"}):
            with pytest.raises(testset.TestSetError):
                testset.save_config(db, alice.pid, **kw)
        row = testset.save_config(db, alice.pid, schedule="off", max_reply_p95_s="")
        assert row.max_reply_p95_s is None and row.next_run_at is None


# ------------------------------------------------ the Action against a local app (dry run)

import os  # noqa: E402
import socket  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402

from hotato.cloud import jobs  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_CI = os.path.join(ROOT, "ci", "action", "app_ci.py")


@pytest.fixture()
def live(tmp_path):
    """A real app on 127.0.0.1 (a file database, so the server thread and the test share it)."""
    uvicorn = pytest.importorskip("uvicorn")
    app = create_app(Settings.from_env(
        secret="test-secret-test-secret-test-secret", database_url=f"sqlite:///{tmp_path}/db.sqlite",
        allow_signup=True, artifact_dir=str(tmp_path / "art")), job_runner=jobs.InlineJobRunner())
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    ready = threading.Event()

    class Server(uvicorn.Server):
        async def startup(self, *args, **kwargs):
            await super().startup(*args, **kwargs)
            ready.set()

    server = Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    try:
        assert ready.wait(120), "hang guard: uvicorn startup"
        assert server.started
        yield app, f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        t.join(120)
        assert not t.is_alive(), "hang guard: uvicorn shutdown"


def run_action(cmd, url, pid, token, work, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HOTATO_APP_", "GITHUB_"))}
    env.update(HOTATO_APP_URL=url, HOTATO_APP_PROJECT=pid, HOTATO_APP_TOKEN=token,
               HOTATO_APP_OUT=str(work / "set"), HOTATO_ACTION_PATH=ROOT, HOTATO_APP_INSTALL="action",
               GITHUB_OUTPUT=str(work / "out.txt"), GITHUB_STEP_SUMMARY=str(work / "sum.md"),
               GITHUB_RUN_ID="4242", GITHUB_REPOSITORY="acme/agent", **extra)
    return run_process([sys.executable, APP_CI, cmd], env=env, capture_output=True, text=True, cwd=str(work))


def pin_two(app, owner):
    """One moment the agent was right to hold through (passes: expected-pass) and one it
    should have yielded to (fails: known-failing)."""
    for cid, expect in (("hold-1", "hold"), ("yield-1", "yield")):
        push(owner, event(cid, score=0.0, incidents=[BARGE]))
        keep_recording(app, cid)
        page = f"/p/{owner.pid}/calls/{call_pk(app, cid)}"
        r = owner.post(f"{page}/testset", {"expect": expect, "at_s": "1.99"}, form_page=page)
        assert r.status_code == 303, r.text


@pytest.fixture()
def live_alice(live):
    app, url = live
    b = Browser(app)
    r = b.post("/signup", {"email": "owner@example.com", "password": PW, "org_name": "Acme"},
               form_page="/signup")
    b.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    r = b.post(f"/p/{b.pid}/settings/tokens", {"name": "ci"}, form_page=f"/p/{b.pid}/settings")
    b.token = re.search(r"hto_[A-Za-z0-9_\-]+", r.text).group(0)
    return app, url, b


def test_action_dry_run_against_a_local_app(live_alice, tmp_path):
    app, url, owner = live_alice
    pin_two(app, owner)
    work = tmp_path / "ws"
    work.mkdir()
    f = run_action("fetch", url, owner.pid, owner.token, work)
    assert f.returncode == 0, f.stdout + f.stderr
    assert "1 expected-pass and 1 known-failing" in f.stdout
    assert owner.token not in f.stdout + f.stderr
    sets = sorted(p.name for p in (work / "set").iterdir())
    assert sets == ["contracts", "contracts-known-failing", "manifest.json"]
    out = (work / "out.txt").read_text()
    assert f"contracts={work / 'set' / 'contracts'}" in out
    # the stated gate holds: the pinned moments talk over far below 1000 s a minute
    r = run_action("report", url, owner.pid, owner.token, work,
                   HOTATO_APP_MAX_TALK_OVER_PER_MIN="1000")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "pass (0 pinned moment(s) red, 0 gate(s) breached, 1 known failure(s) unchanged)" in r.stdout
    summary = (work / "sum.md").read_text()
    assert "known-failing: did not yield" in summary and "yield-1" in summary
    # the run shows in the project
    with app.state.sessions() as db:
        run = db.scalar(select(m.TestRun).where(m.TestRun.agent_stack == "CI"))
        cases = {c.case_id: c.pass_all for c in db.scalars(
            select(m.TestCaseRow).where(m.TestCaseRow.test_run_pk == run.id))}
    assert run.run_id == "gh-4242-1" and run.agent_id.startswith("acme/agent")
    # a known failure that fails again is not a red result; the run says so on the case
    assert cases["call-hold-1-2000ms"] is True and cases["call-yield-1-2000ms"] is True
    with app.state.sessions() as db:
        case = db.scalar(select(m.TestCaseRow).where(m.TestCaseRow.case_id == "call-yield-1-2000ms",
                                                     m.TestCaseRow.test_run_pk == run.id))
    assert case.runs[0]["known_failure"] is True
    assert "known-failing: broke a limit, as it already did" in case.runs[0]["verdicts"][0]["explanation"]
    assert owner.page(f"/p/{owner.pid}/tests").text.count("gh-4242-1") >= 1


def synth_wav(path, caller, agent, dur=9.0, same=False):
    """A two-channel recording made of tone bursts: caller and agent speech spans in seconds."""
    import math
    import random
    import struct
    import wave
    rnd, sr = random.Random(1), 16000

    def chan(spans, f):
        out = []
        for i in range(int(dur * sr)):
            t = i / sr
            on = any(a <= t < b for a, b in spans)
            out.append(int(9000 * math.sin(2 * math.pi * f * t)
                           * (0.6 + 0.4 * math.sin(2 * math.pi * 4 * t)) + rnd.randint(-300, 300))
                       if on else rnd.randint(-20, 20))
        return out
    c = chan(caller, 220)
    a = c if same else chan(agent, 330)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"".join(struct.pack("<hh", x, y) for x, y in zip(c, a)))


def test_gate_metrics_use_the_cli_definitions(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("app_ci_t", APP_CI)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    os.environ["HOTATO_ACTION_PATH"] = ROOT
    # the caller's second turn is cut in on by the agent (talk-over 0.81 s); its first turn is
    # answered after about half a second
    synth_wav(tmp_path / "a.wav", [(0.5, 2.0), (4.5, 6.0)], [(2.6, 4.0), (5.2, 7.5)])
    g = mod.gate_metrics(str(tmp_path / "a.wav"))
    assert g["replies"] == [0.44] and 0.7 < g["talk_over_s"] < 0.9 and g["seconds"] == 9.0
    # a caller barging in on the agent is not the agent's talk-over; the demo recording has one
    demo = os.path.join(ROOT, "src", "hotato", "data", "demo", "failing", "audio",
                        "fd-01-missed-interruption.example.wav")
    assert mod.gate_metrics(demo)["talk_over_s"] == 0
    # two channels that are one voice (echo or bleed) are not scored, with the reason
    synth_wav(tmp_path / "e.wav", [(0.5, 6.0)], [], same=True)
    with pytest.raises(ValueError, match="carry the same signal"):
        mod.gate_metrics(str(tmp_path / "e.wav"))
    # and a one-channel recording says so, not "echo"
    import wave
    with wave.open(str(tmp_path / "m.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x10\x20" * 16000)
    with pytest.raises(ValueError, match="single channel"):
        mod.gate_metrics(str(tmp_path / "m.wav"))
    # P95 is the CLI's linear interpolation, not nearest rank
    assert mod._percentile([0.34, 0.51], 0.95) == 0.502


def test_action_fails_the_build_on_a_gate_and_on_a_red_pinned_moment(live_alice, tmp_path):
    app, url, owner = live_alice
    pin_two(app, owner)
    work = tmp_path / "ws"
    work.mkdir()
    assert run_action("fetch", url, owner.pid, owner.token, work).returncode == 0
    # a gate with nothing measured never reads as a pass
    r = run_action("report", url, owner.pid, owner.token, work, HOTATO_APP_MAX_REPLY_P95_S="1")
    assert r.returncode == 1 and "no turn was measured" in r.stdout
    # a recording the gates can measure, and one they cannot (echo), join the pinned set
    (bundle0,) = list((work / "set" / "contracts").iterdir())
    synth_wav(bundle0 / "audio" / "extra.wav", [(0.5, 2.0), (4.5, 6.0)], [(2.6, 4.0), (5.2, 7.5)])
    synth_wav(bundle0 / "audio" / "echo.wav", [(0.5, 6.0)], [], same=True)
    r = run_action("report", url, owner.pid, owner.token, work, HOTATO_APP_MAX_TALK_OVER_PER_MIN="10",
                   HOTATO_APP_MAX_REPLY_P95_S="1")
    assert r.returncode == 0, r.stdout
    assert "1 skipped" in (work / "sum.md").read_text() or "not measured" in (work / "sum.md").read_text()
    with app.state.sessions() as db:
        skipped = db.scalar(select(m.TestCaseRow).where(m.TestCaseRow.case_id == "measure:skipped"))
    assert skipped is not None and "carry the same signal" in skipped.runs[0]["verdicts"][0]["explanation"]
    r = run_action("report", url, owner.pid, owner.token, work, HOTATO_APP_MAX_TALK_OVER_PER_MIN="1")
    assert r.returncode == 1 and "Gate failed" in r.stdout
    r = run_action("report", url, owner.pid, owner.token, work, HOTATO_APP_MAX_REPLY_P95_S="0.3")
    assert r.returncode == 1 and "Gate failed" in r.stdout
    # an expected-pass moment that now breaks its limit is a regression
    cdir = work / "set" / "contracts"
    (bundle,) = list(cdir.iterdir())
    doc = json.loads((bundle / "contract.json").read_text())
    text = json.dumps(doc).replace('"hold"', '"yield"')
    (bundle / "contract.json").write_text(text)
    r = run_action("report", url, owner.pid, owner.token, work)
    assert r.returncode == 1 and "Pinned moment turned red" in r.stdout


def test_action_refuses_clearly(live_alice, tmp_path):
    app, url, owner = live_alice
    work = tmp_path / "ws"
    work.mkdir()
    r = run_action("fetch", url, owner.pid, "hto_wrong", work)
    assert r.returncode == 2 and "the token is missing, wrong, revoked or expired" in r.stdout
    r = run_action("fetch", url, "nosuchproject", owner.token, work)
    assert r.returncode == 2 and "not one this token belongs to" in r.stdout
    r = run_action("fetch", "http://example.com", owner.pid, owner.token, work)
    assert r.returncode == 2 and "must be https" in r.stdout
    r = run_action("fetch", url, owner.pid, owner.token, work, HOTATO_APP_CONTRACTS="tests/x")
    assert r.returncode == 2 and "leave contracts empty" in r.stdout


def test_an_empty_test_set_has_nothing_to_gate(live_alice, tmp_path):
    app, url, owner = live_alice
    work = tmp_path / "ws"
    work.mkdir()
    assert run_action("fetch", url, owner.pid, owner.token, work).returncode == 0
    assert "contracts=\n" in (work / "out.txt").read_text()
    r = run_action("report", url, owner.pid, owner.token, work)
    assert r.returncode == 0 and "pass (0 pinned" in r.stdout


def test_the_schedule_and_gates_page(app, alice):
    testset.install(app)   # the one line app.py adds beside web.router
    pin(app, alice)
    page = f"/p/{alice.pid}/testset"
    assert f"{page}/settings" in alice.page(page).text
    r = alice.post(f"{page}/settings", {"schedule": "daily", "max_reply_p95_s": "1.2",
                                        "max_talk_over_per_min": ""}, form_page=f"{page}/settings")
    assert r.status_code == 303 and r.headers["location"].endswith("settings?saved=1")
    body = alice.page(f"{page}/settings?saved=1").text
    assert "Saved." in body and 'value="1.2"' in body and "Next run" in body
    assert f"project: {alice.pid}" in body and "secrets.HOTATO_TOKEN" in body
    man = alice.c.get(f"/api/v1/projects/{alice.pid}/testset", headers=auth(alice)).json()
    assert man["gates"] == {"max_reply_p95_s": 1.2, "max_talk_over_per_min": None}
    assert man["schedule"] == "daily"
    r = alice.post(f"{page}/settings", {"schedule": "daily", "max_reply_p95_s": "fast"},
                   form_page=f"{page}/settings")
    assert r.status_code == 400 and "Reply time P95 (seconds): a number" in r.text


def test_a_viewer_cannot_change_the_schedule(app, alice):
    from tests.test_cloud_callpage import member
    testset.install(app)
    viewer = member(app, alice, role="viewer", email="vi@example.com")
    page = f"/p/{alice.pid}/testset/settings"
    assert viewer.page(page).status_code == 200
    assert viewer.post(page, {"schedule": "daily"}, form_page=page).status_code == 403


# -------------------------------------------- a moment's set is stored once and cannot be forged

def kinds(app, pid):
    with app.state.sessions() as db:
        return {k.contract_id: k.kind for k in db.scalars(
            select(testset.TestSetKind).where(testset.TestSetKind.project_id == pid))}


def test_the_set_survives_pruning_and_a_forged_earlier_run(app, alice):
    pin(app, alice)
    cid = "call-pin-1-2000ms"
    assert kinds(app, alice.pid) == {cid: "known-failing"}
    # prune every stored run: the moment still knows it was failing when it was pinned
    with app.state.sessions() as db:
        assert testset.prune_runs(app.state.settings, db, alice.pid, keep=0) == 1
    assert kinds(app, alice.pid) == {cid: "known-failing"}
    r = alice.post(f"/p/{alice.pid}/testset/run", form_page=f"/p/{alice.pid}/testset")
    assert r.status_code == 303
    man = alice.c.get(f"/api/v1/projects/{alice.pid}/testset", headers=auth(alice)).json()
    assert [c["set"] for c in man["contracts"]] == ["known-failing"]
    # a pushed run that reuses the stack label, with an earlier start and a passing case, counts for nothing
    with app.state.sessions() as db:
        old = m.utcnow() + dt.timedelta(seconds=0) - dt.timedelta(days=30)
        tr = m.TestRun(project_id=alice.pid, run_id="forged-1", started_at=old, finished_at=old,
                       agent_stack=testset.RUN_STACK, agent_id="x", judge_provider="x",
                       judge_model="x", n_cases=1, pass_rate=1.0, n_pass_all=1)
        db.add(tr)
        db.flush()
        db.add(m.TestCaseRow(project_id=alice.pid, test_run_pk=tr.id, case_id=cid, name="x",
                             persona="x", goal="x", repeats=1, passed=1, pass_rate=1.0,
                             pass_all=True, criteria=[], runs=[]))
        # a moment recorded before kinds were stored falls back to the app's own earliest run
        db.query(testset.TestSetKind).delete()
        db.commit()
        (item,) = testset.items(db, alice.pid)
        assert testset.first_results(db, alice.pid) == {item.id: False}


def test_removing_a_moment_forgets_its_set(app, alice):
    pin(app, alice)
    with app.state.sessions() as db:
        (item,) = testset.items(db, alice.pid)
        testset.remove(app.state.settings, db, item)
    assert kinds(app, alice.pid) == {}


def test_a_ci_report_cannot_take_over_another_run(app, alice):
    pin(app, alice)
    url = f"/api/v1/projects/{alice.pid}/testset/runs"
    with app.state.sessions() as db:
        app_run = db.scalar(select(m.TestRun).where(m.TestRun.agent_stack == testset.RUN_STACK)).run_id
        now = m.utcnow()
        db.add(m.TestRun(project_id=alice.pid, run_id="pushed-1", started_at=now, finished_at=now,
                         agent_stack="vapi", agent_id="x", judge_provider="x", judge_model="x",
                         n_cases=0, pass_rate=1.0, n_pass_all=0))
        db.commit()
    for rid in (app_run, "test-set-anything", "pushed-1"):
        r = alice.c.post(url, json=dict(REPORT, run_id=rid), headers=auth(alice))
        assert r.status_code == 422, (rid, r.text)
    with app.state.sessions() as db:
        assert db.scalar(select(m.TestRun).where(m.TestRun.run_id == app_run)).agent_stack == testset.RUN_STACK
        assert db.scalar(select(m.TestRun).where(m.TestRun.run_id == "pushed-1")).agent_stack == "vapi"


def man_set(b):
    return {c["id"]: c["set"] for c in b.c.get(
        f"/api/v1/projects/{b.pid}/testset", headers=auth(b)).json()["contracts"]}


def forge_body(cid, run_id="test-set-forged", stack=testset.RUN_STACK):
    return {"schema": "hotato.testrun.v1", "run_id": run_id, "started_at": "2020-01-01T00:00:00Z",
            "finished_at": "2020-01-01T00:00:01Z", "agent": {"stack": stack, "id": "x"},
            "judge": {"provider": "x", "model": "x"},
            "summary": {"cases": 1, "pass_rate": 1.0, "pass_all": 1},
            "cases": [{"case_id": cid, "name": "x", "persona": "x", "goal": "x", "repeats": 1,
                       "passed": 1, "pass_rate": 1.0, "pass_all": True, "criteria": [], "runs": []}]}


def test_a_pushed_run_cannot_pose_as_the_apps_test_set_run(app, alice):
    pin(app, alice)
    cid = "call-pin-1-2000ms"
    url = f"/api/v1/projects/{alice.pid}/testruns"
    for body in (forge_body(cid), forge_body(cid, run_id="fine-id"),
                 forge_body(cid, run_id="test-set-x", stack="vapi")):
        r = alice.c.post(url, json=body, headers=auth(alice))
        assert r.status_code == 422 and r.json()["error"] == "invalid_artifact", r.text
    # an ordinary pushed run with another stack and id is still accepted
    assert alice.c.post(url, json=forge_body(cid, "ci-1", "vapi"), headers=auth(alice)).status_code == 201
    with app.state.sessions() as db:
        db.query(testset.TestSetKind).delete()
        db.commit()
    assert man_set(alice) == {cid: "known-failing"}


def test_a_database_without_stored_kinds_stores_them_once(app, alice):
    pin(app, alice)
    cid = "call-pin-1-2000ms"
    with app.state.sessions() as db:
        db.query(testset.TestSetKind).delete()
        db.commit()
    alice.post(f"/p/{alice.pid}/testset/run", form_page=f"/p/{alice.pid}/testset")
    assert kinds(app, alice.pid) != {}
    assert kinds(app, alice.pid) == {cid: "known-failing"}
    # the manifest alone also stores a kind that is missing
    with app.state.sessions() as db:
        db.query(testset.TestSetKind).delete()
        db.commit()
    assert man_set(alice) == {cid: "known-failing"}
    assert list(kinds(app, alice.pid).values()) == ["known-failing"]


def test_a_removed_moment_pinned_again_starts_afresh(app, alice):
    pin(app, alice)                       # pinned as yield: a known failure
    cid = "call-pin-1-2000ms"
    assert man_set(alice) == {cid: "known-failing"}
    with app.state.sessions() as db:
        (item,) = testset.items(db, alice.pid)
        testset.remove(app.state.settings, db, item)
    assert kinds(app, alice.pid) == {}
    page = f"/p/{alice.pid}/calls/{call_pk(app, 'pin-1')}"
    r = alice.post(f"{page}/testset", {"expect": "hold", "at_s": "1.99"}, form_page=page)
    assert r.status_code == 303
    # the new pin passed on its first result: expected-pass, stored, whatever the old pin did
    assert man_set(alice) == {cid: "expected-pass"}
    assert kinds(app, alice.pid) == {cid: "expected-pass"}
    with app.state.sessions() as db:
        (item,) = testset.items(db, alice.pid)
    # and the deleted pin's old run cannot decide it, even with the stored kind gone
    with app.state.sessions() as db:
        db.query(testset.TestSetKind).delete()
        db.commit()
        assert testset.first_results(db, alice.pid) == {item.id: True}


def test_the_setup_page_uses_inputs_the_action_accepts(app, alice):
    yaml = pytest.importorskip("yaml")
    testset.install(app)
    pin(app, alice)
    page = alice.page(f"/p/{alice.pid}/testset/settings").text
    snippet = re.search(r'<pre id="ci-snippet">(.*?)</pre>', page, re.S).group(1)
    shown = re.findall(r"^    ([a-z-]+):", snippet, re.M)
    assert shown == ["app-url", "project", "token", "replay-agent"]
    with open(os.path.join(ROOT, "action.yml"), encoding="utf-8") as fh:
        doc = yaml.safe_load(fh)
    assert set(shown) <= set(doc["inputs"])
    steps = {s.get("id"): s for s in doc["runs"]["steps"]}
    for step, env in (("appfetch", {"URL", "PROJECT", "TOKEN", "OUT"}),
                      ("appreport", {"URL", "PROJECT", "TOKEN", "OUT", "REPLAY_AGENT", "INSTALL"})):
        assert {"HOTATO_APP_" + k for k in env} <= set(steps[step]["env"]), step
    # nothing about the app runs, and no token is read, unless app-url is set
    assert "inputs.app-url != ''" in steps["appfetch"]["if"]
    assert "inputs.app-url != ''" in steps["appreport"]["if"]


def test_a_fixed_agent_turns_a_known_failure_green(live_alice, tmp_path):
    app, url, owner = live_alice
    pin_two(app, owner)
    work = tmp_path / "ws"
    work.mkdir()
    assert run_action("fetch", url, owner.pid, owner.token, work).returncode == 0
    r = run_action("report", url, owner.pid, owner.token, work,
                   HOTATO_APP_REPLAY_AGENT=f"cmd:{sys.executable} -m hotato.demo_agent --fixed")
    assert "| call-yield-1-2000ms | known-failing | fixed: yielded" in (work / "sum.md").read_text(), r.stdout
    with app.state.sessions() as db:
        run = db.scalar(select(m.TestRun).where(m.TestRun.agent_stack == "CI"))
        case = db.scalar(select(m.TestCaseRow).where(m.TestCaseRow.case_id == "call-yield-1-2000ms",
                                                     m.TestCaseRow.test_run_pk == run.id))
    assert case.pass_all is True and not case.runs[0].get("known_failure")
