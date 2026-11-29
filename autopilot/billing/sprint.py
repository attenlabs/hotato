"""Proof sprint orders after payment: uploads, readiness, review and release.

Order record billing/orders/<checkout id>.json (state store); files in the sprint bucket:
  orders/<id>/uploads/<file>     the buyer's recordings (signed resumable uploads)
  orders/<id>/review/            report.html, ranked.json, bundle.zip, summary.json
Status: awaiting_upload -> uploaded -> scoring -> review -> released
        (needs_attention when scoring fails or a reviewer sends it back)
The order's "files" is the upload manifest (key, size, generation, content type) taken when
the buyer presses Done (or when an idle order is claimed); scoring uses exactly those object
generations, so a file replaced or added after Done is never scored.
A release creates billing/releases/<sha256(token)>.json; the token is the private URL.
"""
import datetime as dt
import hashlib
import os
import re
import secrets
import time

from billing.blobs import MAX_FILE_BYTES
from billing.webhook import SESSION_RE

TYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg"}
MAX_FILES = 200
STACKS = ("generic", "vapi", "retell", "twilio", "livekit", "pipecat")
REVIEW_FILES = ("report.html", "bundle.zip")
STALE_SCORING_S = 2 * 3600


class Refused(Exception):
    """The buyer asked for something the order's state does not allow (HTTP 409/400)."""


class NotFound(Exception):
    pass


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def order_key(sid):
    return f"billing/orders/{sid}.json"


def uploads_prefix(sid):
    return f"orders/{sid}/uploads/"


def review_prefix(sid):
    return f"orders/{sid}/review/"


def get(store, sid):
    if not SESSION_RE.match(sid or ""):
        raise NotFound(sid)
    o = store.get_json(order_key(sid))
    if not o or o.get("offer") != "sprint":
        raise NotFound(sid)
    return o


def transition(store, sid, allowed, **fields):
    """Set fields only when the current status is in allowed (atomic read-modify-write)."""
    def fn(o):
        if o.get("status") not in allowed:
            raise Refused(f"order is {o.get('status')}, expected {'/'.join(allowed)}")
        return {**o, **fields}
    return store.update_json(order_key(sid), fn, default={})


def safe_name(name):
    base = os.path.basename(str(name or "")).strip()
    stem, ext = os.path.splitext(base)
    ext = ext.lower()
    if ext not in TYPES:
        raise Refused("upload WAV or MP3 files")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-.")[:100] or "call"
    return stem + ext


def request_upload(store, blobs, sid, name, size):
    """-> {method, url, headers}: a signed resumable upload for one file of this order."""
    o = get(store, sid)
    if o.get("status") != "awaiting_upload":
        raise Refused("uploads are closed for this order")
    fname = safe_name(name)
    try:
        size = int(size)
    except (TypeError, ValueError):
        raise Refused("file size is missing")
    if not 0 < size <= MAX_FILE_BYTES:
        raise Refused(f"each file must be under {MAX_FILE_BYTES // (1024 * 1024)} MB")
    have = {b["key"] for b in blobs.list(uploads_prefix(sid))}
    key = uploads_prefix(sid) + fname
    if key not in have and len(have) >= MAX_FILES:
        raise Refused(f"at most {MAX_FILES} files per order")

    def count(x):
        n = int(x.get("upload_urls", 0)) + 1
        if n > MAX_FILES * 3:
            raise Refused("too many upload requests for this order")
        return {**x, "upload_urls": n, "last_upload_request": now_iso()}
    store.update_json(order_key(sid), count, default={})
    return {**blobs.signed_resumable(key, TYPES[os.path.splitext(fname)[1]]), "name": fname}


def manifest(blobs, sid):
    """The uploads as they are now: what scoring will use, pinned by generation."""
    return [{"key": b["key"], "name": b["key"].rsplit("/", 1)[-1], "size": b["size"],
             "generation": b.get("generation"), "content_type": b.get("content_type")}
            for b in blobs.list(uploads_prefix(sid))]


