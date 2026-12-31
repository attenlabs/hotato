"""hotato ui: the console on one machine (SQLite, local owner, sign-in link,
local reports imported as calls). Skips cleanly without the [cloud] extra."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from hotato import autopsy, cli, localui  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import simrun  # noqa: E402

BASE = "http://127.0.0.1:8765"
SAMPLE = Path(autopsy.__file__).parent / "data" / "demo" / "failing" / "audio" / \
    "fd-01-missed-interruption.example.wav"


@pytest.fixture(autouse=True)
def _own_store(tmp_path, monkeypatch):
    """Nothing here reads or writes the real ~/.hotato results store."""
    monkeypatch.setenv("HOTATO_STORE", str(tmp_path / "results-store.db"))


class _NoRun:
    def submit(self, *a, **kw):
        pass


def make(tmp_path, **kw):
    kw.setdefault("executor", _NoRun())
    return localui.create_local_app(tmp_path / "ws", **kw)


def signed_in(app, base=BASE):
    c = TestClient(app, base_url=base, follow_redirects=False)
    r = c.get(f"{localui.LOGIN_PATH}?token={app.state.local_token}")
    assert r.status_code == 303, r.text
    return c, r


@pytest.fixture(scope="module")
def report_dir(tmp_path_factory):
    """A folder as `hotato check call.wav` leaves it: the recording, plus
    hotato-output/autopsy-<id>.json and .html beside each other."""
    d = tmp_path_factory.mktemp("calls")
    wav = d / "call.wav"
    shutil.copyfile(SAMPLE, wav)
    result, html = autopsy.run_autopsy(str(wav))
    out = d / "hotato-output"
    out.mkdir()
    (out / f"autopsy-{result['id']}.json").write_text(
        json.dumps(dict(autopsy.envelope_dict(result), source_path=result["source_path"]), indent=2, sort_keys=True), encoding="utf-8")
    (out / f"autopsy-{result['id']}.html").write_text(html, encoding="utf-8")
    (out / "scan-unrelated.json").write_text('{"kind": "scan"}', encoding="utf-8")
    return d, result


# ------------------------------------------------------------------ workspace

def test_first_run_creates_the_workspace_owner_and_project(tmp_path):
    app, owner = make(tmp_path)
    ws = tmp_path / "ws"
    assert (ws / "console.sqlite3").is_file() and (ws / "artifacts").is_dir()
    secret = (ws / "secret").read_text().strip()
    assert len(secret) >= 32
    if os.name == "posix":
        assert (ws / "secret").stat().st_mode & 0o777 == 0o600
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(m.User)) == 1
        user = db.get(m.User, owner.user_id)
        assert user.email == localui.LOCAL_EMAIL
        assert db.get(m.Project, owner.project_id).org_id == owner.org_id
    # a second start finds the same owner, project and secret
    app2, owner2 = make(tmp_path)
    assert owner2 == owner
    assert (ws / "secret").read_text().strip() == secret
    assert app2.state.local_token != app.state.local_token


def test_sign_in_link_signs_the_browser_in(tmp_path):
    app, owner = make(tmp_path)
    c, r = signed_in(app)
    assert r.headers["location"] == f"/p/{owner.project_id}/"
    page = c.get(f"/p/{owner.project_id}/calls")
    assert page.status_code == 200
    assert "Calls" in page.text


def test_wrong_token_and_no_session_do_not_get_in(tmp_path):
    app, owner = make(tmp_path)
    c = TestClient(app, base_url=BASE, follow_redirects=False)
    assert c.get(f"{localui.LOGIN_PATH}?token=nope").status_code == 401
    r = c.get(f"/p/{owner.project_id}/calls")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    login = c.get("/login")
    assert login.status_code == 401
    assert "hotato ui" in login.text and 'name="password"' not in login.text
    # the owner has no password a sign-in form could match
    form = c.post("/login", data={"email": localui.LOCAL_EMAIL,
                                  "password": localui.NO_PASSWORD, "csrf_token": "x"})
    assert form.status_code in (401, 403)


def test_signed_in_login_page_goes_to_next(tmp_path):
    app, owner = make(tmp_path)
    c, _ = signed_in(app)
    r = c.get("/login?next=/p/" + owner.project_id + "/calls")
    assert r.status_code == 303 and r.headers["location"].endswith("/calls")


def test_non_local_host_is_refused_by_default(tmp_path):
    app, _ = make(tmp_path)
    for base in ("http://evil.example", "http://192.168.1.20:8765", "http://testserver"):
        c = TestClient(app, base_url=base, follow_redirects=False)
        r = c.get(f"{localui.LOGIN_PATH}?token={app.state.local_token}")
        assert r.status_code == 403, base
        assert "set-cookie" not in r.headers
    for base in ("http://localhost:8765", "http://[::1]:8765", BASE):
        assert TestClient(app, base_url=base).get("/healthz").status_code == 200, base


def test_host_flag_serves_other_names(tmp_path):
    app, owner = make(tmp_path, allow_any_host=True)
    c, _ = signed_in(app, base="http://192.168.1.20:8765")
    assert c.get(f"/p/{owner.project_id}/calls").status_code == 200


@pytest.mark.parametrize("header,name", [
    ("127.0.0.1:8765", "127.0.0.1"), ("localhost", "localhost"), ("[::1]:8765", "::1"),
    ("evil.example:80", "evil.example"), ("::1", "::1")])
def test_host_name_parsing(header, name):
    assert localui._host_name(header) == name


# --------------------------------------------------------------------- import

def test_import_shows_in_calls_with_recording_and_timeline(tmp_path, report_dir):
    d, result = report_dir
    app, owner = make(tmp_path)
    res = localui.import_reports(app.state.sessions, owner.project_id, [d / "hotato-output"],
                                 Path(app.state.settings.artifact_dir))
    assert res.created == [result["id"]] and not res.failed and not res.updated
    c, _ = signed_in(app)
    page = c.get(f"/p/{owner.project_id}/calls")
    pk = res.calls[result["id"]]
    assert f"/p/{owner.project_id}/calls/{pk}" in page.text
    assert localui.LOCAL_STACK in page.text
    with app.state.sessions() as db:
        call = db.get(m.Call, pk)
        assert call.n_incidents == result["total_incidents"]
        assert call.duration_s == pytest.approx(result["duration_sec"])
        assert call.report_path.endswith(f"autopsy-{result['id']}.html")
        assert simrun.audio_file(app.state.settings, call.audio_path)
        assert call.timeline and call.timeline.get("caller_spans")
    detail = c.get(f"/p/{owner.project_id}/calls/{pk}")
    assert detail.status_code == 200 and "Turn timeline" in detail.text
    audio = c.get(f"/p/{owner.project_id}/calls/{pk}/audio")
    assert audio.status_code == 200 and audio.content == SAMPLE.read_bytes()


def test_import_is_deduplicated_by_report_id(tmp_path, report_dir):
    d, result = report_dir
    app, owner = make(tmp_path)
    root = Path(app.state.settings.artifact_dir)
    first = localui.import_reports(app.state.sessions, owner.project_id, [d], root)
    again = localui.import_reports(app.state.sessions, owner.project_id,
                                   [d / "hotato-output", d], root)
    assert first.created == [result["id"]]
    assert again.created == [] and again.updated == [result["id"], result["id"]]
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(m.Call)) == 1


def test_recording_must_hash_to_the_report_id(tmp_path, report_dir):
    d, result = report_dir
    env = json.loads((d / "hotato-output" / f"autopsy-{result['id']}.json").read_text())
    other = tmp_path / "moved"
    other.mkdir()
    env["source_path"] = str(other / "call.wav")
    (other / "call.wav").write_bytes(b"RIFF not the same recording")
    (other / "autopsy.json").write_text(json.dumps(env), encoding="utf-8")
    app, owner = make(tmp_path)
    res = localui.import_reports(app.state.sessions, owner.project_id, [other],
                                 Path(app.state.settings.artifact_dir))
    assert res.created == [result["id"]]
    with app.state.sessions() as db:
        call = db.get(m.Call, res.calls[result["id"]])
        assert call.audio_path is None and call.timeline is None


def test_monitor_events_import_through_the_push_path(tmp_path):
    ev = {"schema": "hotato.monitorevent.v1", "call_id": "vapi-123", "stack": "vapi",
          "agent_id": "agent-a", "started_at": None, "duration_s": 12.0, "score": 100.0,
          "incidents": [], "alerts_fired": [], "report_path": None,
          "scored_at": "2026-12-01T10:00:00+00:00"}
    bad = dict(ev, call_id="")
    (tmp_path / "events").mkdir()
    (tmp_path / "events" / "a.json").write_text(json.dumps(ev), encoding="utf-8")
    (tmp_path / "events" / "b.json").write_text(json.dumps(bad), encoding="utf-8")
    app, owner = make(tmp_path)
    res = localui.import_reports(app.state.sessions, owner.project_id, [tmp_path / "events"],
                                 Path(app.state.settings.artifact_dir))
    assert res.created == ["vapi-123"]
    assert len(res.failed) == 1 and res.failed[0][0].endswith("b.json")


def test_watcher_imports_new_and_changed_files_once(tmp_path, report_dir):
    d, result = report_dir
    app, owner = make(tmp_path)
    watched = tmp_path / "watched"
    seen = []

    def importer(files):
        seen.append(sorted(f.name for f in files))
        return localui.import_reports(app.state.sessions, owner.project_id, files,
                                      Path(app.state.settings.artifact_dir))

    w = localui.Watcher([watched], importer)
    assert w.tick() is None          # the folder does not exist yet
    shutil.copytree(d / "hotato-output", watched)
    res = w.tick()
    assert res.created == [result["id"]]
    assert w.tick() is None          # nothing changed
    f = watched / f"autopsy-{result['id']}.json"
    os.utime(f, ns=(f.stat().st_atime_ns, f.stat().st_mtime_ns + 5_000_000_000))
    assert w.tick().updated == [result["id"]]
    assert seen[-1] == [f.name]


def test_malformed_reports_are_rejected_one_by_one(tmp_path, report_dir):
    d, result = report_dir
    env = json.loads((d / "hotato-output" / f"autopsy-{result['id']}.json").read_text())
    folder = tmp_path / "mixed"
    folder.mkdir()
    bad_sev = dict(env, id="apx-000000000001", incidents=[
        {"kind_key": "barge-in", "severity": 5, "t_sec": 1.0, "measurements": {}}])
    bad_meas = dict(env, id="apx-000000000002", incidents=[
        {"kind_key": "barge-in", "severity": "CRITICAL", "t_sec": 1.0, "measurements": ["x"]}])
    (folder / "a.json").write_text(json.dumps(bad_sev), encoding="utf-8")
    (folder / "b.json").write_text(json.dumps(bad_meas), encoding="utf-8")
    (folder / "c.json").write_text("[" * 100000 + "]" * 100000, encoding="utf-8")
    (folder / "d.json").write_bytes(b"\xff\xfe not utf-8")
    shutil.copyfile(d / "hotato-output" / f"autopsy-{result['id']}.json", folder / "good.json")
    app, owner = make(tmp_path)
    res = localui.import_reports(app.state.sessions, owner.project_id, [folder],
                                 Path(app.state.settings.artifact_dir))
    assert res.created == [result["id"]]
    assert sorted(Path(f).name for f, _ in res.failed) == ["a.json", "b.json"]


def test_watcher_retries_a_batch_whose_import_raised(tmp_path, report_dir):
    d, result = report_dir
    app, owner = make(tmp_path)
    calls = {"n": 0}

    def importer(files):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database is locked")
        return localui.import_reports(app.state.sessions, owner.project_id, files,
                                      Path(app.state.settings.artifact_dir))

    w = localui.Watcher([d / "hotato-output"], importer)
    with pytest.raises(RuntimeError):
        w.tick()
    assert w.tick().created == [result["id"]]
    assert w.tick() is None


def test_watcher_picks_up_a_report_html_written_after_the_json(tmp_path, report_dir):
    d, result = report_dir
    app, owner = make(tmp_path)
    watched = tmp_path / "w"
    watched.mkdir()
    name = f"autopsy-{result['id']}"
    shutil.copyfile(d / "hotato-output" / f"{name}.json", watched / f"{name}.json")
    w = localui.Watcher([watched], lambda files: localui.import_reports(
        app.state.sessions, owner.project_id, files, Path(app.state.settings.artifact_dir)))
    pk = w.tick().calls[result["id"]]
    with app.state.sessions() as db:
        assert db.get(m.Call, pk).report_path is None
    shutil.copyfile(d / "hotato-output" / f"{name}.html", watched / f"{name}.html")
    assert w.tick().updated == [result["id"]]
    with app.state.sessions() as db:
        assert db.get(m.Call, pk).report_path.endswith(f"{name}.html")


def test_an_empty_secret_left_by_an_interrupted_run_is_replaced(tmp_path):
    ws = localui.Workspace(tmp_path / "ws")
    ws.root.mkdir()
    ws.secret_path.write_text("", encoding="utf-8")
    ws.ensure()
    assert len(ws.secret()) >= 32


def test_dir_before_the_import_subcommand_is_kept(tmp_path, report_dir, capsys):
    d, _ = report_dir
    ws = tmp_path / "ws-before"
    a = cli.build_parser().parse_args(
        ["ui", "--dir", str(ws), "import", "x"])
    assert a.dir == str(ws)
    assert cli.main(["ui", "--dir", str(ws), "import", str(d / "hotato-output")]) == 0
    assert (ws / "console.sqlite3").is_file()


def test_ui_import_command(tmp_path, report_dir, capsys):
    d, result = report_dir
    ws = tmp_path / "ws"
    assert cli.main(["ui", "import", str(d / "hotato-output"), "--dir", str(ws)]) == 0
    assert "1 new call(s)" in capsys.readouterr().out
    assert cli.main(["ui", "import", str(d / "hotato-output"), "--dir", str(ws)]) == 0
    assert "0 new call(s), 1 updated" in capsys.readouterr().out
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli.main(["ui", "import", str(empty), "--dir", str(ws)]) == 2
    assert cli.main(["ui", "import", str(tmp_path / "missing"), "--dir", str(ws)]) == 2
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert cli.main(["ui", "import", str(broken), "--dir", str(ws)]) == 1
    # the server sees the imported call
    app, owner = make(tmp_path)
    c, _ = signed_in(app)
    assert re.search(rf"/p/{owner.project_id}/calls/[0-9a-f]+",
                     c.get(f"/p/{owner.project_id}/calls").text)


# ----------------------------------------------------------------------- demo

def test_demo_seeds_and_lands_on_the_demo_project(tmp_path):
    app, owner = make(tmp_path, demo=True)
    assert owner.landing != f"/p/{owner.project_id}/"
    c, r = signed_in(app)
    assert r.headers["location"] == owner.landing
    pid = owner.landing.strip("/").split("/")[1]
    calls = c.get(f"/p/{pid}/calls?since=30d")
    assert calls.status_code == 200 and calls.text.count(f"/p/{pid}/calls/") >= 10
    # the local project stays the owner's own, and a later plain start keeps both
    _app2, owner2 = make(tmp_path)
    assert owner2.project_id == owner.project_id


def test_a_second_demo_start_reopens_the_demo_workspace_as_it_was_left(tmp_path):
    _app, owner = make(tmp_path, demo=True)
    pid = owner.landing.strip("/").split("/")[1]
    with _app.state.sessions() as db:
        db.get(m.Project, pid).name = "renamed by the reader"
        calls = db.scalar(select(func.count()).select_from(m.Call))
        db.commit()
    app, again = make(tmp_path, demo=True)
    assert again == owner
    c, r = signed_in(app)
    assert r.headers["location"] == owner.landing
    assert c.get(f"/p/{pid}/calls?since=30d").status_code == 200
    with app.state.sessions() as db:
        assert db.get(m.Project, pid).name == "renamed by the reader"
        assert db.scalar(select(func.count()).select_from(m.Call)) == calls


# ------------------------------------------------------------------------ CLI

def test_ui_is_registered_with_its_flags():
    p = cli.build_parser()
    a = p.parse_args(["ui", "--no-open", "--demo", "--watch", "x", "--watch", "y",
                      "--port", "9001", "--dir", "d"])
    assert (a.no_open, a.demo, a.watch, a.port, a.dir, a.host) == \
        (True, True, ["x", "y"], 9001, "d", None)
    assert a.ui_command is None and a.no_store is False
    assert p.parse_args(["ui"]).port == localui.DEFAULT_PORT
    b = p.parse_args(["ui", "import", "out"])
    assert (b.ui_command, b.path) == ("import", "out")
    assert p.parse_args(["ui", "sync-store"]).ui_command == "sync-store"


def test_serve_warns_for_a_wide_host_and_refuses_a_taken_port(tmp_path, monkeypatch, capsys):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        assert localui.serve(tmp_path / "ws", port=port, open_browser=False) == 2
        assert "in use" in capsys.readouterr().err
    calls = {}

    def fake_run(app, host, port, **kw):
        calls.update(host=host, port=port, app=app)

    import uvicorn
    monkeypatch.setattr(uvicorn, "run", fake_run)
    monkeypatch.chdir(tmp_path)
    assert localui.serve(tmp_path / "ws", host="0.0.0.0", port=0, open_browser=False) == 0
    err = capsys.readouterr().err
    assert "warning:" in err and "sign in:" in err and localui.LOGIN_PATH in err
    assert calls["host"] == "0.0.0.0"
    assert localui.serve(tmp_path / "ws", port=0, open_browser=False) == 0
    err = capsys.readouterr().err
    assert "warning:" not in err and calls["host"] == "127.0.0.1"


def test_monitored_livekit_session_shows_like_a_vendor_call(tmp_path):
    """A LiveKit session scored by `hotato monitor` imports from the store's
    events folder with its platform name, recording and timeline, as a Vapi or
    Retell call does."""
    from hotato import monitor as mon

    from .monitor_session_fixtures import _session

    _session(tmp_path / "out", "livekit", "lk", SAMPLE, label="desk-agent")
    store = tmp_path / "store"
    assert mon.run_monitor("livekit", once=True, store=str(store),
                           sessions=str(tmp_path / "out")) == 0
    app, owner = make(tmp_path)
    res = localui.import_reports(app.state.sessions, owner.project_id, [store / "events"],
                                 Path(app.state.settings.artifact_dir))
    (cid,) = res.created
    assert cid.startswith("lk-") and not res.failed
    pk = res.calls[cid]
    with app.state.sessions() as db:
        call = db.get(m.Call, pk)
        assert call.stack == "livekit" and call.agent_id == "desk-agent"
        assert simrun.audio_file(app.state.settings, call.audio_path)
        assert call.timeline and call.timeline.get("caller_spans")
    c, _ = signed_in(app)
    page = c.get(f"/p/{owner.project_id}/calls")
    assert "LiveKit" in page.text and "desk-agent" in page.text
    detail = c.get(f"/p/{owner.project_id}/calls/{pk}")
    assert detail.status_code == 200 and "Turn timeline" in detail.text
    agent = c.get(f"/p/{owner.project_id}/agents/livekit/desk-agent")
    assert agent.status_code == 200 and "LiveKit" in agent.text


# ------------------------------------------------------- the results store

def test_sync_store_lists_store_calls_with_audio_and_verdicts(tmp_path):
    from hotato import store
    d = tmp_path / "w"
    d.mkdir()
    wav = d / "call.wav"
    shutil.copyfile(SAMPLE, wav)
    result, _html = autopsy.run_autopsy(str(wav))
    env = dict(autopsy.envelope_dict(result), source_path=result["source_path"])
    with store.open_store() as db:
        a = db.add_call(platform="local", external_id=env["id"], audio_path=str(wav),
                        agent="a1", duration_s=env["duration_sec"])
        db.add_result(db.start_run("check"), a, env, kind="check", ok=False)
        b = db.add_call(platform="vapi", external_id="c9", agent="a2", duration_s=30.0)
        r = db.add_result(db.start_run("simulate"), b, {"x": 1}, kind="simulate", ok=False)
        db.add_verdict(r, "talk_over", passed=False, value=1.4, threshold=0.6, unit="s",
                       at_s=3.0, detail="kept talking")
    app, owner = make(tmp_path)
    st = app.state
    res = localui.sync_store(st.sessions, owner.project_id, Path(st.settings.artifact_dir))
    assert len(res.created) == 2 and not res.failed
    again = localui.sync_store(st.sessions, owner.project_id, Path(st.settings.artifact_dir))
    assert not again.created and len(again.updated) == 2
    c, _ = signed_in(app)
    page = c.get(f"/p/{owner.project_id}/calls").text
    assert "vapi:c9" in page and env["id"] in page
    with st.sessions() as s:
        rows = {x.call_id: x for x in s.scalars(select(m.Call))}
    assert rows[env["id"]].audio_path
    assert any(i["type"] == "talk_over" for i in rows["vapi:c9"].incidents)


def test_ui_sync_store_command(tmp_path, capsys):
    assert cli.main(["ui", "sync-store", "--dir", str(tmp_path / "ws")]) == 2
    from hotato import store
    with store.open_store() as db:
        db.add_call(platform="vapi", external_id="z", duration_s=5.0)
    assert cli.main(["ui", "sync-store", "--dir", str(tmp_path / "ws")]) == 0
    assert "1 new call(s)" in capsys.readouterr().out


def test_ui_commands_print_one_json_object_and_carry_exit_codes(tmp_path, report_dir, capsys):
    d, _ = report_dir
    ws = str(tmp_path / "ws")
    assert cli.main(["ui", "import", str(d / "hotato-output"), "--dir", ws,
                     "--format", "json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["command"] == "ui import" and doc["ok"] is True
    assert doc["created"] == 1 and doc["rejected"] == 0
    assert cli.main(["ui", "sync-store", "--dir", ws, "--format", "json"]) == 2
    assert json.loads(capsys.readouterr().out)["exit_code"] == 2
    for argv in (["ui", "--help"], ["cloud", "--help"]):
        with pytest.raises(SystemExit):
            cli.main(argv)
        assert "Exit codes:" in capsys.readouterr().out
