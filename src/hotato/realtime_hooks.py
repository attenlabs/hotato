"""Live hooks for speech-to-speech realtime APIs: record a session from the
messages your WebSocket client already sends and receives, then score it.

OpenAI Realtime, xAI's Grok Voice Agent API, Google's Gemini Live API and the
Deepgram Voice Agent API are live sockets. None of them stores a session's
audio for a later download, so hotato cannot pull them. The client that runs
the socket sees everything hotato needs: the caller audio it sends, the agent
audio it receives, and the server's turn events. Hand each message to a
:class:`RealtimeRecorder` and call :meth:`RealtimeRecorder.finish` when the
session ends::

    from hotato.realtime_hooks import RealtimeRecorder

    rec = RealtimeRecorder("openai-realtime", out_dir="hotato-output")
    ...
    await ws.send(json.dumps(msg)); rec.client_event(msg)        # every sent message
    msg = json.loads(await ws.recv()); rec.server_event(msg)     # every received message
    ...
    report = rec.finish()      # session.wav, events.jsonl, session.call.json,
                               # turn-taking.json, summary.txt

For Deepgram, whose audio travels as binary frames, pass the bytes with
:meth:`RealtimeRecorder.caller_audio` / :meth:`RealtimeRecorder.agent_audio`
and the JSON messages with ``client_event`` / ``server_event``.

How the two channels are laid out (one timeline, seconds from the first
message):

  * caller (channel 0): each audio chunk the client sends is placed at the
    time it was sent, or appended straight after the previous chunk when it
    arrives within 0.2 s of that point (``gap_tolerance_sec``), so send
    jitter does not open gaps. A microphone stream is sent in real time, so
    this is when the caller spoke.
  * agent (channel 1): the server streams audio faster than real time, so
    arrival time is not playback time. Each chunk is placed where a client
    that plays audio as it arrives would play it: at its arrival, or right
    after the agent audio already queued, whichever is later. When the
    protocol reports an interruption (the server detected caller speech, or
    the client truncated the agent's item), the audio still queued after
    that moment is dropped, the way a client flushes its playback buffer, and
    later deltas for the interrupted item are ignored (OpenAI / xAI carry an
    ``item_id``; Gemini and Deepgram audio does not, so there only the queue
    is flushed).
    If your client taps what the speaker actually played, pass it with
    ``agent_audio(pcm, rate, t_sec=..., queued=False)`` to place it exactly.

Pass ``t_sec`` to any method to stamp a message yourself (a replay, a test);
otherwise the recorder reads a monotonic clock. :func:`replay` rebuilds a
session from a JSONL log of ``{"dir": "client"|"server", "t_sec": .., "event":
{..}}`` lines, so a session logged in production can be scored later, offline.

Content: transcripts reported by the protocol go into the call record
(``hotato.call-record.v1``, ``authority`` ``client_event_log``); function
arguments are never stored. Every message is read as data: only named fields
are used, nothing in a message is executed. Stdlib only, no network.

Protocol message names used (each from the provider's public API reference):

  openai-realtime / xai-realtime (the xAI API uses the same event names):
    client ``session.update`` (``session.audio.<side>.format`` ``{type,
    rate}`` with ``audio/pcm``, ``audio/pcmu`` or ``audio/pcma``, or the
    earlier ``<side>_audio_format`` ``pcm16`` / ``g711_ulaw`` / ``g711_alaw``;
    G.711 is decoded), ``input_audio_buffer.append`` (``audio``, base64),
    ``conversation.item.truncate`` (``item_id``, ``audio_end_ms``);
    server ``session.created`` (``session.id``),
    ``response.output_audio.delta`` (``item_id``, ``delta``) and its earlier
    name ``response.audio.delta``, ``input_audio_buffer.speech_started``
    (``item_id``, ``audio_start_ms``), ``input_audio_buffer.speech_stopped``,
    ``conversation.item.input_audio_transcription.completed`` (``item_id``,
    ``transcript``), ``response.output_audio_transcript.done`` (and
    ``response.audio_transcript.done``) (``item_id``, ``transcript``),
    ``response.function_call_arguments.done`` (``name``, ``call_id``),
    ``error``.
  gemini-live:
    client ``realtimeInput.audio`` (``data``, ``mimeType``
    ``audio/pcm;rate=16000``) and the older ``realtimeInput.mediaChunks[]``;
    server ``serverContent.modelTurn.parts[].inlineData`` (``data``,
    ``mimeType`` ``audio/pcm;rate=24000``), ``serverContent.interrupted``,
    ``serverContent.turnComplete``, ``serverContent.inputTranscription.text``,
    ``serverContent.outputTranscription.text``,
    ``toolCall.functionCalls[]`` (``name``, ``id``).
  deepgram (Voice Agent): binary audio both ways; client ``Settings``
    (``audio.input.sample_rate``, ``audio.output.sample_rate``); server
    ``Welcome`` (``request_id``), ``UserStartedSpeaking``,
    ``AgentStartedSpeaking``, ``AgentAudioDone``, ``ConversationText``
    (``role``, ``content``), ``FunctionCallRequest`` (``functions[]``),
    ``Error``.
"""

