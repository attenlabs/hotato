"""The project sidebar: grouped navigation every project page shares.

Groups and entries are fixed here; whether an entry shows is decided per
request (the viewer's role, plans on or off, the read-only demo) and, for a
page a build field has not shipped yet, by a flag the owning field turns on in
its own module: each area module may define ``NAV_PAGES``, a set of entry keys
whose pages exist (callroutes, reviewroutes, alertroutes, simroutes,
teamroutes, billingroutes, web). An entry with ``flag`` set shows only when its
key is in one of those sets; an entry with ``hide_when`` hides once that key is.

The header beside the sidebar holds the project switcher, the agent switcher
and the help menu (:func:`help_links`).
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

# Modules whose NAV_PAGES turn flagged entries on (each owned by one field).
FLAG_MODULES = ("web", "callroutes", "reviewroutes", "alertroutes", "simroutes",
                "teamroutes", "billingroutes")


@dataclass(frozen=True)
class Entry:
    key: str                     # matches the page's ``section``
    label: str
    path: str                    # under /p/{pid}, or absolute when ``org_path``
    flag: bool = False           # shows only once its field turns ``key`` on
    hide_when: Optional[str] = None
    org_path: bool = False       # an organisation page: path takes {org}
    show: Optional[Callable] = None   # show(request, ctx) -> bool


def _plans_owner(request, ctx) -> bool:
    return bool(request.app.state.settings.plans and ctx is not None and ctx.is_owner)


def _owner_not_demo(request, ctx) -> bool:
    from .deps import is_demo
    return bool(ctx is not None and ctx.is_owner and not is_demo(request))


def _auditor_not_demo(request, ctx) -> bool:
    from .deps import is_demo
    return bool(ctx is not None and ctx.role in ("owner", "auditor") and not is_demo(request))


GROUPS: Tuple[Tuple[str, Tuple[Entry, ...]], ...] = (
    ("Monitor", (
        Entry("overview", "Overview", "/"),
        Entry("calls", "Calls", "/calls"),
        Entry("agents", "Agents", "/agents"),
        Entry("trends", "Trends", "/trends"),
        Entry("dashboards", "Dashboards", "/dashboards", flag=True),
        Entry("alerts", "Alerts", "/alerts"),
        Entry("issues", "Issues", "/issues", flag=True),
    )),
    ("Test", (
        Entry("scenarios", "Scenarios", "/scenarios"),
        Entry("tests", "Runs", "/tests"),
        Entry("testset", "Test set", "/testset"),
        Entry("review", "Review", "/review"),
    )),
    ("Configure", (
        Entry("metrics", "Metrics", "/metrics", flag=True),
        Entry("evaluators", "Evaluators", "/evaluators", hide_when="metrics"),
        Entry("integrations", "Integrations", "/integrations", flag=True),
        Entry("settings", "Settings", "/settings"),
    )),
    ("Organisation", (
        Entry("billing", "Billing", "/billing?org={org}", org_path=True, show=_plans_owner),
        Entry("security", "Security", "/orgs/{org}/security", org_path=True,
              show=_owner_not_demo),
        Entry("audit", "Audit log", "/orgs/{org}/audit", org_path=True, show=_auditor_not_demo),
    )),
)


def pages_on() -> frozenset:
    """Every entry key a field has turned on (the union of NAV_PAGES)."""
    on: set = set()
    for name in FLAG_MODULES:
        try:
            mod = importlib.import_module(f"{__package__}.{name}")
        except ImportError:
            continue
        on |= set(getattr(mod, "NAV_PAGES", ()) or ())
    return frozenset(on)


def groups(request, ctx, project, org, section: Optional[str] = None) -> List[dict]:
    """The sidebar for one page: [{"label", "items": [{"key", "label", "href",
    "current"}]}], groups with no visible entry left out."""
    from urllib.parse import quote

    on = pages_on()
    out = []
    for label, entries in GROUPS:
        items = []
        for e in entries:
            if e.flag and e.key not in on:
                continue
            if e.hide_when and e.hide_when in on:
                continue
            if e.show is not None and not e.show(request, ctx):
                continue
            if e.org_path:
                href = e.path.format(org=quote(str(org.id), safe=""))
            else:
                href = f"/p/{project.id}{e.path}"
            items.append({"key": e.key, "label": e.label, "href": href,
                          "current": e.key == section})
        if items:
            out.append({"label": label, "items": items})
    return out


# The help menu in the header: (label, href). Contact is the operator's billing
# address when one is set (HOTATO_CLOUD_BILLING_EMAIL), else the project's
# public issue tracker.
HELP_LINKS = (
    ("Documentation", "https://hotato.dev/docs/"),
    ("Changelog", "https://hotato.dev/changelog"),
)
ISSUES_URL = "https://github.com/attenlabs/hotato/issues"


def help_links(settings) -> List[Tuple[str, str]]:
    from urllib.parse import quote

    links = list(HELP_LINKS)
    email = getattr(settings, "billing_email", "") or ""
    links.append(("Contact", "mailto:" + quote(email, safe="@") if "@" in email else ISSUES_URL))
    return links


AGENT_SWITCH_MAX = 12   # agents the header's switcher lists, most recent call first


def agent_links(db, project) -> List[dict]:
    """The header's agent switcher: [{"label", "href"}] for the agents with
    the project's most recent calls (names from agents.display_name)."""
    from sqlalchemy import func, select

    from . import agents
    from . import db as m

    rows = db.execute(select(m.Call.stack, m.Call.agent_id, func.max(m.Call.ts).label("last"))
                      .where(m.Call.project_id == project.id)
                      .group_by(m.Call.stack, m.Call.agent_id)
                      .order_by(func.max(m.Call.ts).desc())
                      .limit(AGENT_SWITCH_MAX)).all()
    out = []
    for stack, aid, _last in rows:
        ref = agents.ref(aid)
        out.append({"label": agents.display_name(db, project, stack, ref),
                    "platform": stack, "href": f"/p/{project.id}/agents/{stack}/{ref}"})
    return out
