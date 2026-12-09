"""``hotato.drive``: originate a REAL call against a live voice agent, then feed
the resulting recording straight into the existing capture -> score pipeline.

Capture (``hotato.capture``) scores a call you ALREADY ran. Drive-a-call closes
the other half: it PLACES the call, waits for it to finish, and hands the
recording to the same validated pull path. The produced conversation is a REAL
agent conversation -- ``origin.kind == "real"`` with the provider and the
provider's own call id -- so it flows through the normal scoring/artifact
pipeline unchanged. What was SCRIPTED is only the caller side, and the origin
records that honestly (``origin.caller``) without ever claiming a human placed
the call.

Three providers, two directions:

* **Twilio** (:func:`place_call_twilio`) -- a FIXED-TIMELINE scripted caller.
  The scenario.v1 caller script is rendered to TwiML: one ``<Say>`` per
  ``say``-turn, ``<Pause>`` between them. The call is placed FROM your Twilio
  number TO the agent's number, recorded dual-channel. Because TwiML ``<Say>``
  speaks at fixed offsets and CANNOT react to what the agent says, this is a
  regression driver -- deterministic and useful for catching a regression on a
  scripted turn sequence -- not a reactive caller. A caller that barges in when
  the agent actually starts talking is later work; this one speaks on a clock.

* **Telnyx** (:func:`place_call_telnyx`) -- the same fixed-timeline scripted
  caller over Telnyx TeXML (which accepts the same ``<Say>``/``<Pause>``
  document), placed FROM your Telnyx number TO the agent's number through a
  TeXML Application (``TELNYX_CONNECTION_ID``), recorded dual-channel. The
  origin records ``caller: "scripted-texml"``.

* **Vapi** (:func:`place_call_vapi`) -- originates a call FROM the assistant
  (the agent under test, e.g. a staging clone) TO a customer number. The
  direction is outbound-from-assistant: the assistant is the party we are
  measuring, and whoever/whatever answers the customer number is the other side.
  There is no scripted-TwiML caller on this path; the origin records
  ``caller: "assistant-originated"`` so the provenance is not overstated.

EGRESS + gating: placing a call reaches the provider's REST API and costs a real
phone call. Nothing here runs on an import; every ``place_call_*`` needs real
credentials AND ``HOTATO_DRIVE_OPT_IN=1`` in the environment, checked before any
request. No hotato command calls this module. The recording download reuses
``capture``'s validated path (scheme allowlist, default-deny SSRF, cross-host
credential strip, atomic write); a local test recording server on ``127.0.0.1`` requires the documented
``HOTATO_ALLOW_PRIVATE_URLS=1`` opt-out, same as every other download here.
"""

from __future__ import annotations

import math
import os
import time
from typing import Any, Dict, Optional

from . import capture as _cap
from . import scenario as _scn
from . import telephony as _tel

OPT_IN_ENV = "HOTATO_DRIVE_OPT_IN"


def _require_opt_in() -> None:
    """Refuse to place a billable call unless the environment opts in."""
    if os.environ.get(OPT_IN_ENV) != "1":
        raise ValueError(
            "placing a call reaches a telephony provider and costs a real call; "
            f"set {OPT_IN_ENV}=1 to allow it")


__all__ = [
    "render_twiml",
    "place_call_twilio",
    "place_call_vapi",
    "place_call_telnyx",
    "TWILIO_TERMINAL_STATES",
    "VAPI_TERMINAL_STATES",
]

# --- fixed-timeline pacing (mirrors hotato.simulate's deterministic model) ---
# TwiML <Pause length> is whole seconds only, so these are the coarse, honest
# counterpart of the simulator's sub-second timeline -- a fixed clock, never a
# reaction to the agent.
_LEAD_IN_SEC = 0.5   # a short lead-in before the first caller turn
_GAP_SEC = 0.5       # silence between consecutive caller turns

# Compatibility exports sourced from the one canonical signalling contract in
# ``hotato.telephony``.  Drive owns scripted call + capture composition; it does
# not maintain a second set of provider endpoints or lifecycle mappings.
TWILIO_TERMINAL_STATES = _tel.provider_lifecycle_contract(
    "twilio"
).terminal_provider_statuses
VAPI_TERMINAL_STATES = _tel.provider_lifecycle_contract(
    "vapi"
).terminal_provider_statuses


# =========================================================================
# TwiML rendering (the fixed-timeline scripted caller)
# =========================================================================