def mark_done(store, blobs, sid, repo=None, stack=None):
    get(store, sid)
    files = manifest(blobs, sid)
    if not files:
        raise Refused("upload at least one recording first")
    repo = (repo or "").strip()[:300]
    if repo and not re.match(r"^https://[A-Za-z0-9.-]+/[^\s<>\"']+$", repo):
        raise Refused("give the repository as an https:// link")
    stack = stack if stack in STACKS else "generic"
    return transition(store, sid, ("awaiting_upload",), status="uploaded", done_at=now_iso(),
                      repo=repo or None, stack=stack, files=files)


def ready(store, blobs, idle_s, now=None):
    """Orders to score: the buyer pressed done, or uploads went quiet for idle_s, or a
    scoring run died more than STALE_SCORING_S ago. -> [(sid, reason)]"""
    now = now or time.time()
    out = []
    for key in store.list_keys("billing/orders/"):
        o = store.get_json(key) or {}
        sid, st = o.get("session_id"), o.get("status")
        if o.get("offer") != "sprint" or not sid:
            continue
        if st == "uploaded":
            out.append((sid, "done"))
        elif st == "awaiting_upload":
            files = blobs.list(uploads_prefix(sid))
            if files and now - max(f["updated"] for f in files) >= idle_s:
                out.append((sid, "idle"))
        elif st == "scoring":
            started = o.get("scoring_started")
            if started and now - dt.datetime.fromisoformat(started).timestamp() > STALE_SCORING_S:
                out.append((sid, "stale"))
    return out


def release(store, blobs, sid, reviewer):
    """Make the reviewed report reachable at a private URL. -> token."""
    if not (reviewer or "").strip():
        raise Refused("name the reviewer")
    o = get(store, sid)
    old = o.get("release_token")
    if o.get("status") == "released" and old and not store.get_json(
            f"billing/releases/{token_hash(old)}.json"):
        # a release whose token record write failed: finish it with the same token
        store.put_json(f"billing/releases/{token_hash(old)}.json", {"session_id": sid})
        return old
    missing = [f for f in REVIEW_FILES if not blobs.exists(review_prefix(sid) + f)]
    if missing:
        raise Refused(f"review files missing: {', '.join(missing)}")
    token = secrets.token_urlsafe(32)
    # The state change comes first and is atomic, so a second release is refused before any
    # token record exists; the record (what /r/<token> resolves) is written after it.
    transition(store, sid, ("review",), status="released", released_at=now_iso(),
               reviewer=reviewer.strip()[:100], release_token=token)
    store.put_json(f"billing/releases/{token_hash(token)}.json", {"session_id": sid})
    return token


def reject(store, sid, reason):
    get(store, sid)
    return transition(store, sid, ("review", "uploaded", "scoring", "awaiting_upload"),
                      status="needs_attention", attention=(reason or "")[:500], attention_at=now_iso())


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def resolve_release(store, token):
    if not re.match(r"^[A-Za-z0-9_-]{30,80}$", token or ""):
        return None
    rec = store.get_json(f"billing/releases/{token_hash(token)}.json")
    if not rec:
        return None
    o = store.get_json(order_key(rec["session_id"])) or {}
    return rec["session_id"] if o.get("status") == "released" else None


def view(store, blobs, sid, base_url="", hosted_url=""):
    """What /orders/<id> returns to the buyer's page; None when unknown."""
    if not SESSION_RE.match(sid or ""):
        return None
    o = store.get_json(order_key(sid))
    if not o:
        return None
    v = {"offer": o.get("offer"), "status": o.get("status"), "created": o.get("created")}
    if o.get("offer") == "hosted":
        if o.get("invite_path") and hosted_url:
            v["invite_url"] = hosted_url.rstrip("/") + o["invite_path"]
        if hosted_url:
            v["sign_in_url"] = hosted_url.rstrip("/") + "/login"
        return v
    v["files"] = [{"name": b["key"].rsplit("/", 1)[-1], "size": b["size"]}
                  for b in blobs.list(uploads_prefix(sid))]
    v["limits"] = {"max_file_bytes": MAX_FILE_BYTES, "max_files": MAX_FILES,
                   "types": sorted(TYPES)}
    v["stacks"] = list(STACKS)
    if o.get("status") == "released" and o.get("release_token"):
        root = f"{base_url.rstrip('/')}/r/{o['release_token']}"
        v["report_url"], v["bundle_url"] = f"{root}/report.html", f"{root}/bundle.zip"
    return v