from __future__ import annotations

import array
import base64
import binascii
import json
import os
import re
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

from .integrations.call_record import build_call_record, iso_utc, write_call_record

__all__ = [
    "PROTOCOLS",
    "RealtimeRecorder",
    "replay",
]

PROTOCOLS = ("openai-realtime", "xai-realtime", "gemini-live", "deepgram")

DEFAULT_OUT_DIR = "hotato-output"
DEFAULT_SAMPLE_RATE = 16000
DEFAULT_GAP_TOLERANCE_SEC = 0.2
DEFAULT_MAX_EVENTS = 10000
# A single base64 audio chunk larger than this is refused (a realtime chunk is
# tens of milliseconds; 16 MB decoded is minutes of audio).
_MAX_CHUNK_BYTES = 16 * 1024 * 1024

# Documented default PCM16 rates per protocol (input, output).
_DEFAULT_RATES = {
    "openai-realtime": (24000, 24000),
    "xai-realtime": (24000, 24000),
    "gemini-live": (16000, 24000),
    "deepgram": (16000, 24000),
}

_RATE_IN_MIME = re.compile(r"rate=(\d{3,6})")


def _str(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return int(value)


def _pcm16(raw: bytes) -> "array.array[int]":
    a = array.array("h")
    a.frombytes(raw[: len(raw) - (len(raw) % 2)])
    if sys.byteorder == "big":
        a.byteswap()
    return a


def _resample(a: "array.array[int]", src: int, dst: int) -> "array.array[int]":
    if src == dst or src <= 0 or not a:
        return a
    n_out = int(len(a) * dst / src)
    last = len(a) - 1
    return array.array("h", (a[min(last, int(i * src / dst))] for i in range(n_out)))


def _ulaw_byte(b: int) -> int:
    u = ~b & 0xFF
    sample = ((((u & 0x0F) << 3) + 0x84) << ((u >> 4) & 0x07)) - 0x84
    return -sample if u & 0x80 else sample


def _alaw_byte(b: int) -> int:
    a = b ^ 0x55
    exp, mant = (a >> 4) & 0x07, a & 0x0F
    sample = (mant << 4) + 8 if exp == 0 else ((mant << 4) + 0x108) << (exp - 1)
    return sample if a & 0x80 else -sample


_ULAW = [_ulaw_byte(i) for i in range(256)]
_ALAW = [_alaw_byte(i) for i in range(256)]


def _to_pcm16(raw: bytes, codec: str) -> bytes:
    """G.711 u-law / A-law bytes -> 16-bit little-endian PCM; PCM16 unchanged."""
    if codec == "pcm16" or not raw:
        return raw
    table = _ULAW if codec == "pcmu" else _ALAW
    out = array.array("h", (table[b] for b in raw))
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


# OpenAI / xAI audio format names -> (codec, sample rate or None for "keep").
_OPENAI_FORMATS = {
    "audio/pcm": ("pcm16", None), "pcm16": ("pcm16", None),
    "audio/pcmu": ("pcmu", 8000), "g711_ulaw": ("pcmu", 8000),
    "audio/pcma": ("pcma", 8000), "g711_alaw": ("pcma", 8000),
}


def _b64(value: Any) -> bytes:
    if not isinstance(value, str) or not value:
        return b""
    if len(value) > _MAX_CHUNK_BYTES * 4 // 3 + 4:
        raise ValueError("audio chunk exceeds the per-message size limit")
    try:
        return base64.b64decode(value, validate=False)
    except (binascii.Error, ValueError):
        return b""


def _rate_from_mime(mime: Any, default: int) -> int:
    m = _RATE_IN_MIME.search(mime) if isinstance(mime, str) else None
    if m:
        rate = int(m.group(1))
        if 4000 <= rate <= 192000:
            return rate
    return default


class _Track:
    """One party's PCM16 mono samples on the shared timeline."""

    def __init__(self, rate: int, tolerance_sec: float):
        self.rate = rate
        self.tolerance = int(tolerance_sec * rate)
        self.samples = array.array("h")

    def place(self, t_sec: float, data: "array.array[int]", *, append_within_tolerance: bool) -> float:
        """Write ``data`` starting at ``t_sec``; returns the start used."""
        start = max(0, int(round(t_sec * self.rate)))
        n = len(self.samples)
        if append_within_tolerance and start <= n + self.tolerance:
            start = n
        if start > n:
            self.samples.frombytes(bytes(2 * (start - n)))
            self.samples.extend(data)
        elif start == n:
            self.samples.extend(data)
        else:  # overwrite in place (an exact tap placed over earlier audio)
            end = start + len(data)
            if end > n:
                self.samples.frombytes(bytes(2 * (end - n)))
            self.samples[start:end] = data
        return start / self.rate

    def cut(self, t_sec: float) -> None:
        idx = max(0, int(round(t_sec * self.rate)))
        if idx < len(self.samples):
            del self.samples[idx:]

    @property
    def end_sec(self) -> float:
        return len(self.samples) / self.rate

    def pcm(self) -> bytes:
        out = array.array("h", self.samples)
        if sys.byteorder == "big":
            out.byteswap()
        return out.tobytes()


class RealtimeRecorder:
    """Record one realtime session from its messages and score it at the end.

    ``protocol`` is one of :data:`PROTOCOLS`. Keyword limits are those of
    :func:`hotato.turn_checks.check_recording`. ``include_content=False``
    leaves transcript text out of ``events.jsonl`` and the call record."""

    def __init__(
        self,
        protocol: str,
        *,
        out_dir: str = DEFAULT_OUT_DIR,
        label: Optional[str] = None,
        include_content: bool = True,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        gap_tolerance_sec: float = DEFAULT_GAP_TOLERANCE_SEC,
        max_events: int = DEFAULT_MAX_EVENTS,
        clock: Optional[Callable[[], float]] = None,
        **limits: Optional[float],
    ):
        protocol = (protocol or "").strip().lower()
        if protocol not in PROTOCOLS:
            raise ValueError(
                f"unknown realtime protocol {protocol!r}; choose one of "
                f"{', '.join(PROTOCOLS)}")
        self.protocol = protocol
        self.out_dir = out_dir
        self.label = label
        self.include_content = include_content
        self.sample_rate = int(sample_rate)
        self.max_events = max_events
        self.limits = limits
        self.input_rate, self.output_rate = _DEFAULT_RATES[protocol]
        self.input_codec = self.output_codec = "pcm16"
        self.session_id: Optional[str] = None
        self.events: List[Dict[str, Any]] = []
        self.dropped_events = 0
        self.segments: List[Dict[str, Any]] = []
        self.tool_calls: List[Dict[str, Any]] = []
        self.report: Any = None
        self.error: Optional[BaseException] = None
        self.run_dir: Optional[str] = None
        self._clock = clock or time.monotonic
        self._t0: Optional[float] = None
        self._wall_start: Optional[float] = None
        self._caller = _Track(self.sample_rate, gap_tolerance_sec)
        self._agent = _Track(self.sample_rate, gap_tolerance_sec)
        self._agent_cursor = 0.0
        self._item_start: Dict[str, float] = {}
        # Agent items playing (or queued) when the caller interrupted: deltas
        # for them that arrive later are dropped, as a flushing client would.
        self._cancelled_items: set = set()
        self._caller_speech_start: Dict[str, float] = {}
        self._agent_turn_start: Optional[float] = None
        self._done = False

    # -- clock ---------------------------------------------------------------

    def _now(self, t_sec: Optional[float]) -> float:
        if t_sec is not None:
            if self._t0 is None:
                self._t0 = 0.0
                self._wall_start = time.time()
            return max(0.0, float(t_sec))
        now = self._clock()
        if self._t0 is None:
            self._t0 = now
            self._wall_start = time.time()
        return max(0.0, now - self._t0)

    # -- audio ---------------------------------------------------------------

    def caller_audio(self, pcm16: bytes, sample_rate: Optional[int] = None,
                     t_sec: Optional[float] = None) -> None:
        """Caller audio as sent (16-bit little-endian mono PCM)."""
        if self._done or not pcm16:
            return
        t = self._now(t_sec)
        data = _resample(_pcm16(pcm16), int(sample_rate or self.input_rate), self.sample_rate)
        self._caller.place(t, data, append_within_tolerance=True)

    def agent_audio(self, pcm16: bytes, sample_rate: Optional[int] = None,
                    t_sec: Optional[float] = None, *, item_id: Optional[str] = None,
                    queued: bool = True) -> None:
        """Agent audio as received. ``queued=True`` (the default) places it on
        the modelled playback queue; ``queued=False`` places it exactly at
        ``t_sec`` (audio tapped from the speaker)."""
        if self._done or not pcm16:
            return
        t = self._now(t_sec)
        if item_id and item_id in self._cancelled_items:
            return
        data = _resample(_pcm16(pcm16), int(sample_rate or self.output_rate), self.sample_rate)
        if queued:
            start = self._agent.place(max(t, self._agent_cursor), data,
                                      append_within_tolerance=False)
        else:
            start = self._agent.place(t, data, append_within_tolerance=False)
        self._agent_cursor = max(self._agent_cursor, start + len(data) / self.sample_rate)
        if item_id and item_id not in self._item_start:
            self._item_start[item_id] = start
        if self._agent_turn_start is None:
            self._agent_turn_start = start

    def interrupt(self, t_sec: Optional[float] = None, *, reason: str = "interruption") -> None:
        """Drop agent audio still queued after ``t_sec`` (the client flushed its
        playback buffer)."""
        t = self._now(t_sec)
        self._cancelled_items.update(self._item_start)
        if self._agent_cursor > t:
            self._agent.cut(t)
            self._agent_cursor = t
            self._log({"event": "agent_playback_flushed", "reason": reason}, t)

    def _truncate_item(self, item_id: Optional[str], audio_end_ms: Optional[int], t: float) -> None:
        start = self._item_start.get(item_id or "")
        if item_id:
            self._cancelled_items.add(item_id)
        if start is None or audio_end_ms is None:
            self.interrupt(t, reason="truncate")
            return
        cut_at = start + max(0, audio_end_ms) / 1000.0
        if self._agent_cursor > cut_at:
            self._agent.cut(cut_at)
            self._agent_cursor = cut_at
        self._log({"event": "agent_item_truncated", "item_id": item_id,
                   "audio_end_ms": audio_end_ms}, t)

    # -- messages ------------------------------------------------------------

    def client_event(self, msg: Any, t_sec: Optional[float] = None) -> None:
        """A JSON message the client sent (a dict, or its JSON text)."""
        msg = self._as_dict(msg)
        if self._done or msg is None:
            return
        t = self._now(t_sec)
        getattr(self, "_client_" + self.protocol.replace("-", "_"))(msg, t)

    def server_event(self, msg: Any, t_sec: Optional[float] = None) -> None:
        """A JSON message the server sent (a dict, or its JSON text)."""
        msg = self._as_dict(msg)
        if self._done or msg is None:
            return
        t = self._now(t_sec)
        getattr(self, "_server_" + self.protocol.replace("-", "_"))(msg, t)

    @staticmethod
    def _as_dict(msg: Any) -> Optional[dict]:
        if isinstance(msg, (bytes, bytearray)):
            msg = msg.decode("utf-8", "replace")
        if isinstance(msg, str):
            try:
                msg = json.loads(msg)
            except ValueError:
                return None
        return msg if isinstance(msg, dict) else None

    # OpenAI Realtime (and xAI, which uses the same event names)

    def _openai_session(self, sess: Any) -> None:
        """Audio format per side from a session object: ``audio.<side>.format``
        (``{type: audio/pcm|audio/pcmu|audio/pcma, rate}``) or the earlier
        ``<side>_audio_format`` string (``pcm16``, ``g711_ulaw``, ``g711_alaw``).
        G.711 is 8 kHz and is decoded to PCM16 before it is placed."""
        if not isinstance(sess, dict):
            return
        audio = sess.get("audio") if isinstance(sess.get("audio"), dict) else {}
        for side in ("input", "output"):
            block = audio.get(side) if isinstance(audio.get(side), dict) else {}
            fmt = block.get("format")
            name, rate = None, None
            if isinstance(fmt, dict):
                name, rate = _str(fmt.get("type")), _int(fmt.get("rate"))
            elif isinstance(fmt, str):
                name = _str(fmt)
            legacy = _str(sess.get(f"{side}_audio_format"))
            if name is None and legacy is not None:
                name = legacy
            codec, fixed_rate = _OPENAI_FORMATS.get((name or "").lower(), (None, None))
            if codec is not None:
                setattr(self, f"{side}_codec", codec)
            rate = fixed_rate or rate
            if rate and 4000 <= rate <= 192000:
                setattr(self, f"{side}_rate", rate)

    def _client_openai_realtime(self, msg: dict, t: float) -> None:
        typ = msg.get("type")
        if typ == "session.update":
            self._openai_session(msg.get("session"))
        elif typ == "input_audio_buffer.append":
            self.caller_audio(_to_pcm16(_b64(msg.get("audio")), self.input_codec),
                              self.input_rate, t)
        elif typ == "conversation.item.truncate":
            self._truncate_item(_str(msg.get("item_id")), _int(msg.get("audio_end_ms")), t)

    def _server_openai_realtime(self, msg: dict, t: float) -> None:
        typ = msg.get("type")
        if typ in ("session.created", "session.updated"):
            sess = msg.get("session") if isinstance(msg.get("session"), dict) else {}
            self.session_id = self.session_id or _str(sess.get("id"))
            self._openai_session(sess)  # the server echoes the formats in effect
        elif typ in ("response.output_audio.delta", "response.audio.delta"):
            self.agent_audio(_to_pcm16(_b64(msg.get("delta")), self.output_codec),
                             self.output_rate, t, item_id=_str(msg.get("item_id")))
        elif typ == "input_audio_buffer.speech_started":
            item = _str(msg.get("item_id"))
            self._caller_speech_start[item or ""] = t
            self.interrupt(t, reason="speech_started")
            self._log({"event": "user_started_speaking", "item_id": item,
                       "audio_start_ms": _int(msg.get("audio_start_ms"))}, t)
        elif typ == "input_audio_buffer.speech_stopped":
            self._log({"event": "user_stopped_speaking", "item_id": _str(msg.get("item_id")),
                       "audio_end_ms": _int(msg.get("audio_end_ms"))}, t)
        elif typ == "conversation.item.input_audio_transcription.completed":
            item = _str(msg.get("item_id")) or ""
            self._segment("caller", msg.get("transcript"),
                          self._caller_speech_start.get(item), t)
        elif typ in ("response.output_audio_transcript.done", "response.audio_transcript.done"):
            item = _str(msg.get("item_id")) or ""
            self._segment("agent", msg.get("transcript"), self._item_start.get(item), t)
        elif typ == "response.function_call_arguments.done":
            self._tool(_str(msg.get("name")), _str(msg.get("call_id")), t)
        elif typ == "error":
            err = msg.get("error") if isinstance(msg.get("error"), dict) else {}
            self._log({"event": "error", "code": _str(err.get("code")),
                       "error_type": _str(err.get("type"))}, t)

    _client_xai_realtime = _client_openai_realtime
    _server_xai_realtime = _server_openai_realtime

    # Gemini Live

    def _client_gemini_live(self, msg: dict, t: float) -> None:
        rin = msg.get("realtimeInput")
        if not isinstance(rin, dict):
            return
        chunks: List[Any] = []
        if isinstance(rin.get("audio"), dict):
            chunks.append(rin["audio"])
        if isinstance(rin.get("mediaChunks"), list):
            chunks.extend(rin["mediaChunks"])
        for ch in chunks:
            if not isinstance(ch, dict):
                continue
            mime = ch.get("mimeType")
            if isinstance(mime, str) and not mime.startswith("audio/pcm"):
                continue
            self.caller_audio(_b64(ch.get("data")), _rate_from_mime(mime, self.input_rate), t)

    def _server_gemini_live(self, msg: dict, t: float) -> None:
        sc = msg.get("serverContent")
        if isinstance(sc, dict):
            if sc.get("interrupted") is True:
                self.interrupt(t, reason="interrupted")
                self._log({"event": "interrupted"}, t)
            turn = sc.get("modelTurn") if isinstance(sc.get("modelTurn"), dict) else {}
            parts = turn.get("parts") if isinstance(turn.get("parts"), list) else []
            for part in parts:
                inline = part.get("inlineData") if isinstance(part, dict) else None
                if not isinstance(inline, dict):
                    continue
                mime = inline.get("mimeType")
                if isinstance(mime, str) and not mime.startswith("audio/pcm"):
                    continue
                self.agent_audio(_b64(inline.get("data")),
                                 _rate_from_mime(mime, self.output_rate), t)
            itx = sc.get("inputTranscription")
            if isinstance(itx, dict):
                self._fragment("caller", itx.get("text"), t)
            otx = sc.get("outputTranscription")
            if isinstance(otx, dict):
                self._fragment("agent", otx.get("text"),
                               t if self._agent_turn_start is None else self._agent_turn_start)
            if sc.get("turnComplete") is True:
                self._agent_turn_start = None
                self._log({"event": "turn_complete"}, t)
        tc = msg.get("toolCall")
        if isinstance(tc, dict) and isinstance(tc.get("functionCalls"), list):
            for fc in tc["functionCalls"]:
                if isinstance(fc, dict):
                    self._tool(_str(fc.get("name")), _str(fc.get("id")), t)

    # Deepgram Voice Agent (audio arrives as binary frames: caller_audio /
    # agent_audio; these are the JSON messages)

    def _client_deepgram(self, msg: dict, t: float) -> None:
        if msg.get("type") != "Settings":
            return
        audio = msg.get("audio") if isinstance(msg.get("audio"), dict) else {}
        for side, attr in (("input", "input_rate"), ("output", "output_rate")):
            block = audio.get(side) if isinstance(audio.get(side), dict) else {}
            rate = _int(block.get("sample_rate"))
            if rate and 4000 <= rate <= 192000:
                setattr(self, attr, rate)

    def _server_deepgram(self, msg: dict, t: float) -> None:
        typ = msg.get("type")
        if typ == "Welcome":
            self.session_id = self.session_id or _str(msg.get("request_id"))
        elif typ == "UserStartedSpeaking":
            self.interrupt(t, reason="UserStartedSpeaking")
            self._log({"event": "user_started_speaking"}, t)
        elif typ == "AgentStartedSpeaking":
            self._agent_turn_start = max(t, self._agent_cursor)
            self._log({"event": "agent_started_speaking",
                       "total_latency": msg.get("total_latency")
                       if isinstance(msg.get("total_latency"), (int, float)) else None}, t)
        elif typ == "AgentAudioDone":
            self._log({"event": "agent_audio_done"}, t)
        elif typ == "ConversationText":
            role = {"user": "caller", "assistant": "agent"}.get(
                str(msg.get("role") or "").lower())
            if role:
                start = self._agent_turn_start if role == "agent" else None
                self._segment(role, msg.get("content"), start, t)
        elif typ == "FunctionCallRequest":
            fns = msg.get("functions") if isinstance(msg.get("functions"), list) else []
            for fn in fns:
                if isinstance(fn, dict):
                    self._tool(_str(fn.get("name")), _str(fn.get("id")), t)
        elif typ == "Error":
            self._log({"event": "error", "code": _str(msg.get("code"))}, t)

    # -- bookkeeping -----------------------------------------------------------

    def _log(self, rec: Dict[str, Any], t: float) -> None:
        if len(self.events) >= self.max_events:
            self.dropped_events += 1
            return
        rec = {k: v for k, v in rec.items() if v is not None}
        rec["t_sec"] = round(t, 3)
        self.events.append(rec)

    def _segment(self, role: str, text: Any, start: Optional[float], t: float) -> None:
        text = _str(text)
        if text is None:
            return
        self.segments.append({
            "role": role,
            "text": text if self.include_content else None,
            "start": round(start, 3) if start is not None else round(t, 3),
            "end": None,
        })
        self._log({"event": f"{role}_transcript",
                   "text": text if self.include_content else None}, t)

    def _fragment(self, role: str, text: Any, t: float) -> None:
        """Gemini streams transcription in pieces: extend the open segment of the
        same role, else open a new one."""
        if not isinstance(text, str) or not text:
            return
        last = self.segments[-1] if self.segments else None
        if last is not None and last["role"] == role and last.get("_open"):
            if self.include_content:
                last["text"] = (last["text"] or "") + text
            return
        self.segments.append({
            "role": role,
            "text": text if self.include_content else None,
            "start": round(t, 3),
            "end": None,
            "_open": True,
        })

    def _tool(self, name: Optional[str], call_id: Optional[str], t: float) -> None:
        if not name:
            return
        self.tool_calls.append({"name": name, "t_sec": round(t, 3), "id": call_id})
        self._log({"event": "function_call", "function": name, "call_id": call_id}, t)

    # -- the end ---------------------------------------------------------------

    def finish(self):
        """Write the files, score the recording and return the
        :class:`hotato.turn_checks.TurnTakingReport`. Runs once; later calls
        return the first result (or raise the first error)."""
        if not self._done:
            self._done = True
            try:
                self.report = self._finish_once()
            except BaseException as exc:
                self.error = exc
                raise
        if self.error is not None:
            raise self.error
        return self.report

    def _run_name(self) -> str:
        if self.label:
            safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in self.label)
            return safe.strip(".") or "session"
        stamp = self._wall_start if self._wall_start is not None else time.time()
        return f"{self.protocol}-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(stamp))

    def _finish_once(self):
        from .turn_checks import NotJudgedError, check_recording, write_stereo_wav

        run_dir = os.path.join(self.out_dir, self._run_name())
        os.makedirs(run_dir, exist_ok=True)
        self.run_dir = run_dir
        for seg in self.segments:
            seg.pop("_open", None)
        with open(os.path.join(run_dir, "events.jsonl"), "w", encoding="utf-8") as fh:
            for ev in self.events:
                fh.write(json.dumps(ev, sort_keys=True) + "\n")
            if self.dropped_events:
                fh.write(json.dumps({"event": "hotato_dropped_events",
                                     "count": self.dropped_events}) + "\n")
        wav = os.path.join(run_dir, "session.wav")
        record = build_call_record(
            stack=self.protocol,
            call_id=self.session_id or self._run_name(),
            authority="client_event_log",
            started_at=iso_utc(self._wall_start),
            duration_sec=round(max(self._caller.end_sec, self._agent.end_sec), 3),
            audio_path=wav,
            audio_channels="dual",
            segments=self.segments,
            tool_calls=self.tool_calls,
        )
        write_call_record(os.path.join(run_dir, "session.call.json"), record)
        if not self._caller.samples or not self._agent.samples:
            missing = [side for side, tr in (("caller", self._caller), ("agent", self._agent))
                       if not tr.samples]
            raise RuntimeError(
                f"no {' or '.join(missing)} audio reached the recorder: pass every "
                "message the client sends to client_event (caller audio) and every "
                "message it receives to server_event (agent audio); for binary "
                "audio frames use caller_audio / agent_audio.")
        write_stereo_wav(wav, self._caller.pcm(), self._agent.pcm(), self.sample_rate)
        try:
            report = check_recording(wav, label=self.label, **self.limits)
        except NotJudgedError as exc:
            report = exc.report  # written down like any call that did not pass
        with open(os.path.join(run_dir, "turn-taking.json"), "w", encoding="utf-8") as fh:
            json.dump(report.to_dict(), fh, indent=2, sort_keys=True)
            fh.write("\n")
        summary = report.summary()
        if not report.passed:
            summary += "\n" + report.failure_message()
        with open(os.path.join(run_dir, "summary.txt"), "w", encoding="utf-8") as fh:
            fh.write(summary + "\n")
        return report


