"""What a customer call keeps: its recording, its speech timeline and the
vendor transcript, so the call page shows a pulled or webhooked call exactly as
it shows a demo call, and a failure on it can be pinned into the test set.

The scheduled monitor, "Pull calls now" and the end-of-call webhooks all store
calls through :class:`hotato.cloud.monitoring.DbStore`; right after a call's row
is written, :func:`keep` adds:

- the scored two-channel WAV, as the capture adapters fetched it (Vapi: the
  stereo file capture.capture_vapi builds from the separate customer and
  assistant recordings, customer on channel 0, else Vapi's own stereo file;
  Retell: the multi-channel file; Twilio: the dual-channel recording), copied
  under the artifact root as
  ``<project id>/calls/<call row id>.wav`` and uploaded to the artifact bucket
  when one is set (storage.py), on ``Call.audio_path``;
- the two-track speech timeline the call page draws and the test set pins from,
  measured by the same phone path the demo seed and console runs use
  (simcases.EngineCaseRunner), on ``Call.timeline``;
- the vendor transcript (Vapi ``artifact.messages``, Retell
  ``transcript_object``) as the call's CallTranscript, masked on the way in
  when the workspace redacts transcripts (redact.py).

The workspace's retention settings (retention.py) remove them again: calls
with everything, recordings alone, transcripts alone. A call already older than
a retention window when it arrives (a backfill) is stored without what that
window would remove at once.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import shutil
import tempfile
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session as DbSession

from .. import errors as _errors
from . import db as m

log = logging.getLogger(__name__)

CALLS_DIR = "calls"     # under the project's own folder: <project id>/calls/
TRANSCRIPT_PROVIDERS = ("vapi", "retell")


def recording_rel(project_id: str, call_pk: str) -> str:
    """Where a call's recording lives, relative to the artifact root. Inside the
    project's own folder, so deleting the project deletes it (access.py)."""
    return os.path.join(project_id, CALLS_DIR, f"{call_pk}.wav")


# ------------------------------------------------------------- transcripts

def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def _clip(lines: List[dict]) -> List[dict]:
    from .comments import MAX_LINE_TEXT, MAX_LINES
    out = []
    for ln in lines[:MAX_LINES]:
        text = " ".join(str(ln.get("text") or "").split())[:MAX_LINE_TEXT]
        if not text:
            continue
        item = {"role": ln["role"], "text": text, "t": round(max(0.0, ln["t"]), 3)}
        end = ln.get("end")
        if end is not None and end >= item["t"]:
            item["end"] = round(end, 3)
        out.append(item)
    return out


VAPI_ROLES = {"user": "caller", "customer": "caller", "bot": "agent", "assistant": "agent"}


def vapi_transcript(doc: Any) -> List[dict]:
    """Transcript lines from a Vapi Call object or an end-of-call-report
    message: ``artifact.messages`` (else the older top-level ``messages``),
    each ``{role: user | bot, message, secondsFromStart, duration (ms)}``.
    System prompts and tool calls are left out."""
    if not isinstance(doc, dict):
        return []
    art = doc.get("artifact") if isinstance(doc.get("artifact"), dict) else {}
    msgs = art.get("messages")
    if not isinstance(msgs, list):
        msgs = doc.get("messages")
    lines = []
    for msg in msgs if isinstance(msgs, list) else []:
        if not isinstance(msg, dict):
            continue
        role = VAPI_ROLES.get(str(msg.get("role") or ""))
        text = msg.get("message") if isinstance(msg.get("message"), str) else msg.get("content")
        t = _num(msg.get("secondsFromStart"))
        if role is None or not isinstance(text, str) or t is None:
            continue
        line = {"role": role, "text": text, "t": t}
        start, stop, dur = _num(msg.get("time")), _num(msg.get("endTime")), _num(msg.get("duration"))
        if start is not None and stop is not None and stop >= start:
            line["end"] = t + (stop - start) / 1000.0
        elif dur is not None and dur >= 0:
            line["end"] = t + dur / 1000.0
        lines.append(line)
    return _clip(sorted(lines, key=lambda x: x["t"]))


