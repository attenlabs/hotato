"""The app shell (field F0): the grouped sidebar, the header's project, agent
and help menus, field flags turning sidebar entries on, the per-field static
files, the settings sections and the error page."""

from __future__ import annotations

import re

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy", minversion="2.0")

from hotato.cloud import agents, assets, nav, settingsroutes  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from tests.test_cloud_monitor import Browser, add_member, make_app  # noqa: E402


def _nav(html: str) -> str:
    return html.split('<nav class="main"', 1)[1].split("</nav>", 1)[0]


def _labels(html: str):
    return re.findall(r">([A-Za-z ]+)</a>", _nav(html))


@pytest.fixture
def app():
    return make_app(plans=True)


@pytest.fixture
def owner(app):
    return Browser(app).signup("owner@example.com")


def test_sidebar_groups_and_current_entry(owner):
    p = f"/p/{owner.pid}"
    page = owner.c.get(f"{p}/alerts").text
    assert re.findall(r'class="navh">([A-Za-z ]+)<', _nav(page)) == [
        "Monitor", "Test", "Configure", "Organisation"]
    assert f'<a href="{p}/alerts" aria-current="page">Alerts</a>' in page
    assert page.count('aria-current="page"') == 1
    # entries no field has shipped stay out of the sidebar
    for label in ("Dashboards", "Issues", "Metrics", "Integrations"):
        assert label not in _labels(page)
    assert "Evaluators" in _labels(page)


def test_a_viewer_sees_no_organisation_group(app, owner):
    viewer = add_member(app, owner.org_id, "v@example.com", "viewer")
    page = viewer.c.get(f"/p/{owner.pid}/calls").text
    assert "Organisation" not in _nav(page)
    assert "Billing" not in _labels(page) and "Audit log" not in _labels(page)


def test_a_field_flag_turns_an_entry_on_and_hide_when_retires_one(owner, monkeypatch):
    from hotato.cloud import alertroutes, web
    monkeypatch.setattr(alertroutes, "NAV_PAGES", {"issues"}, raising=False)
    monkeypatch.setattr(web, "NAV_PAGES", {"metrics"}, raising=False)
    labels = _labels(owner.c.get(f"/p/{owner.pid}/calls").text)
    assert "Issues" in labels and "Metrics" in labels
    assert "Evaluators" not in labels              # Metrics replaces it
    assert labels.index("Alerts") < labels.index("Issues") < labels.index("Scenarios")


def test_header_menus_list_projects_agents_and_help(app, owner):
    p = f"/p/{owner.pid}"
    with app.state.sessions() as db:
        org = db.get(m.Org, owner.org_id)
        db.add(m.Project(org_id=org.id, name="Second line"))
        db.add(m.Call(project_id=owner.pid, call_id="c1", stack="vapi", agent_id="asst-1",
                      ts=m.utcnow(), scored_at=m.utcnow(), duration_s=10.0, score=None,
                      incidents=[], alerts_fired=[], n_incidents=0, timeline={}))
        db.commit()
    agents.remember_names(owner.pid, "vapi", [{"id": "asst-1", "name": "Front desk"}])
    page = owner.c.get(f"{p}/calls").text
    header = page.split("<header", 1)[1].split("</header>", 1)[0]
    assert "Second line" in header and 'href="/">All projects</a>' in header
    assert f'href="{p}/agents/vapi/asst-1">Front desk' in header
    assert 'href="https://hotato.dev/docs/">Documentation</a>' in header
    assert "data-nav-toggle" in header                  # the Menu button for a phone
    assert "Switch project" in _nav(page)


def test_help_contact_uses_the_billing_address_when_set():
    class S:
        billing_email = "help@example.com"
    assert ("Contact", "mailto:help@example.com") in nav.help_links(S())
    S.billing_email = ""
    assert ("Contact", nav.ISSUES_URL) in nav.help_links(S())


def test_field_static_files_are_served_and_linked_only_with_content(owner, monkeypatch):
    c = owner.c
    r = c.get("/static/f1.css")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/css")
    assert c.get("/static/f3.js").headers["content-type"].startswith("application/javascript")
    for bad in ("/static/nope.css", "/static/f1.txt", "/static/..%2Fapp.py", "/static/.f1.css"):
        assert c.get(bad).status_code == 404, bad
    assert c.get("/static/hotato.css").status_code == 200   # the named files keep their routes
    page = c.get(f"/p/{owner.pid}/calls").text
    assert "/static/f1.css" not in page                      # header comment only
    assert assets.has_content("/* x */\n.a{color:red}") and not assets.has_content("// only\n")
    monkeypatch.setitem(owner.app.state.templates.globals, "field_assets",
                        lambda: assets.Assets(css=("f2.css",), js=("f2.js",)))
    page = c.get(f"/p/{owner.pid}/calls").text
    assert '<link rel="stylesheet" href="/static/f2.css">' in page
    assert '<script src="/static/f2.js"></script>' in page


