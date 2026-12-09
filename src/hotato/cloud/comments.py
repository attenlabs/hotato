"""Call review: the comment thread of a call (optionally anchored to a moment
of it), its tags, and the provider transcript it arrived with.

Every function takes rows the caller already reached through
``deps.project_ctx``, and filters on their project.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session as DbSession

from . import db as m

MAX_BODY = 4000
MAX_TAGS = 20
MAX_LINES = 5000
MAX_LINE_TEXT = 4000
ROLES = ("caller", "agent")
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9 ._:/-]{0,39}$")


class ReviewError(ValueError):
    """A comment, tag or transcript the page refuses, with the reason in words."""


# ------------------------------------------------------------------- comments

def _body(body: str) -> str:
    body = (body or "").replace("\r\n", "\n").strip()
    if not body:
        raise ReviewError("Write a comment first.")
    if len(body) > MAX_BODY:
        raise ReviewError(f"A comment holds at most {MAX_BODY} characters.")
    return body


def parse_at(raw: Any, duration: Optional[float] = None) -> Optional[float]:
    """The moment a comment is anchored to, in seconds; blank = none."""
    text = str(raw if raw is not None else "").strip()
    if not text:
        return None
    try:
        at = float(text)
    except ValueError:
        raise ReviewError("The moment is a number of seconds, for example 12.5.")
    if not (at >= 0) or at > 86400:
        raise ReviewError("The moment is a number of seconds from the start of the call.")
    if duration and at > duration + 1:
        raise ReviewError(f"The call is {duration:.1f} s long.")
    return round(at, 2)


def list_comments(db: DbSession, call: m.Call) -> List[m.CallComment]:
    return list(db.scalars(select(m.CallComment).where(
        m.CallComment.call_pk == call.id, m.CallComment.project_id == call.project_id)
        .order_by(m.CallComment.created_at, m.CallComment.id)))


def add_comment(db: DbSession, call: m.Call, user: m.User, body: str,
                at_s: Optional[float] = None) -> m.CallComment:
    row = m.CallComment(project_id=call.project_id, call_pk=call.id, author_id=user.id,
                        author_email=user.email, body=_body(body), at_s=at_s)
    db.add(row)
    db.flush()
    return row


def get_comment(db: DbSession, call: m.Call, comment_id: str) -> Optional[m.CallComment]:
    return db.scalar(select(m.CallComment).where(
        m.CallComment.id == comment_id, m.CallComment.call_pk == call.id,
        m.CallComment.project_id == call.project_id))


def can_edit(comment: m.CallComment, user: m.User) -> bool:
    return comment.author_id == user.id


def can_delete(comment: m.CallComment, user: m.User, is_owner: bool) -> bool:
    return comment.author_id == user.id or is_owner


def edit_comment(comment: m.CallComment, user: m.User, body: str,
                 at_s: Optional[float] = None) -> None:
    if not can_edit(comment, user):
        raise PermissionError("only the author can edit a comment")
    comment.body, comment.at_s, comment.updated_at = _body(body), at_s, m.utcnow()


# ----------------------------------------------------------------------- tags

def normalise_tag(raw: str) -> str:
    tag = " ".join((raw or "").strip().lower().split())
    if not _TAG_RE.match(tag):
        raise ReviewError("A tag is 1 to 40 characters: letters, digits, spaces and . _ : / -")
    return tag


def call_tags(db: DbSession, project_id: str, call_pks: Iterable[str]) -> Dict[str, List[str]]:
    """{call pk: [tag, ...]} for the given calls, tags sorted."""
    pks = list(call_pks)
    out: Dict[str, List[str]] = {pk: [] for pk in pks}
    for i in range(0, len(pks), 500):
        for pk, tag in db.execute(select(m.CallTag.call_pk, m.CallTag.tag).where(
                m.CallTag.project_id == project_id, m.CallTag.call_pk.in_(pks[i:i + 500]))
                .order_by(m.CallTag.tag)):
            out.setdefault(pk, []).append(tag)
    return out


def project_tags(db: DbSession, project_id: str, limit: int = 200) -> List[str]:
    return list(db.scalars(select(m.CallTag.tag).where(m.CallTag.project_id == project_id)
                           .group_by(m.CallTag.tag).order_by(m.CallTag.tag).limit(limit)))


def add_tag(db: DbSession, call: m.Call, raw: str) -> str:
    tag = normalise_tag(raw)
    have = db.scalar(select(m.CallTag.id).where(m.CallTag.call_pk == call.id,
                                                m.CallTag.tag == tag))
    if have is None:
        n = db.scalar(select(func.count()).select_from(m.CallTag)
                      .where(m.CallTag.call_pk == call.id)) or 0
        if n >= MAX_TAGS:
            raise ReviewError(f"A call holds at most {MAX_TAGS} tags.")
        db.add(m.CallTag(project_id=call.project_id, call_pk=call.id, tag=tag))
        db.flush()
    return tag


def remove_tag(db: DbSession, call: m.Call, raw: str) -> None:
    tag = " ".join((raw or "").strip().lower().split())
    db.execute(delete(m.CallTag).where(m.CallTag.call_pk == call.id,
                                       m.CallTag.project_id == call.project_id,
                                       m.CallTag.tag == tag))


# ----------------------------------------------------------------- transcripts

def _num(v: Any, where: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not (v >= 0) or v > 86400:
        raise ReviewError(f"{where}: a number of seconds from the start of the call")
    return round(float(v), 3)


def validate_transcript(raw: Any) -> List[Dict[str, Any]]:
    """Provider transcript lines, in time order: [{"role", "text", "t", "end"?}]."""
    if not isinstance(raw, list) or not raw:
        raise ReviewError("transcript: a non-empty list of lines")
    if len(raw) > MAX_LINES:
        raise ReviewError(f"transcript: at most {MAX_LINES} lines")
    out = []
    for i, line in enumerate(raw):
        where = f"transcript[{i}]"
        if not isinstance(line, dict):
            raise ReviewError(f"{where}: an object with role, text and t")
        role = line.get("role")
        if role not in ROLES:
            raise ReviewError(f"{where}.role: 'caller' or 'agent'")
        text = line.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_LINE_TEXT:
            raise ReviewError(f"{where}.text: 1 to {MAX_LINE_TEXT} characters")
        item = {"role": role, "text": text.strip(), "t": _num(line.get("t"), f"{where}.t")}
        if line.get("end") is not None:
            end = _num(line["end"], f"{where}.end")
            if end < item["t"]:
                raise ReviewError(f"{where}.end: not before t")
            item["end"] = end
        out.append(item)
    out.sort(key=lambda x: x["t"])
    return out


def store_transcript(db: DbSession, call: m.Call, raw: Any, source: str = "provider"
                     ) -> m.CallTranscript:
    lines = validate_transcript(raw)
    row = db.get(m.CallTranscript, call.id)
    if row is None:
        row = m.CallTranscript(call_pk=call.id, project_id=call.project_id)
        db.add(row)
    row.lines, row.source = lines, (source or "provider").strip()[:40] or "provider"
    row.search = "\n".join(x["text"] for x in lines).lower()
    row.updated_at = m.utcnow()
    db.flush()
    return row


def transcript(db: DbSession, call: m.Call) -> Optional[m.CallTranscript]:
    row = db.get(m.CallTranscript, call.id)
    if row is None or row.project_id != call.project_id or not row.lines:
        return None
    return row