RETELL_ROLES = {"user": "caller", "agent": "agent"}


def retell_transcript(doc: Any) -> List[dict]:
    """Transcript lines from a Retell call object (``get-call``, list items and
    the ``call_ended`` / ``call_analyzed`` webhook's ``call``):
    ``transcript_object``, each ``{role: agent | user, content, words: [{word,
    start, end}]}`` with seconds from the call start. An utterance without word
    times takes the previous one's time, so the order is kept."""
    if not isinstance(doc, dict):
        return []
    items = doc.get("transcript_object")
    lines: List[dict] = []
    last = 0.0
    for u in items if isinstance(items, list) else []:
        if not isinstance(u, dict):
            continue
        role = RETELL_ROLES.get(str(u.get("role") or ""))
        text = u.get("content")
        if role is None or not isinstance(text, str):
            continue
        words = [w for w in (u.get("words") or []) if isinstance(w, dict)]
        t = _num(words[0].get("start")) if words else None
        end = _num(words[-1].get("end")) if words else None
        line = {"role": role, "text": text, "t": last if t is None else t}
        if end is not None:
            line["end"] = end
        last = line["t"]
        lines.append(line)
    return _clip(lines)


def transcript_lines(provider: str, doc: Any) -> List[dict]:
    if provider == "vapi":
        return vapi_transcript(doc)
    if provider == "retell":
        return retell_transcript(doc)
    return []


def vendor_call(provider: str, call_id: str, creds: Dict[str, Any]) -> Optional[dict]:
    """The provider's own record of one call (Vapi ``GET /call/{id}``, Retell
    ``GET /v2/get-call/{id}``), for its transcript; None for a provider whose
    recordings carry no transcript (Twilio). The capture adapters' HTTP client
    and URL contract, so the same egress checks apply."""
    if provider not in TRANSCRIPT_PROVIDERS:
        return None
    from .. import capture
    from ..telephony import provider_lifecycle_url

    base = {"vapi": "https://api.vapi.ai", "retell": "https://api.retellai.com"}[provider]
    doc = capture._http_get_json(
        provider_lifecycle_url(provider, "get", base_url=base, call_id=call_id),
        headers={"Authorization": f"Bearer {creds['api_key']}", "Accept": "application/json"})
    return doc if isinstance(doc, dict) else None


def fetch_transcript(provider: str, call_id: str, creds: Dict[str, Any],
                     details: Callable[[str, str, Dict[str, Any]], Optional[dict]]
                     ) -> Optional[List[dict]]:
    """The transcript of one call through ``details`` (vendor_call or a test
    stand-in); None when the provider has none or the request fails (the call
    is still stored, without a transcript)."""
    if provider not in TRANSCRIPT_PROVIDERS:
        return None
    try:
        doc = details(provider, call_id, creds)
    except Exception as exc:  # noqa: BLE001 - a transcript never fails the call
        log.warning("%s call %s: transcript not fetched (%s)", provider, call_id,
                    type(exc).__name__)
        return None
    return transcript_lines(provider, doc) or None


# ---------------------------------------------------------------- timeline

def timeline_for(wav: str) -> Optional[Dict[str, Any]]:
    """The two-track speech timeline, talk-over bands, silences and pinnable
    incidents of a two-channel recording: the phone path's measurement, the
    one the demo seed stores for its calls (demoseed._phone_outcome)."""
    from . import simcases

    with tempfile.TemporaryDirectory(prefix="hotato-timeline-") as work:
        job = simcases.CaseJob(kind="persona", ref="", scenario={}, seed=0,
                               target={"kind": "phone"}, secret=None,
                               max_duration_s=simcases.DEFAULT_DURATION_S,
                               artifact_dir=work, category="")
        out = simcases.EngineCaseRunner(phone_call=lambda _j, _out: wav)(job)
    tl = out.timeline if isinstance(out.timeline, dict) else None
    return tl or None


