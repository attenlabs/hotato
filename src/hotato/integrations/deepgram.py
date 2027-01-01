"""Deepgram Voice Agent: import a session from the agent's own recording and
event log.

The Deepgram Voice Agent API is a live WebSocket
(``wss://agent.deepgram.com/v1/agent/converse``). Deepgram's API has no
endpoint that lists past agent conversations or returns their audio, so hotato
cannot pull Deepgram calls. What the agent process itself has is enough:

  1. the audio it sent and played, recorded on the agent's own clock: the
     caller's microphone stream and the agent's playback stream, as one
     two-channel WAV (supply the caller channel) or as two mono
     WAVs of the same sample rate;
  2. the server messages it received, written one JSON object per line
     (JSONL). These are the messages Deepgram's agent SDKs surface as events:
     ``Welcome`` (``request_id``), ``SettingsApplied``, ``ConversationText``
     (``role`` ``"user"``/``"assistant"``, ``content``),
     ``UserStartedSpeaking``, ``AgentThinking``, ``AgentStartedSpeaking``
     (``total_latency``, ``tts_latency``, ``ttt_latency``),
     ``AgentAudioDone``, ``FunctionCallRequest`` (``functions[]`` with
     ``id``/``name``/``arguments``), ``Error``, ``Warning``.

Deepgram's messages carry no timestamp, so the log needs one per line from
the client that wrote it. Accepted (first match wins): a relative offset in
seconds under ``t_sec``, ``offset_sec`` or ``t``; or an absolute time under
``timestamp``, ``ts``, ``received_at`` or ``time`` (epoch seconds, epoch
milliseconds, or ISO 8601), made relative to the earliest stamped line. A line
may be the bare message, or a wrapper that holds it under ``message``,
``event`` or ``data``. Lines with no timestamp are kept; their times are
``null``. Align the log's zero with the start of the recording for transcript
times to line up with the audio.

``hotato ingest --stack deepgram --event events.jsonl --stereo call.wav --caller-channel left``
imports a session this way, writes the two-channel WAV and a
``hotato.call-record.v1`` record (``--keep DIR``), and scans it for candidate
moments like every other ingest.

Field names marked "older SDKs" are read as aliases for earlier message
versions; every field is read defensively and nothing in the log is executed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import tempfile
import wave
from typing import Any, Dict, List, Optional, Tuple

from .call_record import (
    build_call_record,
    number,
    record_path_for,
    write_call_record,
)

__all__ = [
    "MAX_EVENT_LOG_BYTES",
    "load_event_log",
    "call_record_from_events",
    "two_channel_wav",
    "import_session",
]

MAX_EVENT_LOG_BYTES = 64 * 1024 * 1024

_REL_KEYS = ("t_sec", "offset_sec", "t")
_ABS_KEYS = ("timestamp", "ts", "received_at", "time")
_WRAP_KEYS = ("message", "event", "data")
_ROLE_MAP = {"user": "caller", "assistant": "agent", "agent": "agent"}


def _read_bytes(path: str) -> bytes:
    from ..errors import open_regular

    try:
        with open_regular(path, "rb") as fh:
            raw = fh.read(MAX_EVENT_LOG_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"cannot read the Deepgram event log {path!r}: {exc}") from exc
    if len(raw) > MAX_EVENT_LOG_BYTES:
        raise ValueError(
            f"the Deepgram event log {path!r} is larger than "
            f"{MAX_EVENT_LOG_BYTES // (1024 * 1024)} MiB; split the session")
    return raw


def load_event_log(path: str) -> Tuple[List[dict], str]:
    """Read a Deepgram Voice Agent event log. Accepts JSONL (one object per
    line, the recommended form), a JSON array of objects, or an object with an
    ``events`` list. Returns ``(entries, "sha256:<hex>")`` where the digest is
    over the file bytes. Raises ``ValueError`` naming the line of the first
    entry that is not a JSON object."""
    raw = _read_bytes(path)
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"the Deepgram event log {path!r} is not UTF-8") from exc
    stripped = text.strip()
    if not stripped:
        raise ValueError(f"the Deepgram event log {path!r} is empty")

    whole: Any = None
    if stripped[0] in "[{":
        try:
            whole = json.loads(stripped)
        except (ValueError, RecursionError):
            whole = None  # JSONL whose first line is an object
    if isinstance(whole, list):
        entries = whole
    elif isinstance(whole, dict) and isinstance(whole.get("events"), list):
        entries = whole["events"]
    elif isinstance(whole, dict):
        entries = [whole]
    else:
        entries = []
        for n, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except (ValueError, RecursionError) as exc:
                raise ValueError(
                    f"{path!r} line {n} is not JSON; a Deepgram event log is "
                    "one JSON object per line") from exc
    for i, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise ValueError(
                f"{path!r} entry {i} is not a JSON object; each event must be "
                "one Deepgram server message")
    return entries, digest


def _message(entry: dict) -> dict:
    if isinstance(entry.get("type"), str):
        return entry
    for key in _WRAP_KEYS:
        inner = entry.get(key)
        if isinstance(inner, dict) and isinstance(inner.get("type"), str):
            return inner
    return {}


def _entry_times(entries: List[dict]) -> List[Optional[float]]:
    """Seconds since the session's zero for each entry, or ``None``."""
    from .. import capture as _cap

    rel: List[Optional[float]] = []
    absolute: List[Optional[float]] = []
    for entry in entries:
        r = None
        for key in _REL_KEYS:
            r = number(entry.get(key))
            if r is not None:
                break
        a = None
        if r is None:
            for key in _ABS_KEYS:
                if key in entry:
                    a = _cap._as_epoch(entry.get(key))
                    if a is not None:
                        break
        rel.append(r)
        absolute.append(a)
    stamped = [a for a in absolute if a is not None]
    base = min(stamped) if stamped else None
    out: List[Optional[float]] = []
    for r, a in zip(rel, absolute):
        if r is not None:
            out.append(round(r, 3))
        elif a is not None and base is not None:
            out.append(round(a - base, 3))
        else:
            out.append(None)
    return out