def _xml_escape(text: str) -> str:
    """Escape text for an XML element body. The caller ``say`` text is
    operator-authored, but it can still contain ``&``, ``<`` or quotes that would
    otherwise produce malformed TwiML Twilio rejects -- escape the full set so any
    scenario string renders as valid TwiML."""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _pause_len(seconds: float) -> int:
    """Whole-second TwiML ``<Pause length>`` for a sub-second gap, rounded UP so a
    0.5s gap still yields a real 1s pause (a 0-length pause would be dropped)."""
    return max(0, math.ceil(seconds))


def render_twiml(
    scenario: Dict[str, Any],
    *,
    voice: Optional[str] = None,
    language: Optional[str] = None,
) -> str:
    """Render a ``scenario.v1`` caller script into TwiML for a FIXED-TIMELINE
    scripted caller.

    Each ``caller.script`` ``say``-turn becomes one ``<Say>`` element; a
    ``<Pause>`` is inserted as a lead-in and between consecutive turns. A turn may
    carry an explicit ``pause_before_ms`` (whole-second-rounded) to override the
    default inter-turn gap for coarse pacing control.

    HONESTY: this is a FIXED-TIMELINE caller. ``<Say>`` speaks at fixed offsets
    and cannot react to the agent, so a turn's ``when_agent_asks`` / ``after``
    label triggers -- which are reactive by definition -- are NOT honored here;
    every turn is spoken unconditionally in order. That makes this a deterministic
    regression driver, not a reactive caller. The scenario is validated
    (``ValueError`` on anything malformed, exit-2 usage-error path) BEFORE any
    TwiML is built, mirroring the rest of the scenario contract."""
    doc = _scn.validate_scenario_doc(scenario)
    caller = doc["caller"]
    script = caller["script"]

    say_attrs = ""
    if voice:
        say_attrs += f' voice="{_xml_escape(voice)}"'
    if language:
        say_attrs += f' language="{_xml_escape(language)}"'

    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<Response>"]
    lead = _pause_len(_LEAD_IN_SEC)
    if lead:
        parts.append(f'<Pause length="{lead}"/>')
    for idx, turn in enumerate(script):
        if idx > 0:
            explicit = turn.get("pause_before_ms")
            gap_sec = (
                int(explicit) / 1000.0
                if isinstance(explicit, int) and not isinstance(explicit, bool)
                and explicit >= 0
                else _GAP_SEC
            )
            gap = _pause_len(gap_sec)
            if gap:
                parts.append(f'<Pause length="{gap}"/>')
        parts.append(f"<Say{say_attrs}>{_xml_escape(turn['say'])}</Say>")
    parts.append("</Response>")
    return "".join(parts)


# =========================================================================
# origin provenance (invariant 5: real is never conflated with simulated)
# =========================================================================

def _real_origin(provider: str, provider_call_id: str, caller: str,
                 **extra: Any) -> Dict[str, Any]:
    """The ``origin`` block for a driven call: ``kind == "real"`` (a real agent
    conversation), the ``provider`` and its ``provider_call_id``, and a ``caller``
    field recording WHAT drove the caller side -- ``"scripted-twiml"`` for the
    fixed-timeline Twilio caller, ``"assistant-originated"`` for a Vapi call the
    assistant placed. It never claims the caller was human. Suitable to pass as
    ``origin=`` to :func:`hotato.conversation.build_manifest` (kind ``"real"``
    needs no simulator block)."""
    origin = {
        "kind": "real",
        "provider": provider,
        "provider_call_id": str(provider_call_id),
        "caller": caller,
    }
    origin.update({k: v for k, v in extra.items() if v is not None})
    return origin


# =========================================================================
# Twilio: place a scripted call and pull its dual-channel recording
# =========================================================================

def _basic_auth(account_sid: str, auth_token: str) -> Dict[str, str]:
    import base64

    token = base64.b64encode(f"{account_sid}:{auth_token}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _poll(fetch, is_done, *, poll_interval: float, max_wait: float, what: str):
    """Poll ``fetch`` until ``is_done`` returns True or ``max_wait`` elapses,
    sleeping ``poll_interval`` between attempts. Returns the last fetched value.
    Raises a clean ``TimeoutError`` (never hangs unbounded) when the deadline is
    hit -- a real call that never finishes must not block the runner forever."""
    deadline = time.monotonic() + max_wait
    value = fetch()
    while not is_done(value):
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"timed out after {max_wait:.0f}s waiting for {what}; the last "
                "observed value did not reach a terminal state"
            )
        if poll_interval > 0:
            time.sleep(poll_interval)
        value = fetch()
    return value