# -------------------------------------------------------------------- keep

def _older_than(call: m.Call, days: Optional[int], now: dt.datetime) -> bool:
    return bool(days) and call.ts is not None and call.ts < now - dt.timedelta(days=days)


# Keys of Call.timeline that are not the speech timeline: the reply-time block
# the scoring step stored (timing.store, timing.mark_failed). A new speech
# timeline keeps them.
TIMING_KEYS = ("timing", "timing_error")


def merged_timeline(old: Any, tl: Dict[str, Any]) -> Dict[str, Any]:
    """The speech timeline ``tl`` with the timing keys of the call's ``old``
    timeline carried over (a new dict, so the JSON column is seen as changed)."""
    prev = old if isinstance(old, dict) else {}
    out = dict(tl)
    out.update({k: prev[k] for k in TIMING_KEYS if k in prev})
    return out


def keep(settings, db: DbSession, project: m.Project, call: m.Call, *,
         wav: Optional[str], transcript: Optional[List[dict]],
         now: Optional[dt.datetime] = None) -> Dict[str, bool]:
    """Keep a stored call's evidence on its row (the caller commits): the
    recording ``wav`` and its timeline when the call was scored, and
    ``transcript`` lines when the provider gave them. Returns what was kept."""
    from . import comments, retention, simrun, storage

    now = now or m.utcnow()
    pol = retention.policy(db, project.org_id)
    gone = _older_than(call, pol.calls_days if pol else None, now)
    kept = {"recording": False, "timeline": False, "transcript": False}
    if gone:
        return kept
    copied: Optional[str] = None
    fresh = False   # a file this call's row did not point to before
    if wav and os.path.isfile(wav):
        tl = timeline_for(wav)
        if tl:
            call.timeline, kept["timeline"] = merged_timeline(call.timeline, tl), True
        if not _older_than(call, pol.recordings_days if pol else None, now):
            root = simrun.artifact_root(settings)
            rel = recording_rel(project.id, call.id)
            dest = storage.local_path(root, rel)
            if not dest or not storage.local_path(root, rel + ".part"):
                raise OSError("invalid recording location")
            # A monitor can finish after retention or a project deletion.
            if not db.execute(update(m.Call).where(m.Call.id == call.id,
                                                   m.Call.project_id == project.id)
                              .values(audio_path=m.Call.audio_path)).rowcount:
                return kept
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            tmp = dest + ".part"
            shutil.copyfile(wav, tmp)
            os.replace(tmp, dest)
            copied, fresh = rel, call.audio_path != rel
    try:
        if copied:
            # a re-kept call refreshes the bucket too
            if publish_recording(settings, db, project.id, call, copied):
                call.audio_path, call.evidence_note = copied, None
                kept["recording"] = True
            else:
                fresh = False   # publish_recording already removed it
        if transcript and not _older_than(call, pol.transcripts_days if pol else None, now):
            comments.store_transcript(db, call, transcript, source=f"{call.stack} transcript")
            kept["transcript"] = True
        db.flush()
    except Exception:
        if fresh:   # a re-kept call's row still points at its file: it stays
            drop_recording(settings, copied)
        raise
    return kept


UPLOAD_ATTEMPTS = 2
STAGE_FILE_CAP = 25 * 1024 * 1024        # bytes of one staged recording
STAGE_PROJECT_CAP = 500 * 1024 * 1024    # bytes staged for one project
NOT_KEPT = "recording not kept: storage was unavailable"


def _upload(settings, full: str) -> bool:
    from . import storage

    return any(storage.publish(settings, full) > 0 for _ in range(UPLOAD_ATTEMPTS))