def _s(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def call_record_from_events(entries: List[dict], *, call_id: Optional[str] = None,
                            digest: Optional[str] = None,
                            audio_path: Optional[str] = None) -> dict:
    """Map Deepgram Voice Agent server messages to a ``hotato.call-record.v1``
    record. ``call_id`` defaults to the ``Welcome`` message's ``request_id``,
    else a name derived from the log's digest."""
    times = _entry_times(entries)
    counts: Dict[str, int] = {}
    segments: List[Dict[str, Any]] = []
    tool_calls: List[Dict[str, Any]] = []
    user_started: List[float] = []
    agent_started: List[Dict[str, Any]] = []
    agent_done: List[float] = []
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    request_id = None

    for entry, t in zip(entries, times):
        msg = _message(entry)
        kind = _s(msg.get("type"))
        if not kind:
            continue
        counts[kind] = counts.get(kind, 0) + 1
        if kind == "Welcome":
            # request_id is current; session_id is the older SDKs' name.
            request_id = request_id or _s(msg.get("request_id")) or _s(
                msg.get("session_id"))
        elif kind == "ConversationText":
            text = _s(msg.get("content"))
            if text is None:
                continue
            role = str(msg.get("role") or "").strip().lower()
            segments.append({"role": _ROLE_MAP.get(role, role or None),
                             "text": text, "start": t, "end": None})
        elif kind == "UserStartedSpeaking":
            if t is not None:
                user_started.append(t)
        elif kind == "AgentStartedSpeaking":
            item: Dict[str, Any] = {"t_sec": t}
            for key in ("total_latency", "tts_latency", "ttt_latency"):
                v = number(msg.get(key))
                if v is not None:
                    item[key] = v
            agent_started.append(item)
        elif kind == "AgentAudioDone":
            if t is not None:
                agent_done.append(t)
        elif kind == "FunctionCallRequest":
            funcs = msg.get("functions")
            if isinstance(funcs, list):
                for f in funcs:
                    if isinstance(f, dict) and _s(f.get("name")):
                        tool_calls.append({"name": _s(f.get("name")),
                                           "t_sec": t, "id": _s(f.get("id"))})
            elif _s(msg.get("function_name")):  # older SDKs
                tool_calls.append({"name": _s(msg.get("function_name")),
                                   "t_sec": t,
                                   "id": _s(msg.get("function_call_id"))})
        elif kind in ("Error", "Warning"):
            item = {"t_sec": t,
                    "code": _s(msg.get("code")),
                    "description": _s(msg.get("description"))
                    or _s(msg.get("message"))}
            (errors if kind == "Error" else warnings).append(item)

    if not counts:
        raise ValueError(
            "the event log holds no Deepgram Voice Agent messages (no entry "
            "has a string 'type', bare or under message/event/data)")
    cid = _s(call_id) or request_id
    if not cid:
        cid = "deepgram-" + (digest or "sha256:unknown").split(":", 1)[-1][:16]
    stamped = [t for t in times if t is not None]
    record = build_call_record(
        stack="deepgram",
        call_id=cid,
        authority="client_event_log",
        duration_sec=round(max(stamped), 3) if stamped else None,
        audio_path=audio_path,
        audio_channels="dual" if audio_path else None,
        segments=segments,
        tool_calls=tool_calls,
        timing={
            "user_started_speaking_sec": user_started,
            "agent_started_speaking": agent_started,
            "agent_audio_done_sec": agent_done,
        },
        provider={
            "request_id": request_id,
            "event_log_sha256": digest,
            "message_counts": dict(sorted(counts.items())),
            "errors": errors or None,
            "warnings": warnings or None,
            "stamped_events": len(stamped),
        },
    )
    # A log and a path alone do not identify which track contains user audio.
    record["audio"].update(caller_channel=None, agent_channel=None)
    return record


def _check_stereo(path: str) -> None:
    from .. import capture as _cap

    ch = _cap._wav_channels(path)
    if ch != 2:
        raise ValueError(
            f"{path!r} is not a 2-channel PCM WAV (found "
            f"{'unreadable' if ch is None else ch}); record one party per channel")


def two_channel_wav(*, dest: str, stereo: Optional[str] = None,
                    caller: Optional[str] = None,
                    agent: Optional[str] = None, aligned: bool = False) -> str:
    """Produce the two-channel WAV at ``dest``: copy a 2-channel ``stereo``
    file, or interleave two mono WAVs (``caller`` -> channel 0, ``agent`` ->
    channel 1). The mono files must share a sample rate (no resampling); the
    shorter one is padded with silence at its end. Raises ``ValueError`` for
    any other shape."""
    from .._engine.audio import write_wav
    from ..core import _read_wav as read_wav

    if stereo and (caller or agent):
        raise ValueError("pass --stereo, or --caller with --agent, not both")
    if stereo:
        _check_stereo(stereo)
        if os.path.abspath(stereo) != os.path.abspath(dest):
            shutil.copyfile(stereo, dest)
        return dest
    if not (caller and agent):
        raise ValueError(
            "the Deepgram import needs the session audio: --stereo FILE (2 "
            "channels), or --caller FILE with --agent FILE (mono each)")
    sigs = []
    for label, path in (("caller", caller), ("agent", agent)):
        try:
            sig = read_wav(path)
        except (OSError, EOFError, ValueError, RuntimeError, wave.Error,
                struct.error) as exc:
            raise ValueError(f"cannot read the {label} WAV {path!r}: {exc}") from exc
        if sig.num_channels != 1:
            raise ValueError(
                f"the {label} WAV {path!r} has {sig.num_channels} channels; "
                "pass one mono WAV per party")
        sigs.append(sig)
    if sigs[0].sample_rate != sigs[1].sample_rate:
        raise ValueError(
            f"the caller WAV is {sigs[0].sample_rate} Hz and the agent WAV is "
            f"{sigs[1].sample_rate} Hz; record both at one sample rate")
    a, b = sigs[0].channels[0], sigs[1].channels[0]
    from ..channels import pair_alignment

    pair_alignment(len(a) / sigs[0].sample_rate, len(b) / sigs[1].sample_rate, aligned)
    n = max(len(a), len(b))
    a = list(a) + [0.0] * (n - len(a))
    b = list(b) + [0.0] * (n - len(b))
    write_wav(dest, sigs[0].sample_rate, [a, b])
    return dest


def import_session(events_path: str, *, stereo: Optional[str] = None,
                   caller: Optional[str] = None, agent: Optional[str] = None,
                   keep: Optional[str] = None, wav_out: Optional[str] = None,
                   call_id: Optional[str] = None, aligned: bool = False,
                   caller_channel: Optional[int] = None,
                   agent_channel: Optional[int] = None) -> dict:
    """Import one Deepgram Voice Agent session. Returns ``{"record", "wav",
    "record_path"}``. With ``keep`` the WAV and record are written into that
    directory as ``deepgram__<id>.wav`` / ``deepgram__<id>.call.json``;
    otherwise the WAV goes to ``wav_out`` (or a temp file) and no record file
    is written."""
    from .. import capture as _cap

    entries, digest = load_event_log(events_path)
    record = call_record_from_events(entries, call_id=call_id, digest=digest)
    if stereo and caller_channel is None:
        # Report unusable media before asking for a mapping that cannot help.
        _check_stereo(stereo)
    caller_index, agent_index = _cap._channel_pair(
        "deepgram", caller_channel, agent_channel, known=None if stereo else 0)
    if keep:
        os.makedirs(keep, exist_ok=True)
        wav = os.path.join(keep, f"deepgram__{_cap._safe_id(record['call_id'])}.wav")
    elif wav_out:
        wav = wav_out
    else:
        fd, wav = tempfile.mkstemp(prefix="hotato-deepgram-", suffix=".wav")
        os.close(fd)
        try:
            two_channel_wav(dest=wav, stereo=stereo, caller=caller, agent=agent, aligned=aligned)
        except BaseException:
            try:
                os.unlink(wav)
            except OSError:
                pass
            raise
    if keep or wav_out:
        two_channel_wav(dest=wav, stereo=stereo, caller=caller, agent=agent, aligned=aligned)
    record["audio"].update({"path": wav, "channels": "dual",
                            "caller_channel": caller_index, "agent_channel": agent_index})
    if stereo:
        # A stereo file does not say its sides: keep who chose them.
        chosen = caller_channel is not None or agent_channel is not None
        record["audio"]["channel_source"] = "user" if chosen else "assumed"
    record_path = None
    if keep:
        record_path = write_call_record(record_path_for(wav), record)
    return {"record": record, "wav": wav, "record_path": record_path}