def place_call_twilio(
    scenario: Dict[str, Any],
    *,
    to_number: str,
    from_number: str,
    sid: str,
    token: str,
    base_url: str = "https://api.twilio.com",
    voice: Optional[str] = None,
    language: Optional[str] = None,
    timeout: int = 30,
    poll_interval: float = 3.0,
    max_wait: float = 300.0,
    out_path: Optional[str] = None,
    allow_mono: bool = False,
) -> Dict[str, Any]:
    """Originate a Twilio call that plays the scenario's FIXED-TIMELINE scripted
    caller AT the agent, record it dual-channel, and return the pulled recording.

    Flow (all against ``base_url``, Twilio Basic auth ``AccountSid:AuthToken``):
      1. Render the ``scenario.v1`` caller script to TwiML (:func:`render_twiml`).
      2. ``POST /2010-04-01/Accounts/{sid}/Calls.json`` with ``To`` (the agent's
         number), ``From`` (your Twilio number), ``Twiml`` (the rendered script),
         and dual-channel recording enabled -- ``Record=true``,
         ``RecordingChannels=dual`` (the REST-origination equivalent of
         ``<Dial record="record-from-answer-dual">``), so a 2-channel file exists
         to score, caller on one channel and agent on the other.
      3. Poll ``GET .../Calls/{CallSid}.json`` until the call reaches a terminal
         state; only ``completed`` yields a recording (a busy/failed/no-answer/
         canceled call is an honest dead-end, not a score).
      4. Poll ``GET .../Recordings.json?CallSid={CallSid}`` until the recording is
         available, then feed its ``RecordingSid`` into the EXISTING
         :func:`hotato.capture.capture_twilio` pull path (which fetches the
         ``?RequestedChannels=2`` media through the validated download).

    Returns ``{recording, provider, provider_call_id, recording_sid, status,
    origin}`` where ``origin.kind == "real"`` and ``origin.caller ==
    "scripted-twiml"``. Placing the call reaches Twilio and costs a real call --
    this is credential- and egress-gated at the ``run_scenario`` layer."""
    _require_opt_in()
    twiml = render_twiml(scenario, voice=voice, language=language)
    auth = _basic_auth(sid, token)
    root = f"{base_url.rstrip('/')}/2010-04-01/Accounts/{sid}"
    create_url = _tel.provider_lifecycle_url(
        "twilio", "create", base_url=base_url, account_sid=sid,
    )

    form = {
        "To": to_number,
        "From": from_number,
        "Twiml": twiml,
        "Record": "true",
        "RecordingChannels": "dual",
        "RecordingTrack": "both",
    }
    created = _cap._require_json_object(
        _cap._http_post_form(create_url, form, headers=auth, timeout=timeout),
        "Twilio create-call response",
    )
    try:
        call_sid = _tel.provider_call_id("twilio", created)
    except _tel.TelephonyError as exc:
        raise ValueError(str(exc) + "; cannot track the call to completion") from exc
    call_url = _tel.provider_lifecycle_url(
        "twilio", "get", base_url=base_url, account_sid=sid,
        call_id=call_sid,
    )

    def _fetch_call():
        return _cap._require_json_object(
            _cap._http_get_json(call_url, headers=auth,
                                timeout=timeout),
            f"Twilio call {call_sid!r}",
        )

    call = _poll(
        _fetch_call,
        lambda c: _tel.provider_status_is_terminal(
            "twilio", _tel.provider_status(c)
        ),
        poll_interval=poll_interval, max_wait=max_wait,
        what=f"Twilio call {call_sid} to finish",
    )
    status = _tel.provider_status(call)
    if not _tel.provider_status_is_success("twilio", status):
        raise ValueError(
            f"Twilio call {call_sid} ended with status {status!r}, not "
            "'completed'; there is no recording to score. (busy/failed/no-answer/"
            "canceled are real outcomes, not agent verdicts.)"
        )

    def _fetch_recordings():
        data = _cap._require_json_object(
            _cap._http_get_json(f"{root}/Recordings.json?CallSid={call_sid}",
                                headers=auth, timeout=timeout),
            f"Twilio recordings for call {call_sid!r}",
        )
        recs = data.get("recordings")
        return recs if isinstance(recs, list) else []

    recs = _poll(
        _fetch_recordings, lambda r: bool(r),
        poll_interval=poll_interval, max_wait=max_wait,
        what=f"Twilio recording for call {call_sid} to be available",
    )
    recording_sid = recs[0].get("sid") if isinstance(recs[0], dict) else None
    if not recording_sid:
        raise ValueError(
            f"Twilio call {call_sid} completed but its recording carried no 'sid'"
        )

    recording = _cap.capture_twilio(
        recording_sid=recording_sid, account_sid=sid, auth_token=token,
        out_path=out_path, base_url=base_url, timeout=timeout, allow_mono=allow_mono,
    )
    lifecycle_receipt = _tel.build_lifecycle_receipt(
        "twilio",
        call_sid,
        call,
        operation="get",
        observed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    return {
        "recording": recording,
        "provider": "twilio",
        "provider_call_id": call_sid,
        "recording_sid": recording_sid,
        "status": status,
        "lifecycle_receipt": lifecycle_receipt,
        "origin": _real_origin(
            "twilio", call_sid, "scripted-twiml", recording_sid=recording_sid,
            direction="inbound-to-agent",
        ),
    }


# =========================================================================
# Telnyx: place a scripted TeXML call and pull its dual-channel recording
# =========================================================================

def _telnyx_ids(*docs: Dict[str, Any]) -> Dict[str, str]:
    """Collect the Telnyx call identifiers reported so far (create response,
    status polls): the call control id / TeXML call sid, the leg id and the
    session id. Later documents fill gaps, never overwrite."""
    ids: Dict[str, str] = {}
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        for key in ("call_control_id", "call_sid", "call_leg_id",
                    "call_session_id"):
            val = doc.get(key)
            if isinstance(val, str) and val and key not in ids:
                ids[key] = val
    return ids


def _telnyx_recording_for(rows: Any, ids: Dict[str, str]) -> Optional[dict]:
    """The first recording row whose session/leg/control id matches this call.
    Matching client-side means a server that ignores the list filter can never
    hand back another call's recording."""
    wanted = set(ids.values())
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        for key in ("call_session_id", "call_leg_id", "call_control_id"):
            val = row.get(key)
            if isinstance(val, str) and val in wanted:
                return row
    return None


def place_call_telnyx(
    scenario: Dict[str, Any],
    *,
    to_number: str,
    from_number: str,
    api_key: str,
    connection_id: str,
    base_url: str = "https://api.telnyx.com",
    voice: Optional[str] = None,
    language: Optional[str] = None,
    timeout: int = 30,
    poll_interval: float = 3.0,
    max_wait: float = 300.0,
    out_path: Optional[str] = None,
    allow_mono: bool = False,
) -> Dict[str, Any]:
    """Originate a Telnyx TeXML call that plays the scenario's FIXED-TIMELINE
    scripted caller AT the agent, record it dual-channel, and return the
    pulled recording. The Telnyx counterpart of :func:`place_call_twilio`:
    TeXML accepts the same ``<Say>``/``<Pause>`` document
    :func:`render_twiml` renders.

    Flow (Telnyx Bearer auth ``TELNYX_API_KEY``, against ``base_url``):
      1. Render the ``scenario.v1`` caller script (:func:`render_twiml`).
      2. ``POST /v2/texml/calls/{connection_id}`` (the TeXML Application id)
         with a JSON body of ``To`` (the agent's number), ``From`` (your Telnyx
         number), ``Texml`` (the rendered document, inline), ``Record: true``
         and ``RecordingChannels: "dual"`` -> the call id (``call_sid`` or
         ``call_control_id``).
      3. Poll ``GET /v2/calls/{id}`` until the call is no longer alive
         (``is_alive: false``, or a terminal status string). A 404 on a poll
         after the call was created reads as ended: Telnyx drops the live call
         resource once a call is over.
      4. Poll ``GET /v2/recordings?filter[call_session_id]=...`` (else
         ``filter[call_leg_id]``) until this call's recording is listed, then
         download its WAV through :func:`hotato.capture.capture_telnyx`
         (2 channels required unless ``allow_mono``).

    The ``Texml`` (inline document) and ``Record``/``RecordingChannels`` body
    names follow Telnyx's TeXML REST reference; the filter names follow its
    recordings reference. Rows are matched to this call client-side.

    Returns ``{recording, provider, provider_call_id, recording_id, status,
    lifecycle_receipt, origin}`` with ``origin.kind == "real"`` and
    ``origin.caller == "scripted-texml"``. Placing the call reaches Telnyx and
    costs a real call; the adapter layer gates it on credentials and an
    explicit egress opt-in."""
    _require_opt_in()
    from urllib.parse import urlencode

    texml = render_twiml(scenario, voice=voice, language=language)
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    create_url = _tel.provider_lifecycle_url(
        "telnyx", "create", base_url=base_url, connection_id=connection_id,
    )
    body = {
        "To": to_number,
        "From": from_number,
        "Texml": texml,
        "Record": True,
        "RecordingChannels": "dual",
    }
    created = _tel.telnyx_data(_cap._require_json_object(
        _cap._http_post_json(create_url, body, headers=headers, timeout=timeout),
        "Telnyx create-call response",
    ))
    try:
        call_id = _tel.provider_call_id("telnyx", created)
    except _tel.TelephonyError as exc:
        raise ValueError(str(exc) + "; cannot track the call to completion") from exc
    call_url = _tel.provider_lifecycle_url(
        "telnyx", "get", base_url=base_url, call_id=call_id,
    )

    def _fetch_call():
        try:
            doc = _cap._http_get_json(call_url, headers=headers, timeout=timeout)
        except _cap._HTTPStatusError as exc:
            if exc.code == 404:
                return {"status": "ended", "hotato_note": "call resource gone"}
            raise
        return _tel.telnyx_data(_cap._require_json_object(
            doc, f"Telnyx call {call_id!r}"))

    call = _poll(
        _fetch_call,
        lambda c: _tel.provider_status_is_terminal("telnyx", _tel.telnyx_status(c)),
        poll_interval=poll_interval, max_wait=max_wait,
        what=f"Telnyx call {call_id} to end",
    )
    status = _tel.telnyx_status(call)
    if not _tel.provider_status_is_success("telnyx", status):
        raise ValueError(
            f"Telnyx call {call_id} ended with status {status!r}; there is no "
            "recording to score. (busy/failed/no-answer/canceled are real "
            "outcomes, not agent verdicts.)"
        )
    duration = call.get("call_duration")
    if isinstance(duration, (int, float)) and not isinstance(duration, bool) \
            and duration <= 0:
        raise ValueError(
            f"Telnyx reports call {call_id} ended with call_duration "
            f"{duration}: it was not answered, so there is no recording to score."
        )

    ids = _telnyx_ids(created, call)
    ids.setdefault("call_control_id", call_id)
    if ids.get("call_session_id"):
        filt = {"filter[call_session_id]": ids["call_session_id"]}
    elif ids.get("call_leg_id"):
        filt = {"filter[call_leg_id]": ids["call_leg_id"]}
    else:
        filt = {"filter[call_control_id]": call_id}
    rec_url = f"{base_url.rstrip('/')}/v2/recordings?{urlencode(filt)}"

    def _fetch_recording():
        doc = _cap._require_json_object(
            _cap._http_get_json(rec_url, headers=headers, timeout=timeout),
            f"Telnyx recordings for call {call_id!r}",
        )
        return _telnyx_recording_for(doc.get("data"), ids)

    rec = _poll(
        _fetch_recording, lambda r: r is not None,
        poll_interval=poll_interval, max_wait=max_wait,
        what=f"Telnyx recording for call {call_id} to be available",
    )
    recording_id = str(rec["id"])
    recording = _cap.capture_telnyx(
        recording_id=recording_id, api_key=api_key, out_path=out_path,
        base_url=base_url, timeout=timeout, allow_mono=allow_mono,
    )
    lifecycle_receipt = _tel.build_lifecycle_receipt(
        "telnyx",
        call_id,
        call,
        operation="get",
        observed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    return {
        "recording": recording,
        "provider": "telnyx",
        "provider_call_id": call_id,
        "recording_id": recording_id,
        "status": status,
        "lifecycle_receipt": lifecycle_receipt,
        "origin": _real_origin(
            "telnyx", call_id, "scripted-texml", recording_id=recording_id,
            direction="inbound-to-agent",
        ),
    }


# =========================================================================
# Vapi: originate a call FROM the assistant and pull its stereo recording
# =========================================================================

def _assistant_id(scenario_or_assistant: Any) -> str:
    """Resolve the assistant/clone id to drive. Accepts a plain id string or a
    clone dict from ``apply_variant`` (``clone_id`` / ``id`` / ``assistantId``)."""
    if isinstance(scenario_or_assistant, str):
        return scenario_or_assistant
    if isinstance(scenario_or_assistant, dict):
        for key in ("clone_id", "assistantId", "assistant_id", "id"):
            val = scenario_or_assistant.get(key)
            if val:
                return str(val)
    raise ValueError(
        "place_call_vapi needs an assistant id (a string) or a clone dict "
        "carrying one (clone_id/assistantId/id)"
    )


def place_call_vapi(
    scenario_or_assistant: Any,
    *,
    phone_number_id: str,
    customer_number: str,
    api_key: str,
    base_url: str = "https://api.vapi.ai",
    timeout: int = 30,
    poll_interval: float = 3.0,
    max_wait: float = 300.0,
    out_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Originate a Vapi call FROM the assistant (the agent under test -- typically
    a staging clone) TO ``customer_number``, wait for it to end, and return the
    pulled stereo recording.

    Flow (Vapi Bearer auth, against ``base_url``):
      1. ``POST /call`` with ``{assistantId, phoneNumberId, customer:{number}}``
         -> the created Call object with its ``id``.
      2. Poll ``GET /call/{id}`` until ``status == "ended"``.
      3. Feed the call id into the EXISTING
         :func:`hotato.capture.capture_vapi` download, which reads
         ``artifact.recording.stereoUrl`` and fetches it through the validated
         download path.

    DIRECTION (documented plainly): this is an OUTBOUND call the assistant places
    -- the assistant is the measured party, and whoever/whatever answers
    ``customer_number`` is the other side. There is no scripted-TwiML caller on
    this path, so the returned ``origin.caller`` is ``"assistant-originated"``,
    not ``"scripted-twiml"``. ``origin.kind == "real"``.

    Returns ``{recording, provider, provider_call_id, status, origin}``. Placing
    the call reaches Vapi and costs a real call -- credential- and egress-gated at
    the ``run_scenario`` layer."""
    _require_opt_in()
    assistant_id = _assistant_id(scenario_or_assistant)
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    create_url = _tel.provider_lifecycle_url(
        "vapi", "create", base_url=base_url,
    )

    created = _cap._require_json_object(
        _cap._http_post_json(
            create_url,
            {"assistantId": assistant_id, "phoneNumberId": phone_number_id,
             "customer": {"number": customer_number}},
            headers=headers, timeout=timeout,
        ),
        "Vapi create-call response",
    )
    try:
        call_id = _tel.provider_call_id("vapi", created)
    except _tel.TelephonyError as exc:
        raise ValueError(str(exc) + "; cannot track the call to completion") from exc
    call_url = _tel.provider_lifecycle_url(
        "vapi", "get", base_url=base_url, call_id=call_id,
    )

    def _fetch_call():
        return _cap._require_json_object(
            _cap._http_get_json(call_url, headers=headers,
                                timeout=timeout),
            f"Vapi call {call_id!r}",
        )

    call = _poll(
        _fetch_call,
        lambda c: _tel.provider_status_is_terminal(
            "vapi", _tel.provider_status(c)
        ),
        poll_interval=poll_interval, max_wait=max_wait,
        what=f"Vapi call {call_id} to end",
    )
    status = _tel.provider_status(call)
    if not _tel.provider_status_is_success("vapi", status):
        raise ValueError(
            f"Vapi call {call_id} ended with status {status!r}, not a "
            "successful lifecycle completion; there is no recording to score"
        )
    # Reuse the verified capture path: it re-reads the call and downloads the
    # stereo artifact through the validated (scheme/SSRF/atomic) download.
    recording = _cap.capture_vapi(
        call_id=call_id, api_key=api_key, out_path=out_path, base_url=base_url,
        timeout=max(timeout, 60),
    )
    lifecycle_receipt = _tel.build_lifecycle_receipt(
        "vapi",
        call_id,
        call,
        operation="get",
        observed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    return {
        "recording": recording,
        "provider": "vapi",
        "provider_call_id": call_id,
        "status": status,
        "lifecycle_receipt": lifecycle_receipt,
        "origin": _real_origin(
            "vapi", call_id, "assistant-originated",
            direction="outbound-from-assistant", assistant_id=assistant_id,
        ),
    }