def publish_recording(settings, db: DbSession, project_id: str, call: m.Call,
                      rel: str) -> bool:
    """Put a kept recording where every instance can read it. Without an
    artifact bucket the local root is the store: nothing to do. With one, it is
    uploaded; when the bucket refuses it, its bytes are staged in the database
    (PendingEvidence, at most STAGE_FILE_CAP a file and STAGE_PROJECT_CAP a
    project) for the next monitor run to upload from any instance. When staging
    is refused too, the local file is removed, the call keeps no recording and
    its page says why (NOT_KEPT). True when the call keeps the recording."""
    from . import simrun, storage

    full = os.path.join(simrun.artifact_root(settings), rel)
    if storage.for_settings(settings) is None:
        return True
    if _upload(settings, full):
        # older staged bytes of this file (a re-kept call) must never overwrite it
        db.execute(delete(m.PendingEvidence).where(m.PendingEvidence.name == rel))
        return True
    try:
        size = os.path.getsize(full)
        staged = db.scalar(select(func.coalesce(func.sum(m.PendingEvidence.size), 0)).where(
            m.PendingEvidence.project_id == project_id,
            m.PendingEvidence.name != rel)) or 0
        if size <= STAGE_FILE_CAP and staged + size <= STAGE_PROJECT_CAP:
            with _errors.open_regular(full, "rb") as fh:
                data = fh.read()
            with db.begin_nested():
                db.execute(delete(m.PendingEvidence).where(m.PendingEvidence.name == rel))
                db.add(m.PendingEvidence(project_id=project_id, call_pk=call.id, name=rel,
                                         size=size, data=data))
                db.flush()
            return True
    except Exception:  # noqa: BLE001 - a refused stage leaves an honest row, not a lost run
        log.exception("recording %s: not staged for upload", rel)
    try:
        os.remove(full)
    except OSError:
        pass
    if call.audio_path == rel:   # a re-kept call: its older bucket copy goes too
        storage.remove(settings, rel)
    call.audio_path, call.evidence_note = None, NOT_KEPT
    return False


def retry_uploads(settings, db: DbSession, project_id: str) -> int:
    """Upload each of a project's staged recordings (PendingEvidence) and
    delete its row; the caller commits. A row whose call no longer names the
    recording (retention, a re-kept call) is dropped. Returns how many reached
    the bucket."""
    from . import simrun, storage

    if storage.for_settings(settings) is None:
        return 0
    root = simrun.artifact_root(settings)
    pe = m.PendingEvidence
    # ids and names only: the bytes are read one row at a time below, so a
    # project's staged recordings (up to STAGE_PROJECT_CAP) are never in memory together
    rows = db.execute(select(pe.id, pe.call_pk, pe.name).where(
        pe.project_id == project_id).order_by(pe.created)).all()
    n = 0
    for row_id, call_pk, name in rows:
        if db.scalar(select(m.Call.audio_path).where(m.Call.id == call_pk)) != name:
            db.execute(delete(pe).where(pe.id == row_id))   # retention or a re-kept call
            continue
        data = db.scalar(select(pe.data).where(pe.id == row_id))
        if data is None:
            continue
        full = storage.local_path(root, name)
        if not full or not storage.local_path(root, name + ".part"):
            continue
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".part"
        with open(tmp, "wb") as fh:   # this instance may never have had the file
            fh.write(data)
        del data
        os.replace(tmp, full)
        uploaded = _upload(settings, full)
        if db.scalar(select(m.Call.audio_path).where(m.Call.id == call_pk)) != name:
            drop_recording(settings, name)
        elif uploaded:
            db.execute(delete(pe).where(pe.id == row_id))
            n += 1
    return n


def drop_recording(settings, rel: str) -> None:
    """Remove a recording ``keep`` copied when its row was not stored with it:
    the local file and the bucket copy, so no recording outlives its row."""
    from . import simrun, storage

    path = storage.local_path(simrun.artifact_root(settings), rel)
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        pass
    storage.remove(settings, rel)
