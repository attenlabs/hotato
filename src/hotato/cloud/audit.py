"""The append-only audit log of a workspace: sign-ins, sign-outs and data actions.

Every entry is one ``AuditEvent`` row. Entries are numbered per workspace
(``seq`` from 1) and chained: ``hash`` is SHA-256 over the entry's fields and
the previous entry's hash, so an edited, removed or reordered entry shows up in
``verify``. Rows are never updated or deleted: the ORM refuses it here, and the
database refuses it with triggers (db.py), so retention never touches them.

What is recorded, by ``AuditMiddleware`` (installed once in app.py, so every
route present and future is covered without touching it):

- ``auth.sign_in`` (password, email link, sign-up, invite, SSO), ``auth.sign_in_failed``
  and ``auth.sign_out``, once per workspace the account belongs to;
- every successful write (POST, PUT, PATCH, DELETE) as ``<module>.<route>``
  with the route's path parameters (never the body: it can hold keys);
- downloads of recordings, bundles and exports.

Machine ingest (events, test runs, transcripts, webhooks, OTLP) is high volume
and is left out unless ``HOTATO_CLOUD_AUDIT_INGEST=true``. A demo session is
read-only and records nothing.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs

from sqlalchemy import event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession
from sqlalchemy.orm import object_session
from starlette.concurrency import run_in_threadpool

from . import db as m
from .security import sha256_hex

log = logging.getLogger(__name__)

WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
FIELDS = ("seq", "at", "actor_kind", "actor_id", "actor_label", "action", "target",
          "status", "ip", "user_agent", "prev_hash", "hash")
PII_FIELDS = ("ip", "actor_label", "user_agent")
EXPORT_FIELDS = FIELDS + ("pii_commit", "pseudonymised")
# Sign-in routes and what each one is called in the log.
_SIGN_IN = (
    (re.compile(r"^/login$"), "password"),
    (re.compile(r"^/auth/email$"), "email_link"),
    (re.compile(r"^/signup$"), "signup"),
    (re.compile(r"^/invite/[^/]+$"), "invite"),
    (re.compile(r"^/login/mfa$"), "mfa"),
)
_INGEST = re.compile(r"^/api/v1/projects/[^/]+/(events|testruns|calls/.+/transcript)$"
                     r"|^/p/[^/]+/ingest/|^/v1/traces$")
_DOWNLOAD = re.compile(r"/audio$|\.zip$|/export(\.[a-z]+)?$|/audit\.(jsonl|csv|ndjson)$"
                       r"|^/api/v1/orgs/[^/]+/audit$|^/account/export\.json$")
# oidc.py and scim.py write their own entries
_SKIP = re.compile(r"^/(static/|health(z)?$|sso$|sso/|scim/)")
MAX_FORM = 64 * 1024
APPEND_TRIES = 8


class AuditError(RuntimeError):
    pass


# ------------------------------------------------------------- append-only

@event.listens_for(m.AuditEvent, "before_update")
def _no_update(*_a) -> None:
    raise AuditError("audit_events is append-only")


@event.listens_for(m.AuditEvent, "before_delete")
def _no_delete(*_a) -> None:
    raise AuditError("audit_events is append-only")


def _canonical(fields: Dict[str, Any]) -> str:
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=str)


def _digest(org_id: str, row: Dict[str, Any]) -> str:
    """Over the stored row. An entry with a ``pii_commit`` (written since
    personal-data retention) stores its personal fields as "" and is bound to
    them through the commitment instead."""
    body = {k: row[k] for k in FIELDS if k != "hash"}
    body["org_id"] = org_id
    body["at"] = row["at"].isoformat() if hasattr(row["at"], "isoformat") else row["at"]
    if row.get("pii_commit"):
        body["pii_commit"] = row["pii_commit"]
    return hashlib.sha256(_canonical(body).encode()).hexdigest()


def pii_commit(salt: str, ip: str, actor_label: str, user_agent: str) -> str:
    body = _canonical({"ip": ip, "actor_label": actor_label, "user_agent": user_agent})
    return hashlib.sha256((salt + body).encode()).hexdigest()


def append(db: DbSession, org_id: str, action: str, *, actor_kind: str = "system",
           actor_id: Optional[str] = None, actor_label: str = "",
           target: Optional[Dict[str, Any]] = None, status: Optional[int] = None,
           ip: str = "", user_agent: str = "") -> m.AuditEvent:
    """Add one entry at the end of ``org_id``'s chain and commit it. Two writers
    racing for the same ``seq`` collide on the unique index; the loser reads the
    new tail and tries again. The personal fields go to AuditPii, bound to the
    entry by ``pii_commit``."""
    import secrets as _secrets
    org_id = org_id or ""
    pii = {"ip": (ip or "")[:45], "actor_label": (actor_label or "")[:320],
           "user_agent": (user_agent or "")[:200]}
    for _ in range(APPEND_TRIES):
        tail = db.execute(select(m.AuditEvent.seq, m.AuditEvent.hash)
                          .where(m.AuditEvent.org_id == org_id)
                          .order_by(m.AuditEvent.seq.desc()).limit(1)).first()
        salt = _secrets.token_hex(16)
        row = dict(seq=(tail[0] + 1) if tail else 1, at=m.utcnow(),
                   actor_kind=actor_kind, actor_id=actor_id, actor_label="",
                   action=action[:80], target=dict(target or {}), status=status, ip="",
                   user_agent="", prev_hash=tail[1] if tail else "",
                   pii_commit=pii_commit(salt, **pii))
        row["hash"] = _digest(org_id, row)
        ev = m.AuditEvent(id=m.new_id(), org_id=org_id, **row)
        db.add(ev)
        db.add(m.AuditPii(event_id=ev.id, org_id=org_id, at=row["at"], actor_id=actor_id,
                          salt=salt, **pii))
        try:
            db.commit()
            return ev
        except IntegrityError:
            db.rollback()
    raise AuditError(f"could not append to the audit log of {org_id or '(none)'}")


def record(db: DbSession, org_ids: Iterable[str], action: str, **kw) -> None:
    """``append`` once per workspace ("" when there is none)."""
    ids = sorted(set(org_ids)) or [""]
    for oid in ids:
        append(db, oid, action, **kw)


def user_org_ids(db: DbSession, user_id: Optional[str]) -> List[str]:
    if not user_id:
        return []
    return list(db.scalars(select(m.Membership.org_id).where(m.Membership.user_id == user_id)))


def entries(db: DbSession, org_id: str, *, before_seq: Optional[int] = None,
            limit: Optional[int] = None) -> List[m.AuditEvent]:
    q = select(m.AuditEvent).where(m.AuditEvent.org_id == org_id)
    if before_seq is not None:
        q = q.where(m.AuditEvent.seq < before_seq)
    q = q.order_by(m.AuditEvent.seq.desc())
    if limit:
        q = q.limit(limit)
    return list(db.scalars(q))


def count(db: DbSession, org_id: str) -> int:
    return db.scalar(select(func.count()).select_from(m.AuditEvent)
                     .where(m.AuditEvent.org_id == org_id)) or 0


def _stored(ev: m.AuditEvent) -> Dict[str, Any]:
    out = {k: getattr(ev, k) for k in FIELDS}
    out["pii_commit"] = ev.pii_commit
    return out


def pii_map(db: DbSession, events: Iterable[m.AuditEvent]) -> Dict[str, m.AuditPii]:
    ids = [e.id for e in events if e.pii_commit]
    out: Dict[str, m.AuditPii] = {}
    for i in range(0, len(ids), 500):
        for p in db.scalars(select(m.AuditPii).where(m.AuditPii.event_id.in_(ids[i:i + 500]))):
            out[p.event_id] = p
    return out


def as_dict(ev: m.AuditEvent, pii: Optional[Dict[str, m.AuditPii]] = None,
            keep_dt: bool = False) -> Dict[str, Any]:
    """The entry as read: its personal fields filled in from AuditPii (or the
    pseudonyms that replaced them)."""
    out = _stored(ev)
    if ev.pii_commit:
        if pii is None:
            s = object_session(ev)
            pii = pii_map(s, [ev]) if s is not None else {}
        p = pii.get(ev.id)
        if p is not None:
            out.update(ip=p.ip, actor_label=p.actor_label, user_agent=p.user_agent)
        out["pseudonymised"] = p is None or p.pseudonymised_at is not None
    else:
        out["pseudonymised"] = False
    if not keep_dt:
        out["at"] = ev.at.isoformat()
    out["org_id"] = ev.org_id
    return out


def views(db: DbSession, rows: List[m.AuditEvent]) -> List[Dict[str, Any]]:
    pii = pii_map(db, rows)
    return [as_dict(ev, pii, keep_dt=True) for ev in rows]


def verify(db: DbSession, org_id: str, batch: int = 1000) -> Tuple[bool, int, str]:
    """Walk the chain from seq 1: (intact, entries checked, first problem or "").
    An entry's personal fields are checked against its commitment until they
    are pseudonymised."""
    prev, expect, n = "", 1, 0
    last = 0
    while True:
        rows = list(db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.org_id == org_id, m.AuditEvent.seq > last)
            .order_by(m.AuditEvent.seq).limit(batch)))
        if not rows:
            return True, n, ""
        pii = pii_map(db, rows)
        for ev in rows:
            if ev.seq != expect:
                return False, n, f"entry {expect} is missing"
            if ev.prev_hash != prev or _digest(org_id, _stored(ev)) != ev.hash:
                return False, n, f"entry {ev.seq} does not match its hash"
            p = pii.get(ev.id)
            if ev.pii_commit and p is None:
                return False, n, f"entry {ev.seq}'s personal-data record is missing"
            if (ev.pii_commit and p is not None and p.pseudonymised_at is None
                    and pii_commit(p.salt, p.ip, p.actor_label, p.user_agent) != ev.pii_commit):
                return False, n, f"entry {ev.seq}'s address or actor does not match its hash"
            prev, expect, n, last = ev.hash, expect + 1, n + 1, ev.seq


def pseudonym(key: bytes, label: str) -> str:
    import hmac as _hmac
    if not label:
        return ""
    return "pseudonym:" + _hmac.new(key, label.lower().encode(), hashlib.sha256).hexdigest()[:16]


def pseudonymise(db: DbSession, key: bytes, *, org_id: Optional[str] = None,
                 before: Optional[Any] = None, actor_id: Optional[str] = None) -> int:
    """Replace the IP, actor email and user agent of entries (of ``org_id``,
    older than ``before``, or of ``actor_id``) with a keyed pseudonym of the
    email and empty address and agent. The same email always maps to the same
    pseudonym, so an investigation can still group an actor's entries. The
    chain stays valid (the entries themselves never change). Commits."""
    q = select(m.AuditPii).where(m.AuditPii.pseudonymised_at.is_(None))
    if org_id is not None:
        q = q.where(m.AuditPii.org_id == org_id)
    if before is not None:
        q = q.where(m.AuditPii.at < before)
    if actor_id is not None:
        q = q.where(m.AuditPii.actor_id == actor_id)
    n, now = 0, m.utcnow()
    for p in db.scalars(q):
        p.actor_label, p.ip, p.user_agent = pseudonym(key, p.actor_label), "", ""
        p.salt, p.pseudonymised_at = "", now
        n += 1
    db.commit()
    return n


def query(db: DbSession, org_id: str, *, after: int = 0, limit: int = 100,
          action: str = "", actor_id: str = "", since=None, until=None) -> List[m.AuditEvent]:
    """Entries oldest first after ``after`` (a seq), filtered: ``action`` is a
    prefix ("auth." for every sign-in event), ``actor_id`` exact, ``since`` and
    ``until`` bound the time."""
    q = select(m.AuditEvent).where(m.AuditEvent.org_id == org_id, m.AuditEvent.seq > after)
    if action:
        q = q.where(m.AuditEvent.action.startswith(action, autoescape=True))
    if actor_id:
        q = q.where(m.AuditEvent.actor_id == actor_id)
    if since is not None:
        q = q.where(m.AuditEvent.at >= since)
    if until is not None:
        q = q.where(m.AuditEvent.at < until)
    return list(db.scalars(q.order_by(m.AuditEvent.seq).limit(limit)))


def export_lines(db: DbSession, org_id: str, fmt: str = "jsonl", batch: int = 1000):
    """The whole log oldest first, as JSON lines or CSV text chunks."""
    last = 0
    if fmt == "csv":
        buf = io.StringIO()
        csv.writer(buf).writerow(EXPORT_FIELDS)
        yield buf.getvalue()
    while True:
        rows = list(db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.org_id == org_id, m.AuditEvent.seq > last)
            .order_by(m.AuditEvent.seq).limit(batch)))
        if not rows:
            return
        buf = io.StringIO()
        w = csv.writer(buf) if fmt == "csv" else None
        pii = pii_map(db, rows)
        for ev in rows:
            d = as_dict(ev, pii)
            if w is not None:
                w.writerow([json.dumps(d[k], sort_keys=True) if k == "target" else
                            ("" if d[k] is None else d[k]) for k in EXPORT_FIELDS])
            else:
                buf.write(json.dumps(d, sort_keys=True, ensure_ascii=False) + "\n")
            last = ev.seq
        yield buf.getvalue()


# ------------------------------------------------------------- middleware

def _ingest_audited() -> bool:
    return os.environ.get("HOTATO_CLOUD_AUDIT_INGEST", "").strip().lower() in (
        "1", "true", "yes", "on")


def _cookie(headers: List[Tuple[bytes, bytes]], name: str) -> Optional[str]:
    for k, v in headers:
        if k.lower() == b"cookie":
            for part in v.decode("latin-1").split(";"):
                key, _, val = part.strip().partition("=")
                if key == name:
                    return val
    return None


def _set_cookie_value(headers: List[Tuple[bytes, bytes]], name: str) -> Optional[str]:
    """The value a response sets for cookie ``name`` (None when it sets none or clears it)."""
    for k, v in headers:
        if k.lower() == b"set-cookie":
            text = v.decode("latin-1")
            key, _, rest = text.partition("=")
            if key.strip() == name:
                val = rest.split(";", 1)[0].strip().strip('"')
                return val or None
    return None


def _header(headers, name: bytes) -> str:
    for k, v in headers:
        if k.lower() == name:
            return v.decode("latin-1")
    return ""


class AuditMiddleware:
    """Pure ASGI, so the request body passes through untouched (a sign-in form is
    read once here, for the attempted email, and replayed to the route)."""

    def __init__(self, app, state_getter):
        self.app = app
        self._state = state_getter

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, method = scope.get("path", ""), scope.get("method", "GET").upper()
        if _SKIP.match(path):
            return await self.app(scope, receive, send)
        sign_in = next((how for rx, how in _SIGN_IN if rx.match(path)), None) \
            if method == "POST" else None
        is_write = method in WRITE_METHODS
        if is_write and _INGEST.search(path) and not _ingest_audited():
            return await self.app(scope, receive, send)
        if not (is_write or (method == "GET" and _DOWNLOAD.search(path))):
            return await self.app(scope, receive, send)
        state = self._state()
        headers = scope.get("headers") or []
        from .deps import DEMO_COOKIE, SESSION_COOKIE
        if state.settings.demo_org and state.vault.demo_ok(
                _cookie(headers, DEMO_COOKIE) or "", time.time()):
            return await self.app(scope, receive, send)
        form_email = ""
        if sign_in == "password":
            body, receive = await _buffer(receive)
            form_email = (parse_qs(body.decode("utf-8", "replace")).get("email") or [""])[0]
        before = _cookie(headers, SESSION_COOKIE)
        actor = await run_in_threadpool(_session_actor, state, before)
        sent: Dict[str, Any] = {}

        async def _send(msg):
            if msg["type"] == "http.response.start":
                sent["status"] = msg["status"]
                sent["headers"] = list(msg.get("headers") or [])
            await send(msg)

        await self.app(scope, receive, _send)
        if "status" not in sent:
            return
        try:
            await run_in_threadpool(self._write, state, scope, sign_in, actor, sent,
                                    form_email.strip().lower()[:320], before)
        except Exception:  # noqa: BLE001 - never turn a done request into an error
            log.exception("audit log write failed for %s %s", method, path)
            print(json.dumps({"hotato_alert": "audit_write_failed", "severity": "ERROR",
                              "detail": f"{method} {path}"}), flush=True)

    def _write(self, state, scope, sign_in, actor, sent, form_email, before) -> None:
        from .deps import SESSION_COOKIE
        headers = scope.get("headers") or []
        path, method, status = scope["path"], scope["method"].upper(), sent["status"]
        ip = _client_ip(state, scope)
        ua = _header(headers, b"user-agent")
        common = dict(ip=ip, user_agent=ua, status=status)
        with state.sessions() as db:
            if sign_in:
                new = _set_cookie_value(sent["headers"], SESSION_COOKIE)
                if new and status < 400:
                    who = _session_actor_db(db, new)
                    record(db, user_org_ids(db, who[1]), "auth.sign_in",
                           actor_kind="user", actor_id=who[1], actor_label=who[2],
                           target={"method": sign_in}, **common)
                elif sign_in == "password" and status in (401, 429):
                    u = db.scalar(select(m.User).where(m.User.email == form_email))
                    record(db, user_org_ids(db, u.id if u else None), "auth.sign_in_failed",
                           actor_kind="anonymous", actor_id=u.id if u else None,
                           actor_label=form_email,
                           target={"method": sign_in,
                                   "reason": "throttled" if status == 429 else "bad_credentials"},
                           **common)
                return
            if status >= 400:
                return
            if path == "/logout":
                if actor[1]:
                    record(db, user_org_ids(db, actor[1]), "auth.sign_out", actor_kind="user",
                           actor_id=actor[1], actor_label=actor[2], **common)
                return
            params = {k: str(v)[:200] for k, v in (scope.get("path_params") or {}).items()}
            kind, uid, label = actor
            if path.startswith("/api/"):          # the API authenticates by token
                tok = _token_actor(db, headers)
                if tok[0] == "token" or kind == "anonymous":
                    kind, uid, label = tok
            ep = scope.get("endpoint")
            name = (f"{_action_module(ep)}.{ep.__name__}" if ep is not None
                    else f"{method.lower()} {path}")[:80]
            if method == "GET":
                name = "download." + name.split(".", 1)[-1]
            orgs = _orgs_for(db, params, uid)
            target = dict(params)
            q = scope.get("query_string", b"").decode("latin-1")
            if q and method == "GET":
                target["query"] = q[:200]
            record(db, orgs, name, actor_kind=kind, actor_id=uid, actor_label=label,
                   target=target, **common)


# The page routers split out of web.py by area: their actions keep the
# ``web.<handler>`` names the audit log has always used, so an export or a filter
# written against those names reads the same after the move.
PAGE_ROUTER_MODULES = frozenset({"callroutes", "reviewroutes", "alertroutes", "simroutes",
                                 "teamroutes", "billingroutes", "settingsroutes"})


def _action_module(endpoint) -> str:
    mod = endpoint.__module__.rsplit(".", 1)[-1]
    return "web" if mod in PAGE_ROUTER_MODULES else mod


async def _buffer(receive):
    """Read a form body up to MAX_FORM and hand back a receive that replays it
    (and passes any rest of a larger body straight through)."""
    chunks, more, size = [], True, 0
    while more and size <= MAX_FORM:
        msg = await receive()
        if msg["type"] != "http.request":
            break
        chunks.append(msg.get("body", b""))
        size += len(chunks[-1])
        more = msg.get("more_body", False)
    body = b"".join(chunks)
    done = {"v": False}

    async def replay():
        if not done["v"]:
            done["v"] = True
            return {"type": "http.request", "body": body, "more_body": more}
        return await receive()

    return body, replay


def _client_ip(state, scope) -> str:
    from .security import client_address
    headers = scope.get("headers") or []
    client = scope.get("client")
    return client_address(state.settings, lambda name: _header(headers, name.encode()),
                          client[0] if client else "unknown")


def _session_actor(state, raw: Optional[str]):
    if not raw:
        return ("anonymous", None, "")
    with state.sessions() as db:
        return _session_actor_db(db, raw)


def _session_actor_db(db: DbSession, raw: str):
    row = db.get(m.Session, sha256_hex(raw))
    if row is None or row.expires_at < m.utcnow():
        return ("anonymous", None, "")
    u = db.get(m.User, row.user_id)
    return ("user", u.id, u.email) if u else ("anonymous", None, "")


def _token_actor(db: DbSession, headers):
    auth = _header(headers, b"authorization")
    if auth.lower().startswith("bearer "):
        tok = db.scalar(select(m.ApiToken).where(
            m.ApiToken.token_hash == sha256_hex(auth[7:].strip()),
            m.ApiToken.revoked_at.is_(None)))
        if tok is not None:
            return ("token", tok.id, f"{tok.name} ({tok.hint}...)")
    return ("anonymous", None, "")


def _orgs_for(db: DbSession, params: Dict[str, str], uid: Optional[str]) -> List[str]:
    if params.get("org_id"):
        return [params["org_id"]] if db.get(m.Org, params["org_id"]) else []
    if params.get("pid"):
        p = db.get(m.Project, params["pid"])
        return [p.org_id] if p else []
    return user_org_ids(db, uid)
