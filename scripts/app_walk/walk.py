#!/usr/bin/env python3
"""Walk the hosted console in a browser and screenshot it, offline.

Three steps, each its own subcommand, all on one state directory (``--state``):

  walk.py seed  --state DIR            the bundled example organisation (two
                                       projects, scored calls, alerts, test runs)
                                       plus an owner account that can change it
  walk.py serve --state DIR --port N   the console on 127.0.0.1:N, with every
                                       non-loopback connection refused
  walk.py shoot --state DIR --port N --out DIR [--widths 1280,390] [--pages ...]
                                       sign in, open each page at each width,
                                       save a full-page PNG per page and width

Run it from a checkout with ``PYTHONPATH=src`` and a Python that has the cloud
extra and Playwright (``pip install 'hotato[cloud]' playwright`` and
``playwright install chromium``). Nothing leaves the machine: the seed uses the
recordings shipped with hotato, and ``serve`` blocks DNS and connections to
anything but loopback.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import time

OWNER = "walk-owner@example.com"
PASSWORD = "walk-password-0123"
ORG = "walk-example"

# (name, path under the first project; "{pid}" and "{org}" are filled in)
PAGES = (
    ("overview", "/p/{pid}/"),
    ("calls", "/p/{pid}/calls"),
    ("call", "{first_call}"),
    ("agents", "/p/{pid}/agents"),
    ("trends", "/p/{pid}/trends"),
    ("alerts", "/p/{pid}/alerts"),
    ("scenarios", "/p/{pid}/scenarios"),
    ("runs", "/p/{pid}/tests"),
    ("testset", "/p/{pid}/testset"),
    ("review", "/p/{pid}/review"),
    ("evaluators", "/p/{pid}/evaluators"),
    ("settings", "/p/{pid}/settings"),
    ("billing", "/billing?org={org}"),
    ("not-found", "/p/000000000000000000000000/calls"),
)


def _env(state: str, port: int = 0) -> None:
    os.makedirs(state, exist_ok=True)
    os.environ.setdefault("HOTATO_CLOUD_SECRET", "app-walk-secret-0123456789abcdef")
    os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(os.path.abspath(state), "walk.sqlite3")
    os.environ["HOTATO_CLOUD_ARTIFACT_DIR"] = os.path.join(os.path.abspath(state), "artifacts")
    os.environ["HOTATO_CLOUD_MAIL_OUTBOX"] = os.path.join(os.path.abspath(state), "outbox")
    os.environ.setdefault("HOTATO_CLOUD_PLANS", "1")
    os.environ.setdefault("HOTATO_CLOUD_SECURE_COOKIES", "0")
    if port:
        os.environ.setdefault("HOTATO_CLOUD_PUBLIC_URL", f"http://127.0.0.1:{port}")


def _offline() -> None:
    """Refuse DNS and connections to anything but loopback, for this process."""
    real_gai, real_connect = socket.getaddrinfo, socket.socket.connect
    local = (None, "127.0.0.1", "localhost", "::1", "0.0.0.0")

    def gai(host, *a, **kw):
        if host in local:
            return real_gai(host, *a, **kw)
        raise socket.gaierror(socket.EAI_NONAME, f"app walk: no DNS for {host}")

    def connect(self, addr):
        if self.family in (socket.AF_INET, socket.AF_INET6) and addr[0] not in local:
            raise OSError(f"app walk: outbound connection to {addr[0]} refused")
        return real_connect(self, addr)

    socket.getaddrinfo = gai
    socket.socket.connect = connect


def seed(state: str) -> int:
    _env(state)
    _offline()
    from sqlalchemy import select

    from hotato.cloud import db as m
    from hotato.cloud.demoseed import seed_demo
    from hotato.cloud.web import _create_account

    engine = m.make_engine(os.environ["DATABASE_URL"])
    m.ensure_schema(engine)
    with m.make_session_factory(engine)() as db:
        out = seed_demo(db, ORG, os.environ["HOTATO_CLOUD_ARTIFACT_DIR"])
        user = db.scalars(select(m.User).where(m.User.email == OWNER)).first()
        if user is None:
            user = _create_account(db, OWNER, PASSWORD)
        if not db.scalars(select(m.Membership).where(
                m.Membership.org_id == out["org_id"], m.Membership.user_id == user.id)).first():
            db.add(m.Membership(org_id=out["org_id"], user_id=user.id, role="owner"))
        db.commit()
    print(f"app walk: seeded {out['projects']} projects, {out['calls']} calls; "
          f"owner {OWNER}")
    return 0


def serve(state: str, port: int) -> int:
    _env(state, port)
    _offline()
    from hotato.cloud.cli import main
    return main(["serve", "--host", "127.0.0.1", "--port", str(port)])


def _wait(port: int, timeout: float = 60) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.5)
    raise SystemExit(f"app walk: nothing listening on 127.0.0.1:{port}")


def shoot(state: str, port: int, out: str, widths, only) -> int:
    _env(state, port)
    import re

    from playwright.sync_api import sync_playwright
    from sqlalchemy import select

    from hotato.cloud import db as m

    engine = m.make_engine(os.environ["DATABASE_URL"])
    with m.make_session_factory(engine)() as db:
        user = db.scalars(select(m.User).where(m.User.email == OWNER)).one()
        mem = db.scalars(select(m.Membership).where(m.Membership.user_id == user.id)).first()
        org = db.get(m.Org, mem.org_id)
        proj = db.scalars(select(m.Project).where(m.Project.org_id == org.id)
                          .order_by(m.Project.name)).first()
        call = db.scalars(select(m.Call).where(m.Call.project_id == proj.id,
                                               m.Call.audio_path.is_not(None))
                          .order_by(m.Call.ts.desc())).first()
        fill = {"pid": proj.id, "org": org.id,
                "first_call": f"/p/{proj.id}/calls/{call.id}" if call else f"/p/{proj.id}/calls"}
    _wait(port)
    base = f"http://127.0.0.1:{port}"
    os.makedirs(out, exist_ok=True)
    shots = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for width in widths:
            ctx = browser.new_context(viewport={"width": width, "height": 900},
                                      device_scale_factor=1)
            page = ctx.new_page()
            page.goto(base + "/login")
            page.fill("input[name=email]", OWNER)
            page.fill("input[name=password]", PASSWORD)
            page.click("form[action='/login'] button[type=submit]")
            page.wait_for_load_state("networkidle")
            for name, path in PAGES:
                if only and name not in only:
                    continue
                url = base + path.format(**fill)
                resp = page.goto(url)
                page.wait_for_load_state("networkidle")
                file = os.path.join(out, f"{name}-{width}.png")
                page.screenshot(path=file, full_page=True)
                shots.append((name, width, resp.status if resp else 0, file))
                if width < 600 and name == "calls":   # the Menu button opens the sidebar
                    btn = page.locator("[data-nav-toggle]")
                    if btn.count():
                        btn.click()
                        file = os.path.join(out, f"{name}-{width}-menu.png")
                        page.screenshot(path=file, full_page=False)
                        shots.append((name + "-menu", width, 200, file))
            ctx.close()
        browser.close()
    for name, width, status, file in shots:
        print(f"{status}\t{width}\t{name}\t{file}")
    bad = [s for s in shots if s[2] >= 500 or (s[2] >= 400 and not re.match("not-found", s[0]))]
    return 1 if bad else 0


def oneapp(state: str, port: int, out: str) -> int:
    """Check the console behaves as one application, and record it: walk every
    sidebar entry by clicking it, then Back through all of them and Forward
    once, then the command palette, the drawer, the modal and a toast. Passes
    when no step loads a new document (the header and sidebar are the same DOM
    nodes throughout), every step asked the server for a partial, and the
    address, title and current sidebar entry follow each step. Writes
    oneapp.json and the browser's video (oneapp-*.webm) into ``out``."""
    import json
    import shutil

    from playwright.sync_api import sync_playwright

    _env(state, port)
    _wait(port)
    base = f"http://127.0.0.1:{port}"
    os.makedirs(out, exist_ok=True)
    vid = os.path.join(out, "_video")
    checks, partials, documents = [], [], []

    def check(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    with sync_playwright() as pw:
        browser = pw.chromium.launch()            # headless: no window on any screen
        ctx = browser.new_context(viewport={"width": 1280, "height": 800},
                                  record_video_dir=vid, record_video_size={"width": 1280, "height": 800})
        page = ctx.new_page()
        page.goto(base + "/login")
        page.fill("input[name=email]", OWNER)
        page.fill("input[name=password]", PASSWORD)
        page.click("form[action='/login'] button[type=submit]")
        page.wait_for_load_state("networkidle")
        if not page.query_selector("#sidenav"):        # the project list: open the first
            page.click("main a[href^='/p/']")
            page.wait_for_selector("#sidenav")

        def on_request(req):
            if req.resource_type == "document":
                documents.append(req.url)
            elif req.headers.get("x-hotato-partial") == "1":
                partials.append(req.url)
        page.on("request", on_request)
        documents.clear()
        page.evaluate("""() => {
            document.querySelector('header.top').dataset.walkMark = 'shell';
            document.getElementById('sidenav').dataset.walkMark = 'shell';
        }""")
        entries = page.eval_on_selector_all(
            "#sidenav a[href^='/p/']",
            "els => els.map(a => ({key: a.pathname.split('/')[3] || 'overview',"
            " path: a.getAttribute('href'), href: a.href, label: a.textContent.trim()}))")
        visited = []
        for e in entries + entries[:1]:
            before = len(partials)
            page.click(f"#sidenav a[href='{e['path']}']")
            page.wait_for_function(
                "k => document.getElementById('main').dataset.section === k "
                "&& !document.getElementById('main').hasAttribute('aria-busy')", arg=e["key"])
            page.wait_for_timeout(250)
            cur = page.eval_on_selector("#sidenav a[aria-current=page]",
                                     "a => a.pathname.split('/')[3] || 'overview'")
            want = page.eval_on_selector("#main", "m => m.dataset.title")
            check(f"click {e['label']}", page.url == e["href"] and cur == e["key"]
                  and len(partials) > before and page.title() == want,
                  f"url={page.url} current={cur} title={page.title()}")
            visited.append(e)
        marks = page.evaluate("""() => [document.querySelector('header.top').dataset.walkMark,
                                       document.getElementById('sidenav').dataset.walkMark]""")
        check("shell nodes kept through every click", marks == ["shell", "shell"], str(marks))
        for e in reversed(visited[:-1]):
            page.go_back()
            page.wait_for_function(
                "k => document.getElementById('main').dataset.section === k "
                "&& !document.getElementById('main').hasAttribute('aria-busy')", arg=e["key"])
            check(f"back to {e['label']}", page.url == e["href"], page.url)
        page.go_forward()
        page.wait_for_function("k => document.getElementById('main').dataset.section === k",
                               arg=visited[1]["key"])
        check("forward", page.url == visited[1]["href"], page.url)
        page.wait_for_timeout(300)
        # the command palette
        page.keyboard.press("Control+k")
        page.wait_for_selector("#palette[open]")
        page.keyboard.type("trends")
        page.wait_for_timeout(300)
        page.keyboard.press("Enter")
        page.wait_for_function("() => document.getElementById('main').dataset.section === 'trends'")
        check("palette opens Trends", page.url.endswith("/trends"), page.url)
        page.wait_for_timeout(300)
        # a call in the drawer, then in a modal, then a toast
        page.click("#sidenav a[href$='/calls']")
        page.wait_for_function("() => document.getElementById('main').dataset.section === 'calls'")
        href = page.eval_on_selector("#main a[href*='/calls/']", "a => a.href")
        page.evaluate("h => hotato.drawer.open(h)", href)
        page.wait_for_selector("#drawer.open #drawer-body h1")
        page.wait_for_timeout(500)
        check("drawer shows a call", "Call" in page.inner_text("#drawer-body h1"),
              page.inner_text("#drawer-title"))
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        page.evaluate("h => hotato.modal.open(h)", href)
        page.wait_for_selector("#modal[open] #modal-body h1")
        page.wait_for_timeout(500)
        check("modal shows a call", page.is_visible("#modal-body h1"))
        page.keyboard.press("Escape")
        page.evaluate("() => hotato.toast('Saved')")
        page.wait_for_selector(".toast")
        page.wait_for_timeout(600)
        check("toast shows", page.inner_text(".toast") == "Saved")
        check("no document load after sign-in", not documents, " ".join(documents))
        # every URL still renders standalone
        for e in entries:
            r = page.request.get(e["href"])
            check(f"standalone {e['label']}", r.status == 200 and "<!doctype html>" in r.text().lower()[:40])
        video = page.video.path() if page.video else ""
        ctx.close()
        browser.close()
    if video and os.path.exists(video):
        shutil.move(video, os.path.join(out, "oneapp-walk.webm"))
        shutil.rmtree(vid, ignore_errors=True)
    ok = all(c["ok"] for c in checks)
    with open(os.path.join(out, "oneapp.json"), "w", encoding="utf-8") as fh:
        json.dump({"ok": ok, "partial_requests": len(partials), "document_loads": documents,
                   "checks": checks}, fh, indent=2)
    for c in checks:
        print(("PASS " if c["ok"] else "FAIL ") + c["check"] + ("" if c["ok"] else "  " + c["detail"]))
    print(f"partial requests: {len(partials)}; document loads after sign-in: {len(documents)}")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("seed", "serve", "shoot", "oneapp"):
        p = sub.add_parser(name)
        p.add_argument("--state", required=True)
        if name != "seed":
            p.add_argument("--port", type=int, default=18431)
        if name in ("shoot", "oneapp"):
            p.add_argument("--out", required=True)
        if name == "shoot":
            p.add_argument("--widths", default="1280,390")
            p.add_argument("--pages", default="", help="comma-separated page names; empty = all")
    a = ap.parse_args(argv)
    if a.cmd == "seed":
        return seed(a.state)
    if a.cmd == "serve":
        return serve(a.state, a.port)
    if a.cmd == "oneapp":
        return oneapp(a.state, a.port, a.out)
    return shoot(a.state, a.port, a.out, [int(w) for w in a.widths.split(",") if w],
                 {x for x in a.pages.split(",") if x})


if __name__ == "__main__":
    sys.exit(main())
