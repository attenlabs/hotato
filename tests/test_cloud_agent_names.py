"""hotato cloud, lists show agent names (falling back to the id) and no page shows the
retired stability score. Offline."""

from __future__ import annotations

import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import jobs, queries  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests.test_cloud_callpage import BARGE, PW, SECRET, Browser, event, push  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    a = create_app(Settings.from_env(secret=SECRET, database_url="sqlite://", allow_signup=True,
                                     artifact_dir=str(tmp_path / "art")),
                   probe=lambda p, k: (True, "ok"), job_runner=jobs.InlineJobRunner())
    a.state.agent_lister = lambda provider, key: [{"id": "agent-a", "name": "Front desk"}]
    return a


@pytest.fixture()
def alice(app):
    b = Browser(app)
    r = b.post("/signup", {"email": "alice@example.com", "password": PW, "org_name": "Acme"},
               form_page="/signup")
    b.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    r = b.post(f"/p/{b.pid}/settings/tokens", {"name": "ci"}, form_page=f"/p/{b.pid}/settings")
    b.token = re.search(r"hto_[A-Za-z0-9_\-]+", r.text).group(0)
    with app.state.sessions() as db:
        db.add(m.Connection(project_id=b.pid, provider="vapi",
                            secret_enc=app.state.vault.encrypt("k")))
        db.commit()
    push(b, event("c1", agent_id="agent-a", incidents=[BARGE]), event("c2", agent_id="agent-z"))
    return b


def test_the_calls_list_shows_names_and_falls_back_to_the_id(alice):
    p = f"/p/{alice.pid}"
    page = alice.c.get(f"{p}/calls").text
    assert "Front desk" in page and 'title="agent-a"' in page
    assert re.search(r'<td class="agent" title="agent-z">agent-z<', page)      # no name: the id
    assert '<option value="agent-a" >Front desk</option>' in page or \
        re.search(r'<option value="agent-a"[^>]*>Front desk</option>', page)


def test_the_overview_alerts_and_call_page_show_names_too(alice, app):
    p = f"/p/{alice.pid}"
    assert "Front desk" in alice.c.get(f"{p}/").text
    with app.state.sessions() as db:
        pk = db.scalar(select(m.Call.id).where(m.Call.call_id == "c1"))
    assert "Front desk" in alice.c.get(f"{p}/calls/{pk}").text


def test_a_platform_that_cannot_be_listed_leaves_ids(app, alice):
    def boom(provider, key):
        raise ValueError("platform down")
    app.state.agent_lister = boom
    page = alice.c.get(f"/p/{alice.pid}/calls").text
    assert "Front desk" not in page and ">agent-a<" in page


def test_no_page_shows_the_retired_stability_score(alice, app):
    p = f"/p/{alice.pid}"
    r = alice.post(f"{p}/onboarding/connection", {"provider": "retell", "api_key": "k"},
                   form_page=f"{p}/onboarding")
    assert r.status_code == 303
    pages = [f"{p}/", f"{p}/agents", f"{p}/agents/vapi/agent-a", f"{p}/onboarding?provider=vapi",
             f"{p}/calls", f"{p}/alerts", f"{p}/trends"]
    for path in pages:
        text = alice.c.get(path).text
        assert alice.c.get(path).status_code == 200, path
        assert "tability" not in text, path
        assert "Pass rate, 7 days" not in text, path


def test_the_overview_tile_counts_calls_without_a_critical_incident(app, alice):
    with app.state.sessions() as db:
        ov = queries.overview(db, alice.pid)
    assert "score_per_day" not in ov and "avg_score_7d" not in ov
    assert ov["critical_free_7d"] == 0.5          # c2 clean, c1 has a critical talk-over
    assert len(ov["critical_free_per_day"]) == 7
    assert 50.0 in ov["critical_free_per_day"]