def test_settings_sections_menu_and_a_field_section(owner, monkeypatch):
    p = f"/p/{owner.pid}"
    page = owner.c.get(f"{p}/settings").text
    menu = page.split('class="secmenu"', 1)[1].split("</nav>", 1)[0]
    assert re.findall(r'href="#([a-z]+)">', menu) == ["gen", "con", "monitor", "mem", "tok", "del"]
    for anchor in ("gen", "con", "mem", "tok", "del"):
        assert f'id="{anchor}"' in page
    assert 'id="monitor"' in page
    # each section is its own card: none sits inside another
    secs = page.split('<div class="secs">', 1)[1]
    depth = 0
    for tag in re.findall(r"</?section\b", secs):
        depth += -1 if tag.startswith("</") else 1
        assert depth in (0, 1)
    assert depth == 0
    assert f'href="/billing?org={owner.org_id}">Billing</a>' in page   # the General section
    monkeypatch.setattr(settingsroutes, "SECTIONS", list(settingsroutes.SECTIONS))
    settingsroutes.add_section(settingsroutes.Section(
        "extra", "Extra", "monitor", "settings_monitor.html"), before="members")
    keys = [s.key for s in settingsroutes.SECTIONS]
    assert keys.index("extra") == keys.index("members") - 1


def test_settings_hides_delete_from_a_member(app, owner):
    member = add_member(app, owner.org_id, "mem@example.com", "member")
    page = member.c.get(f"/p/{owner.pid}/settings").text
    assert 'href="#del"' not in page and "Delete this project" not in page


def test_error_page_names_the_request_and_links_home(owner):
    r = owner.c.get("/p/000000000000000000000000/calls")
    assert r.status_code == 404
    assert 'class="card errpage"' in r.text and 'href="/"' in r.text
    rid = r.headers["X-Request-ID"]
    assert rid and rid in r.text


# ------------------------------------------------ in-place navigation

PARTIAL = {"X-Hotato-Partial": "1"}


def test_a_partial_request_gets_only_the_main_block(owner):
    p = f"/p/{owner.pid}"
    r = owner.c.get(f"{p}/calls", headers=PARTIAL)
    assert r.status_code == 200 and r.headers["Vary"] == "X-Hotato-Partial"
    body = r.text.strip()
    assert body.startswith('<main id="main"') and body.endswith("</main>")
    assert "<html" not in body and '<nav class="main"' not in body and "<header" not in body
    assert f'data-shell="{owner.pid}"' in body and 'data-section="calls"' in body
    assert 'data-title="Calls' in body and 'data-wrap="wide"' in body


def test_every_page_still_answers_a_full_page_without_the_header(owner):
    p = f"/p/{owner.pid}"
    for path in ("/", "/calls", "/agents", "/trends", "/alerts", "/scenarios", "/tests",
                 "/testset", "/review", "/evaluators", "/settings"):
        full = owner.c.get(f"{p}{path}")
        assert full.status_code == 200, path
        assert full.text.lstrip().lower().startswith("<!doctype html>"), path
        assert '<nav class="main"' in full.text and 'id="palette"' in full.text, path
        part = owner.c.get(f"{p}{path}", headers=PARTIAL).text.strip()
        assert part.startswith('<main id="main"'), path


def test_a_page_outside_the_shell_answers_in_full_even_when_asked_for_a_partial(owner):
    r = owner.c.get(f"/billing?org={owner.org_id}", headers=PARTIAL)
    assert r.status_code == 200 and "<html" in r.text
    r = owner.c.get("/account", headers=PARTIAL)
    assert "<html" in r.text


def test_the_shell_script_ships_the_runtime_and_primitives(owner):
    js = owner.c.get("/static/app.js").text
    for name in ("hotato.onPage", "h.navigate", "h.drawer", "h.modal", "h.toast", "h.palette",
                 "X-Hotato-Partial", "popstate", "pushState"):
        assert name in js, name
