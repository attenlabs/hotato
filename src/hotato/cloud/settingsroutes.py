"""The project settings page: one page of sections with a side menu.

The sections are a registry (:data:`SECTIONS`): each is an anchor, a menu
label, its own template (settings_<key>.html) and who sees it. A build field
adds a section by calling :func:`add_section` from its own module, at import,
with a template of its own; settings.html and this module need no edit. Every
section stays on the one page, so a form that posts back to the settings page
lands on the section it came from by its anchor.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from . import (
    connections,
)
from . import db as m
from .deps import (
    PROJECT_ROLES,
    ROLES,
    TOKEN_SCOPES,
    ProjectCtx,
    base_ctx,
    get_db,
    project_ctx,
    render,
    require_user,
)
from .web import _monitor_settings

router = APIRouter()


@dataclass(frozen=True)
class Section:
    key: str
    label: str
    anchor: str                           # the element id the menu links to
    template: str
    show: Optional[Callable] = None       # show(ctx) -> bool; None shows it to all


SECTIONS: List[Section] = [
    Section("general", "General", "gen", "settings_general.html"),
    Section("connections", "Connections", "con", "settings_connections.html"),
    Section("monitor", "Monitor", "monitor", "settings_monitor.html"),
    Section("members", "Members", "mem", "settings_members.html"),
    Section("tokens", "API tokens", "tok", "settings_tokens.html"),
    Section("danger", "Delete project", "del", "settings_danger.html",
            show=lambda ctx: ctx.is_owner),
]


def add_section(section: Section, *, before: Optional[str] = None) -> None:
    """Add a section to the settings page (a second add of the same key
    replaces it), before the section ``before``, else before Delete."""
    SECTIONS[:] = [x for x in SECTIONS if x.key != section.key]
    keys = [x.key for x in SECTIONS]
    at = keys.index(before) if before in keys else keys.index("danger")
    SECTIONS.insert(at, section)


def sections_for(ctx) -> List[Section]:
    return [x for x in SECTIONS if x.show is None or x.show(ctx)]


def org_links(request, ctx, org) -> List[Tuple[str, str]]:
    """The workspace pages the General section links to, for this viewer."""
    from urllib.parse import quote

    from .deps import is_demo

    oid = quote(str(org.id), safe="")
    out = []
    if request.app.state.settings.plans and ctx.is_owner:
        out.append(("Billing", f"/billing?org={oid}"))
    if ctx.is_owner and not is_demo(request):
        out.append(("Security", f"/orgs/{oid}/security"))
    if ctx.role in ("owner", "auditor") and not is_demo(request):
        out.append(("Audit log", f"/orgs/{oid}/audit"))
    return out


# ------------------------------------------------------------------- settings

def _settings_ctx(request, ctx, user, db, **extra):
    from .teamroutes import TOKEN_EXPIRY_DAYS

    members = db.execute(select(m.Membership, m.User).join(m.User, m.User.id == m.Membership.user_id)
                         .where(m.Membership.org_id == ctx.org.id).order_by(m.User.email)).all()
    tokens = db.scalars(select(m.ApiToken).where(m.ApiToken.project_id == ctx.project.id)
                        .order_by(m.ApiToken.created_at.desc())).all()
    conns = {c.provider: c for c in db.scalars(select(m.Connection).where(
        m.Connection.project_id == ctx.project.id))}
    proles = dict(db.execute(select(m.ProjectRole.user_id, m.ProjectRole.role)
                             .where(m.ProjectRole.project_id == ctx.project.id)).all())
    return base_ctx(request, ctx, user, db, "settings", members=members, tokens=tokens, conns=conns,
                 project_roles=proles, roles=ROLES, project_role_choices=PROJECT_ROLES,
                 token_scopes=TOKEN_SCOPES, token_expiry=TOKEN_EXPIRY_DAYS, now=m.utcnow(),
                 query_tokens=request.app.state.settings.query_tokens,
                 delete_grace_days=request.app.state.settings.delete_grace_days,
                 providers=connections.PROVIDERS, key_hints=connections.KEY_HINTS, base_url=str(request.base_url).rstrip("/"),
                 new_token=None, invite_link=None, error=None,
                 settings_sections=sections_for(ctx), settings_org_links=org_links,
                 **{**_monitor_settings(request, db, ctx), **extra})


@router.get("/p/{pid}/settings")
def settings(request: Request, ctx: ProjectCtx = Depends(project_ctx),
             user=Depends(require_user), db: DbSession = Depends(get_db)):
    return render(request, "settings.html", **_settings_ctx(request, ctx, user, db))
