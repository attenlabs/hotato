"""LiveKit and Pipecat sessions as a ``hotato monitor`` call source.

Vapi and Retell calls reach :class:`hotato.monitor.Monitor` through the capture
adapters (``list_calls`` / ``fetch_one``). A self-hosted LiveKit or Pipecat
agent has no vendor API to list; instead, each finished session is a folder the
in-process integration already writes:

  * :class:`hotato.integrations.livekit_reporter.HotatoReporter` writes
    ``<out_dir>/<label>/`` with ``livekit-<sha>.wav`` (user on channel 0, agent
    on channel 1), ``turn-taking.json`` and, last, ``summary.txt``;
  * :class:`hotato.integrations.pipecat_observer.HotatoObserver` writes the
    same folder with ``session.wav``.

:class:`SessionSource` is the lister and fetcher pair for those folders, with
the capture adapters' signatures, so the monitor's own cycle, autopsy scoring,
rules, windows, cooldowns and alert channels run unchanged. Nothing new is
measured here.

A session is listed once its ``summary.txt`` exists (the integrations write it
after the recording and the report). Its recording is the file the report
scored (``turn-taking.json`` ``source``, looked up by name in the session
folder), so a labelled folder reused by later sessions always names the current
recording. Its id is ``<folder>-<12 hex of the recording's sha256>``: a folder
overwritten by a new session yields a new id, and the same session never
yields two. Its time is the ``summary.txt`` modification time, the session's
start is that minus the recording's duration, and its agent id is the report's
``label`` when one was set.

Sessions are listed oldest first after the cursor, so a backlog larger than
``--limit`` is caught up over the next cycles instead of skipped.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shutil
from typing import Any, Dict, List, Optional

from . import errors as _errors

__all__ = ["SESSION_STACKS", "SessionSource", "find_sessions"]

SESSION_STACKS = ("livekit", "pipecat")
FINISHED_MARKER = "summary.txt"
REPORT_FILE = "turn-taking.json"
_WAV_NAME = {
    "livekit": re.compile(r"^livekit-[0-9a-f]{12}\.wav$"),
    "pipecat": re.compile(r"^session\.wav$"),
}
_MAX_REPORT_BYTES = 16 * 1024 * 1024


def _sha12(path: str) -> str:
    st = os.stat(path)
    return _digest(path, st.st_size, st.st_mtime_ns)


@functools.lru_cache(maxsize=4096)
def _digest(path: str, size: int, mtime_ns: int) -> str:
    """Kept while the file is unchanged: each cycle lists the last hour again."""
    h = hashlib.sha256()
    with _errors.open_regular(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:12]


def _read_report(path: str) -> Optional[dict]:
    try:
        if os.path.getsize(path) > _MAX_REPORT_BYTES:
            return None
        with _errors.open_regular(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("kind") != "turn-taking-check":
        return None
    return doc


def _session(stack: str, folder: str) -> Optional[dict]:
    """One finished session folder of ``stack`` as a listing item, or None."""
    marker = os.path.join(folder, FINISHED_MARKER)
    try:
        finished = os.stat(marker).st_mtime
    except OSError:
        return None
    report = _read_report(os.path.join(folder, REPORT_FILE))
    if report is None:
        return None
    name = os.path.basename(str(report.get("source") or ""))
    if not _WAV_NAME[stack].match(name):
        return None
    wav = os.path.join(folder, name)
    if not os.path.isfile(wav):
        return None
    if stack == "livekit":
        digest = name[len("livekit-"):-len(".wav")]
    else:
        try:
            digest = _sha12(wav)
        except OSError:
            return None
    duration = report.get("duration_sec")
    started = finished
    if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration > 0:
        started = finished - float(duration)
    label = report.get("label")
    return {
        "id": f"{os.path.basename(os.path.normpath(folder))}-{digest}",
        "created": finished,
        "started": started,
        "agent_id": label if isinstance(label, str) and label else None,
        "_wav": wav,
    }


def find_sessions(root: str, stack: str, *, since: Optional[float] = None) -> List[dict]:
    """Every finished ``stack`` session under ``root`` (``root`` itself and its
    immediate sub-folders), oldest first, at or after ``since``."""
    if stack not in SESSION_STACKS:
        raise ValueError(f"sessions are read for {', '.join(SESSION_STACKS)}; got {stack!r}")
    folders = [root]
    try:
        with os.scandir(root) as it:
            folders += sorted(e.path for e in it if e.is_dir(follow_symlinks=False))
    except FileNotFoundError:
        raise ValueError(f"--sessions {root!r} does not exist") from None
    except NotADirectoryError:
        raise ValueError(f"--sessions {root!r} is not a folder") from None
    out = []
    for folder in folders:
        try:
            marker = os.stat(os.path.join(folder, FINISHED_MARKER)).st_mtime
        except OSError:
            continue
        if since is not None and marker < since:
            continue  # cheap skip before reading (and hashing) anything
        item = _session(stack, folder)
        if item is not None:
            out.append(item)
    out.sort(key=lambda i: (i["created"], i["id"]))
    return out


class SessionSource:
    """Lister and fetcher for :class:`hotato.monitor.Monitor` over a folder of
    LiveKit reporter or Pipecat observer sessions."""

    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        if not os.path.isdir(self.root):
            raise ValueError(
                f"--sessions {root!r} is not a folder; point it at the out_dir "
                "your HotatoReporter (LiveKit) or HotatoObserver (Pipecat) writes")
        self._wavs: Dict[str, str] = {}

    def lister(self, stack: str, creds: Any = None, since: Optional[float] = None,
               limit: int = 50, *, accept=None) -> List[dict]:
        items = []
        for it in find_sessions(self.root, stack, since=since):
            if accept is not None and not accept(it):
                continue
            items.append(it)
            self._wavs[it["id"]] = it.pop("_wav")
            if len(items) >= limit:
                break
        return items

    def fetcher(self, stack: str, ident: str, creds: Any, dest: str,
                allow_mono: bool = False) -> str:
        wav = self._wavs.get(ident)
        if wav is None:  # a retry after a restart: look the session up again
            for it in find_sessions(self.root, stack):
                self._wavs[it["id"]] = it.pop("_wav")
            wav = self._wavs.get(ident)
        if wav is None:
            raise FileNotFoundError(f"session {ident!r} is no longer under {self.root}")
        shutil.copyfile(wav, dest)
        return dest
