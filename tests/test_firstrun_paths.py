"""The first two minutes on both install paths.

Self-host (``docker compose up`` runs deploy/cloud-start.py): the first owner's
own project holds copies of the demo's failing calls as removable sample data,
so demo page -> sign in -> calls -> failing call -> Add to test set -> Run test
set works for that owner. Laptop (``hotato ui``): empty states name the local
next step. Plus the per-mode empty states, the read-only test-set text and the
Start free / Sign in link. Offline; skips cleanly without the cloud extra.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from hotato import localui  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import jobs, samples, testset  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests.test_selfhost_console import start  # noqa: E402

CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
SECRET = "test-secret-test-secret-test-secret"
ENV_KEYS = ("HOTATO_CLOUD_SECRET", "DATABASE_URL", "HOTATO_ADMIN_PASSWORD", "HOTATO_ADMIN_EMAIL",
            "HOTATO_CLOUD_DEMO_ORG", "HOTATO_CLOUD_ARTIFACT_DIR", "HOTATO_CLOUD_ALLOW_SIGNUP")


class Browser:
    def __init__(self, app):
        self.c = TestClient(app, follow_redirects=False)

    def get(self, path):
        return self.c.get(path)

    def post(self, path, data=None, form_page=None):
        data = dict(data or {})
        data.setdefault("csrf_token", CSRF_RE.search(self.c.get(form_page or path).text).group(1))
        return self.c.post(path, data=data)


@pytest.fixture(scope="module")
def selfhost(tmp_path_factory):
    """A console prepared the way the container starts it: demo seeded, first
    owner created, sample calls copied."""
    tmp = tmp_path_factory.mktemp("selfhost")
    with pytest.MonkeyPatch.context() as mp:
        for k in ENV_KEYS:
            mp.delenv(k, raising=False)
        env = start.resolve({"HOTATO_STATE_DIR": str(tmp), "HOTATO_SEED_DEMO": "true",
                             "HOTATO_DB_WAIT": "0"})
        for k, v in env.items():
            mp.setenv(k, v)
        admin = start.prepare(env)
        app = create_app(job_runner=jobs.InlineJobRunner())
        app.state.admin = admin
        app.state.env = env
        app.state.password = (tmp / "hotato_admin_password").read_text().strip()
    with app.state.sessions() as db:
        app.state.demo_org = env["HOTATO_CLOUD_DEMO_ORG"]
        app.state.pid = db.scalar(select(m.Project.id).where(
            m.Project.name == "Default", m.Project.org_id != app.state.demo_org))
    return app


def sign_in(app) -> Browser:
    b = Browser(app)
    r = b.post("/login", {"email": app.state.admin["email"], "password": app.state.password},
               form_page="/login")
    assert r.status_code == 303, r.text
    return b


def sample_rows(app):
    with app.state.sessions() as db:
        return db.scalars(select(m.Call).where(m.Call.project_id == app.state.pid)
                          .order_by(m.Call.ts.desc())).all()


# ------------------------------------------------------------ self-host path

def test_first_start_copies_failing_demo_calls_into_the_owners_project(selfhost):
    rows = sample_rows(selfhost)
    assert 1 <= len(rows) <= samples.MAX_CALLS
    root = os.path.realpath(selfhost.state.settings.artifact_dir)
    paths = set()
    for c in rows:
        assert c.call_id.startswith(samples.PREFIX)
        assert any(i.get("severity") == "critical" for i in c.incidents)
        # a copy of the recording, not the demo's file
        assert c.audio_path.startswith(os.path.join(samples.DIR, selfhost.state.pid))
        assert os.path.isfile(os.path.join(root, c.audio_path))
        paths.add(c.audio_path)
    assert len(paths) == len(rows)
    with selfhost.state.sessions() as db:
        assert samples.count(db, selfhost.state.pid) == len(rows)
        # the demo org is left as it was: none of its calls moved
        demo_calls = db.scalar(select(func.count()).select_from(m.Call).join(
            m.Project, m.Project.id == m.Call.project_id).where(
            m.Project.org_id == selfhost.state.demo_org))
    assert demo_calls == 40


def test_a_second_start_adds_no_sample_calls(selfhost):
    before = len(sample_rows(selfhost))
    with pytest.MonkeyPatch.context() as mp:
        for k, v in selfhost.state.env.items():
            mp.setenv(k, v)
        start.prepare(selfhost.state.env)
    assert len(sample_rows(selfhost)) == before
    assert os.path.isfile(samples.marker(selfhost.state.settings.artifact_dir, selfhost.state.pid))
    # without the marker, calls already copied are skipped one by one
    with selfhost.state.sessions() as db:
        assert samples.copy_failing_calls(db, selfhost.state.demo_org, selfhost.state.pid,
                                          selfhost.state.settings.artifact_dir) == 0
    assert len(sample_rows(selfhost)) == before


def test_install_flow_demo_calls_failing_call_pin_and_run(selfhost):
    """The install test's walk, for the self-host owner: demo page, sign in,
    calls, failing call, Add to test set, Run test set."""
    visitor = TestClient(selfhost, follow_redirects=False)
    r = visitor.get("/demo")
    assert r.status_code == 303
    assert visitor.get(r.headers["location"]).status_code == 200

    b = sign_in(selfhost)
    pid = selfhost.state.pid
    home = b.get("/").text
    assert "Default" in home and "Demo workspace" in home
    ov = b.get(f"/p/{pid}/").text
    assert "Sample data" in ov and "Remove sample data" in ov
    calls = b.get(f"/p/{pid}/calls").text
    assert "Sample data" in calls
    rows = sample_rows(selfhost)
    for c in rows:
        assert f"/p/{pid}/calls/{c.id}" in calls
    page = f"/p/{pid}/calls/{rows[0].id}"
    body = b.get(page).text
    assert f'action="{page}/testset"' in body and "Add to test set" in body
    assert b.get(f"{page}/audio").status_code == 200

    r = b.post(f"{page}/testset", {"expect": "yield"}, form_page=page)
    assert r.status_code == 303 and "added=1" in r.headers["location"], r.text
    ts = b.get(r.headers["location"]).text
    assert "Added 1 contract to the test set." in ts and "Run test set" in ts

    r = b.post(f"/p/{pid}/testset/run", form_page=f"/p/{pid}/testset")
    assert r.status_code == 303 and "job=" in r.headers["location"]
    page = b.get(r.headers["location"]).text
    assert "of 1 pass" in page
    with selfhost.state.sessions() as db:
        runs = db.scalars(select(m.TestRun).where(m.TestRun.project_id == pid,
                                                  m.TestRun.agent_stack == testset.RUN_STACK)
                          ).all()
    # pinning runs the set once, Run test set once more; the pinned failure repeats
    assert len(runs) == 2 and all(r_.n_cases == 1 and r_.n_pass_all == 0 for r_ in runs)


def test_remove_sample_data_is_owner_only_and_keeps_contracts(selfhost):
    from hotato.cloud.security import hash_password

    pid = selfhost.state.pid
    pw = "member-password-long"
    with selfhost.state.sessions() as db:
        member = m.User(email="member@example.com", pw_hash=hash_password(pw))
        db.add(member)
        db.flush()
        db.add(m.Membership(org_id=db.get(m.Project, pid).org_id, user_id=member.id,
                            role="member"))
        db.commit()
        items_before = len(testset.items(db, pid))
    owner = sign_in(selfhost)
    # a member sees the note but not the button, and the route refuses them
    other = Browser(selfhost)
    assert other.post("/login", {"email": "member@example.com", "password": pw},
                      form_page="/login").status_code == 303
    calls = other.get(f"/p/{pid}/calls").text
    assert "Sample data" in calls and "Remove sample data" not in calls
    r = other.post(f"/p/{pid}/samples/delete", form_page=f"/p/{pid}/calls")
    assert r.status_code == 403
    root = os.path.realpath(selfhost.state.settings.artifact_dir)
    folder = os.path.join(root, samples.DIR, pid)
    assert os.path.isdir(folder)
    # the sample tag is the owner's to remove; the call is still sample data
    rows = sample_rows(selfhost)
    page = f"/p/{pid}/calls/{rows[-1].id}"
    assert owner.post(f"{page}/tags/delete", {"tag": samples.TAG},
                      form_page=page).status_code == 303
    other_file = os.path.join(folder, "kept.txt")
    with open(other_file, "w") as fh:
        fh.write("not a sample recording")
    r = owner.post(f"/p/{pid}/samples/delete", form_page=f"/p/{pid}/calls")
    assert r.status_code == 303 and "Removed" in r.headers["location"]
    assert sample_rows(selfhost) == []
    # only the copies the rows named are deleted
    assert os.listdir(folder) == ["kept.txt"]
    os.remove(other_file)
    with selfhost.state.sessions() as db:
        assert samples.count(db, pid) == 0
        assert len(testset.items(db, pid)) == items_before
        assert db.scalar(select(func.count()).select_from(m.CallTag).where(
            m.CallTag.project_id == pid)) == 0
    assert "Sample data" not in owner.get(f"/p/{pid}/calls").text
    # the contract pinned from a removed call stays, its source shown unlinked
    assert items_before >= 1
    ts = owner.get(f"/p/{pid}/testset").text
    assert "(call removed)" in ts and f'href="/p/{pid}/calls/{rows[0].id}"' not in ts
    # a later start does not bring them back
    with pytest.MonkeyPatch.context() as mp:
        for k, v in selfhost.state.env.items():
            mp.setenv(k, v)
        start.prepare(selfhost.state.env)
        assert sample_rows(selfhost) == []
        # a first start cut short before the copy (no marker) copies on the next
        os.remove(samples.marker(selfhost.state.settings.artifact_dir, pid))
        start.prepare(selfhost.state.env)
    assert len(sample_rows(selfhost)) >= 1


def test_copy_samples_without_a_demo_or_project_copies_nothing(tmp_path):
    engine = m.make_engine("sqlite:///%s" % (tmp_path / "c.sqlite3"))
    m.ensure_schema(engine)
    with m.make_session_factory(engine)() as db:
        assert start.copy_samples(db, "nobody@example.com", "demo", str(tmp_path)) == (0, "")
        assert samples.copy_failing_calls(db, "demo", "missing", str(tmp_path)) == 0
    engine.dispose()


# ------------------------------------------------- empty states, both modes

def _signup_app(tmp_path, **kw):
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        allow_signup=True, artifact_dir=str(tmp_path / "art"),
                                        **kw), job_runner=jobs.InlineJobRunner())


def _owner(app):
    b = Browser(app)
    r = b.post("/signup", {"email": "o@example.com", "password": "correct horse battery",
                           "org_name": "Acme"}, form_page="/signup")
    b.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    return b


def test_selfhost_empty_states_link_to_the_push_token(tmp_path):
    b = _owner(_signup_app(tmp_path))
    settings_link = f'href="/p/{b.pid}/settings#tok"'
    for path in (f"/p/{b.pid}/calls", f"/p/{b.pid}/?setup=skip", f"/p/{b.pid}/onboarding"):
        text = b.get(path).text
        assert settings_link in text and "Settings &gt; API tokens" in text, path
        assert "hotato cloud push" in text and f"--project {b.pid}" in text, path
        assert "hotato ui --demo" not in text, path
    assert "hotato cloud push ./monitor-events " in b.get(f"/p/{b.pid}/calls").text


def test_selfhost_empty_states_for_a_viewer_name_the_owner(tmp_path):
    app = _signup_app(tmp_path)
    b = _owner(app)
    # turn the owner into a viewer of the project
    with app.state.sessions() as db:
        org = db.get(m.Project, b.pid).org_id
        mem = db.scalar(select(m.Membership).where(m.Membership.org_id == org))
        mem.role = "viewer"
        db.commit()
    text = b.get(f"/p/{b.pid}/calls").text
    assert "An owner of this project creates the push token" in text
    assert f'href="/p/{b.pid}/settings#tok"' not in text
    ts = b.get(f"/p/{b.pid}/testset").text
    assert "No contracts in the test set" in ts
    assert "press <strong>Add to test set</strong>" not in ts
    assert "can read this project but not change it" in ts
    ov = b.get(f"/p/{b.pid}/?setup=skip").text
    assert "Pull calls now" not in ov


def test_local_ui_empty_states_name_check_demo_and_restart(tmp_path):
    class _NoRun:
        def submit(self, *a, **kw):
            pass

    app, owner = localui.create_local_app(tmp_path / "ws", executor=_NoRun())
    c = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)
    assert c.get(f"{localui.LOGIN_PATH}?token={app.state.local_token}").status_code == 303
    folder = str(Path(localui.DEFAULT_WATCH).resolve().parent)
    pid = owner.project_id
    for path in (f"/p/{pid}/calls", f"/p/{pid}/", f"/p/{pid}/?setup=skip"):
        text = c.get(path).text
        assert "hotato check --demo" in text and "hotato ui --demo" in text, path
        assert folder in text, path
        assert "--token $HOTATO_TOKEN" not in text, path


def test_local_ui_first_run_banner_offers_the_demo(tmp_path, monkeypatch, capsys):
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: None)
    monkeypatch.chdir(tmp_path)
    assert localui.serve(tmp_path / "ws", port=0, open_browser=False) == 0
    err = capsys.readouterr().err
    assert "first run" in err and "hotato ui --demo" in err and "hotato check --demo" in err
    assert str((tmp_path / "ws").resolve()) in err
    assert localui.serve(tmp_path / "ws", port=0, open_browser=False) == 0
    assert "first run" not in capsys.readouterr().err


# ------------------------------------------------- Start free vs. Sign in

def _demo_visitor(tmp_path, allow_signup):
    from hotato.cloud import demoseed
    app = create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                       allow_signup=allow_signup, demo_org="demo",
                                       artifact_dir=str(tmp_path / "art")))
    with app.state.sessions() as db:
        demoseed.seed_demo(db, "demo", app.state.settings.artifact_dir)
        pid = db.scalar(select(m.Project.id).where(m.Project.org_id == "demo"))
    c = TestClient(app, follow_redirects=False)
    assert c.get("/demo").status_code == 303
    return c, pid


def test_start_free_only_when_sign_up_is_open(tmp_path):
    closed, pid = _demo_visitor(tmp_path / "a", False)
    text = closed.get(f"/p/{pid}/").text
    assert 'href="/signup"' not in text and "Start free" not in text
    assert 'href="/login">Sign in</a>' in text
    ts = closed.get(f"/p/{pid}/testset").text
    assert "No contracts in the test set" in ts and "demo workspace is read-only" in ts
    # the writer's instruction is not shown to the read-only demo visitor
    assert "Open a call with a barge-in or talk-over and press" not in ts
    opened, pid = _demo_visitor(tmp_path / "b", True)
    assert 'href="/signup">Start free</a>' in opened.get(f"/p/{pid}/").text


# ------------------------------------------------------------------ the docs

REPO = Path(__file__).resolve().parents[1]
PORT_LINE = "Port 8080 taken? HOTATO_PORT=8081 docker compose up"


def _doc(name):
    return (REPO / name).read_text(encoding="utf-8")


def test_port_hint_sits_next_to_the_docker_command():
    selfhost = _doc("docs/retired/SELF-HOST.md")
    cmd = selfhost.index("docker compose up\n```")
    assert "Port 8080 taken? `HOTATO_PORT=8081 docker compose up`." in selfhost[cmd:cmd + 200]
    header = _doc("docker-compose.yml").split("\nname:", 1)[0]
    assert "# " + PORT_LINE in header


def test_readme_leads_with_compose_up_and_the_laptop_demo():
    readme = _doc("README.md")
    plain = readme.index("\ndocker compose up\n")
    assert plain < readme.index("docker-compose.cloud.yml")
    assert plain < readme.index("hotato ui --demo") < readme.index("docker-compose.cloud.yml")


def test_local_ui_quick_start_is_the_demo():
    doc = _doc("docs/LOCAL-UI.md")
    first = doc.index("```bash")
    assert "hotato ui --demo" in doc[first:doc.index("```", first + 7)]