def replay(protocol: str, lines: Iterable[Any], **kwargs: Any) -> RealtimeRecorder:
    """Rebuild a session from logged messages and score it. Each line (a dict
    or JSON text) is ``{"dir": "client"|"server", "t_sec": <float>, "event":
    {...}}``; binary audio may be logged as ``{"dir": .., "t_sec": ..,
    "audio_b64": "...", "sample_rate": 16000}``. Returns the finished
    recorder (``.report``, ``.run_dir``); a scoring error is raised."""
    rec = RealtimeRecorder(protocol, **kwargs)
    for raw in lines:
        if isinstance(raw, str):
            raw = raw.strip()
            if not raw:
                continue
        line = RealtimeRecorder._as_dict(raw)
        if line is None:
            continue
        direction = line.get("dir")
        t = line.get("t_sec")
        t = float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else None
        if "audio_b64" in line:
            pcm = _b64(line.get("audio_b64"))
            rate = _int(line.get("sample_rate"))
            if direction == "client":
                rec.caller_audio(pcm, rate, t)
            elif direction == "server":
                rec.agent_audio(pcm, rate, t)
            continue
        event = line.get("event")
        if direction == "client":
            rec.client_event(event, t)
        elif direction == "server":
            rec.server_event(event, t)
    rec.finish()
    return rec
