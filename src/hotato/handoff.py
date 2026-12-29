"""``hotato check CALL.wav --handoff``: the file you send to engineering.

The handoff is a measured summary of one call and never holds audio: no
recording, no clips, no transcript, no file name and no local path. It says
what was measured, where, and the exact command that retests an incident when
one exists. A scan of the written bytes (:mod:`hotato.audio_scan`) runs before
the writer returns; a hit deletes the files and refuses (exit 2).

Labelling for the other views lives here too: the "local view" banner and the
"contains audio" banner plus meta tag.
"""

from __future__ import annotations

import datetime
import hashlib
import html
import os
import re
from typing import Callable, List, Optional, Tuple

from . import audio_scan as _audio_scan
from . import words as _words
from ._advice import onset_text, quote_path
from .signal_check import is_judged as _is_judged

__all__ = [
    "SCHEMA", "AudioInHandoff", "build_handoff", "render_handoff_html",
    "write_handoff", "label_local_view", "label_audio_view", "label_demo_view",
    "contains_audio_name", "has_audio_player",
]

SCHEMA = "hotato.handoff.v1"

NO_AUDIO_BANNER = "Contains no audio"
SHARE_WARNING = ("Share only the handoff pair. Do not zip hotato-output/: "
                 "local/ can contain audio and private recording paths.")


def require_audio_free(page: str) -> None:
    if _audio_scan.scan_bytes(page.encode()):
        raise ValueError("refusing to write --out: possible audio detected")


OMITTED = ("audio, the file name, local paths and transcript text are "
           "left out on purpose")


class AudioInHandoff(ValueError):
    """The handoff writer found audio in its own output and removed it."""


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:  # open-ok: file hotato just wrote
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _channel_flags(mapping: dict) -> str:
    """What a command needs when the caller is not on channel 0."""
    caller, agent = mapping.get("caller_channel"), mapping.get("agent_channel")
    if caller is None or (caller, agent) == (0, 1):
        return ""
    return f" --caller-channel {caller} --agent-channel {agent}"


def _retest_for(inc: dict, mode: str, mapping: dict) -> Tuple[Optional[dict], Optional[str]]:
    """The retest field of one incident: ``(retest, reason)``. Eligibility is
    the pin rule (the only place that decides it); a command is given only for
    an incident that rule accepts, otherwise ``None`` and the reason."""
    ref = inc["id"]
    if mode != "stereo" or not inc.get("scan_kind"):
        return None, ("measured best-effort on a one-channel recording; a "
                      "retest needs a two-channel recording (caller and agent "
                      "on separate channels)")
    from . import incident_actions as _rule
    actions = inc.get("eligible_actions")
    if actions is None:
        actions = _rule.eligible_actions_json(_rule.normalize(inc))
    pin = actions.get("pin")
    if not pin:
        line = _rule.not_pinnable_line(_rule.normalize(inc))
        return None, line.replace("not pinnable: ", "no retest: ", 1)
    from . import pincmd as _pincmd

    expect = pin["default_expect"]
    cmd = (f"hotato check <recording> --onset {onset_text(float(inc['t_sec']))} "
           f"--expect {expect}")
    if expect == "yield":
        cmd += f" --max-talk-over {_pincmd.DEFAULT_MAX_TALK_OVER_SEC:g}"
        # A late stop can stay under the talk-over limit when the caller went
        # quiet first. The pinned test has this limit too.
        if (inc.get("agent_reaction") or {}).get("went_silent_within_search") is not False:
            cmd += f" --max-time-to-yield {_pincmd.DEFAULT_MAX_TIME_TO_YIELD_SEC:g}"
    cmd += _channel_flags(mapping)
    return {"command": cmd, "pin_command": f"hotato pin {ref}"
            + ("" if expect == "yield" else f" --expect {expect}"),
            "expect": expect}, None


def _incident_end(inc: dict, problems: List[dict]) -> Optional[float]:
    for p in problems:
        if inc["id"] in (p.get("incident_ids") or []) and p.get("count") == 1:
            return p.get("end_sec")
    m = inc.get("measurements") or {}
    for key in ("overlap_sec", "gap_sec", "silence_sec", "trailing_silence_sec"):
        if isinstance(m.get(key), (int, float)):
            return round(float(inc["t_sec"]) + float(m[key]), 3)
    return None


def _identifier_statement(call_id: Optional[str], dropped: bool) -> str:
    if dropped:
        return ("This file holds no call id (left out with --no-call-id). It "
                "still holds a recording fingerprint: anyone with the "
                "recording can match it to this file.")
    if call_id:
        return ("No audio is not anonymous. This file still holds a call id "
                "and a recording fingerprint: anyone with the recording or "
                "the call id can match it to the call. Leave the call id out "
                "with --no-call-id.")
    return ("No audio is not anonymous. This file still holds a recording "
            "fingerprint: anyone with the recording can match it to this "
            "file. No call id was given. It would be left out with "
            "--no-call-id.")


def _repeat(retest: bool, mapping: dict, words_used) -> str:
    """How the receiver repeats the check. A retest goes by the sound alone, so
    a result that a transcript changed also gets the command for the whole."""
    if retest and not words_used:
        return "Run the retest command on it; "
    same = (f"o see the same result, run hotato check <recording>{_channel_flags(mapping)}"
            + (" --words <transcript>, with the transcript used here; " if words_used else "; "))
    return ("Run the retest command on it, which goes by the sound alone. T" if retest else
            "This file holds no retest command. T") + same


def build_handoff(result: dict, source_path: str, *, call_id: Optional[str] = None,
                  no_call_id: bool = False, now: Optional[datetime.datetime] = None) -> dict:
    """The ``hotato.handoff.v1`` document for one autopsy ``result``."""
    from . import __version__
    from . import scan as _scan
    from .autopsy import MONO_SCOPE_NOTE

    mapping = result.get("channel_mapping") or {}
    swap = (mapping.get("swap_check") or {}).get("suspected")
    notice = mapping.get("advice_withheld")
    problems = result.get("problems") or []
    incidents = []
    for inc in result["incidents"]:
        retest, reason = _retest_for(inc, result["mode"], mapping)
        entry = {
            "id": inc["id"], "kind": inc["kind"], "kind_key": inc["kind_key"],
            "severity": inc["severity"], "start_sec": inc["t_sec"],
            "end_sec": _incident_end(inc, problems),
            "measurements": {k: v for k, v in (inc.get("measurements") or {}).items()
                             if isinstance(v, (int, float))},
            "plain_english": inc.get("plain_english"),
            "retest": retest, "retest_unavailable_reason": reason,
        }
        if _words.would_clear(inc):
            entry["words_note"] = _words.would_clear(inc)
        if inc.get("fix") and not notice:
            # Rebuild from the static platform map. Live settings can include
            # customer strings in current, current_source and even text.
            from . import fixline
            entry["platform_fix"] = fixline.fixes_for(inc, [f["platform"] for f in inc["fix"]])
        incidents.append(entry)
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    use_id = None if no_call_id else (call_id or None)
    if use_id and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", use_id):
        raise ValueError("--handoff needs a short call id, not a path or free text; use --no-call-id")
    return {
        "schema": SCHEMA,
        "hotato_version": __version__,
        "generated_at": stamp,
        "audio_included": False,
        "banner": NO_AUDIO_BANNER,
        "id": result["id"],
        "source_call_id": use_id,
        "source_sha256": _sha256_file(source_path),
        "identifiers_note": _identifier_statement(use_id, no_call_id),
        "duration_sec": result["duration_sec"],
        "channels": result["channels"],
        "mode": result["mode"],
        "channel_roles": {
            "caller_channel": mapping.get("caller_channel"),
            "agent_channel": mapping.get("agent_channel"),
            "decided_by": mapping.get("source"),
            "why": mapping.get("why"),
            "swap_suspected": swap,
            **({"advice_withheld": notice} if notice else {}),
        },
        "summary": result["summary"],
        **({"input_warnings": result["input_warnings"]} if result.get("input_warnings") else {}),
        # judged False: a voice was too unclear, so no incident is not clean.
        "signal_check": {
            "judged": _is_judged(result),
            "faults": (result.get("signal_check") or {}).get("faults") or []},
        # check --words: whether the caller's words were read and what they
        # changed, never the words.
        **({"words": {**{k: result["words"][k] for k in ("used", "confirmed", "reason", "removed")},
                      "notes": _words.lines(_words.without_text(result))}}
           if "words" in result else {}),
        # One mixed channel: only silences were measured.
        "scope_note": None if result["mode"] == "stereo" else MONO_SCOPE_NOTE,
        "incidents": incidents,
        # Moments the check saw and did not count: times and lengths only.
        "not_counted": {
            "notes": _scan.short_notes(result),
            **{k: result.get(k) or [] for k in ("short_overlaps", "short_stops", "pause_starts")}},
        "how_to_reproduce": (
            "The recording stays with whoever owns the call. "
            + _repeat(any(i["retest"] for i in incidents), mapping,
                      (result.get("words") or {}).get("used"))
            + "the fingerprint (source_sha256) confirms it is the same file."),
        "left_out": OMITTED,
    }


_CSS = (
    "body{font:16px/1.5 system-ui,sans-serif;max-width:820px;margin:0 auto;"
    "padding:24px;color:#111}"
    ".banner{background:#0b6b2e;color:#fff;padding:10px 14px;border-radius:6px;"
    "font-weight:700}"
    "table{border-collapse:collapse;width:100%;margin:12px 0}"
    "th,td{border:1px solid #888;padding:6px 8px;text-align:left;vertical-align:top}"
    "th{width:30%}code,pre{font:14px ui-monospace,monospace;background:#eee;"
    "padding:2px 4px;border-radius:3px}pre{padding:8px;overflow:auto}"
    ".sev{font-weight:700}.CRITICAL{color:#a00000}"
)


def _e(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def render_handoff_html(doc: dict) -> str:
    """The HTML view of the same fields, self-contained, no scripts."""
    rows = [
        ("hotato version", doc["hotato_version"]),
        ("made at", doc["generated_at"]),
        ("call id", doc["source_call_id"] or "none"),
        ("recording fingerprint (SHA-256)", doc["source_sha256"]),
        ("length", f'{doc["duration_sec"]} s'),
        ("channels", f'{doc["channels"]} ({doc["mode"]})'),
    ]
    roles = doc["channel_roles"]
    if roles.get("advice_withheld"):
        rows.append(("Advice", roles["advice_withheld"]))
    if roles.get("caller_channel") is not None:
        rows.append(("caller / agent channel",
                     f'{roles["caller_channel"]} / {roles["agent_channel"]}; '
                     f'{roles["why"]}'
                     + ("; swap suspected" if roles.get("swap_suspected") else "")))
    facts = "".join(f"<tr><th>{_e(k)}</th><td>{_e(v)}</td></tr>" for k, v in rows)
    parts = []
    for inc in doc["incidents"]:
        end = "" if inc["end_sec"] is None else f' to {inc["end_sec"]} s'
        meas = ", ".join(f"{k} {v}" for k, v in inc["measurements"].items()
                         if isinstance(v, (int, float, str, bool)))
        block = (f'<h3>{_e(inc["id"])} <span class="sev {_e(inc["severity"])}">'
                 f'{_e(inc["severity"])}</span> {_e(inc["kind"])}</h3>'
                 f'<p>At {_e(inc["start_sec"])} s{_e(end)}. '
                 f'{_e(inc["plain_english"])}</p>')
        if inc.get("words_note"):
            block += f'<p>{_e(inc["words_note"])}.</p>'
        if meas:
            block += f'<p>Measured: {_e(meas)}</p>'
        if inc.get("platform_fix"):
            block += "".join(f'<p>Fix: {_e(f.get("text") or f.get("why"))}</p>'
                             for f in inc["platform_fix"])
        rt = inc["retest"]
        if rt:
            block += (f'<p>Retest on the recording:</p><pre>{_e(rt["command"])}</pre>'
                      f'<p>Or pin it where the check ran: <code>{_e(rt["pin_command"])}</code></p>')
        else:
            block += f'<p>No retest command: {_e(inc["retest_unavailable_reason"])}</p>'
        parts.append(block)
    signal = doc.get("signal_check") or {"judged": True, "faults": []}
    body = "".join(f'<p><b>Recording fault:</b> {_e(f["message"])}.</p>'
                   for f in signal["faults"])
    body += "".join(f"<p><b>Warning:</b> {_e(w)}.</p>" for w in doc.get("input_warnings") or [])
    body += "".join(parts) or (
        "<p>Nothing was found, but this call was not judged: do not read it as "
        "clean.</p>" if not signal["judged"] else
        "<p>No long silences were found in this call.</p>" if doc.get("scope_note")
        else "<p>No incidents were found in this call.</p>")
    body += "".join(f"<p><b>Needs listening:</b> {_e(n)}.</p>"
                    for n in (doc.get("not_counted") or {}).get("notes") or [])
    words = doc.get("words")
    if words and not words["used"]:
        body = (f'<p><b>The transcript was not used:</b> {_e(words["reason"])}. This result '
                "is from sound alone.</p>") + body
    elif words and not words["confirmed"]:
        body = ("<p><b>The transcript could not be confirmed as this call's:</b> "
                f'{_e(words["reason"])}.</p>') + body
    if words and words["used"]:
        took = "; ".join(f'{r["severity"]} {r["kind"]} at {r["t_sec"]:.2f} s'
                         for r in words["removed"])
        body = ("<p><b>Read with a transcript of the call.</b> It is not in this file."
                + (f' It took out what the sound alone lists: {_e(took)}.' if took else "")
                + "</p>" + "".join(f"<p>{_e(n)}.</p>" for n in words["notes"]
                                   if n.startswith("note: "))) + body
    if doc.get("scope_note"):
        body = f'<p>{_e(doc["scope_note"])}</p>' + body
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="hotato-contains-audio" content="false">'
        f'<title>hotato handoff {_e(doc["id"])}</title><style>{_CSS}</style></head><body>'
        f'<p class="banner">{_e(NO_AUDIO_BANNER)}</p>'
        f'<h1>Call handoff {_e(doc["id"])}</h1>'
        f'<p>{_e(doc["identifiers_note"])}</p><p>{SHARE_WARNING}</p>'
        f'<table>{facts}</table><h2>Incidents</h2>{body}'
        f'<h2>Reproduce</h2><p>{_e(doc["how_to_reproduce"])}</p>'
        f'<p>Left out on purpose: {_e(doc["left_out"])}.</p>'
        '</body></html>\n')


def _paths(dest: Optional[str], apx: str, out_dir: str) -> Tuple[str, str]:
    name = f"handoff-{apx}"
    if dest:
        low = dest.lower()
        if low.endswith((".html", ".htm", ".json")):
            base = os.path.splitext(dest)[0]
            return base + ".html", base + ".json"
        return (os.path.join(dest, name + ".html"),
                os.path.join(dest, name + ".json"))
    return (os.path.join(out_dir, name + ".html"),
            os.path.join(out_dir, name + ".json"))


def write_handoff(result: dict, source_path: str, *, dest: Optional[str] = None,
                  out_dir: str = "hotato-output", call_id: Optional[str] = None,
                  no_call_id: bool = False,
                  write_text: Callable[[str, str], None],
                  renderer: Optional[Callable[[dict], str]] = None,
                  ) -> Tuple[str, str, dict]:
    """Write ``handoff-<id>.html`` and ``.json`` and scan the bytes. Any audio
    sign deletes both files and raises :class:`AudioInHandoff`."""
    from . import errors as _errors

    doc = build_handoff(result, source_path, call_id=call_id,
                        no_call_id=no_call_id)
    html_path, json_path = _paths(dest, result["id"], out_dir)
    d = os.path.dirname(html_path)
    if d:
        os.makedirs(d, exist_ok=True)
    # Only publish bytes we have actually checked. A second write failure or
    # scan error must not strand an unchecked first file in the destination.
    import tempfile

    with tempfile.TemporaryDirectory(dir=d or '.') as staging:
        files = [(os.path.join(staging, os.path.basename(path)), path)
                 for path in (html_path, json_path)]
        write_text(files[0][0], (renderer or render_handoff_html)(doc))
        write_text(files[1][0], _errors.safe_json_dumps(doc, indent=2) + "\n")
        try:
            hits = [hit for tmp, _ in files for hit in _audio_scan.scan_file(tmp)]
        except OSError as exc:
            raise AudioInHandoff("handoff scan failed; no files published") from exc
        if hits:
            raise AudioInHandoff(
                "refusing to write an audio-bearing handoff (" + "; ".join(hits)
                + "); no new files published. Check the call id or use --no-call-id.")
        _errors.refuse_over_input(html_path, json_path)
        for tmp, path in files:
            os.replace(tmp, path)
    return html_path, json_path, doc


# --- labels for the views that may carry audio --------------------------------

_TIMING_KEYS = ("type", "name", "span_id", "parent_span_id", "start_sec", "end_sec", "time_sec")


def _numbers_only(value):
    """Numbers (and dicts of numbers) survive; text, which can hold speech or
    a local path, does not. A JSON blob string is read for its numbers."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        import json
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
        if not isinstance(value, dict):
            return _numbers_only(value)
    if isinstance(value, dict):
        kept = {k: v for k, v in ((k, _numbers_only(v)) for k, v in value.items())
                if v is not None}
        return kept or None
    return None


def timing_only_trace(trace):
    """The trace a shared report may carry: span kinds, names and times, and
    numeric attributes only. Enough for per-stage latency; no transcript
    text, file paths or source metadata."""
    if trace is None:
        return None
    spans = trace.get("spans") if isinstance(trace, dict) else trace
    out = []
    for span in spans or ():
        if not isinstance(span, dict):
            continue
        kept = {k: span[k] for k in _TIMING_KEYS
                if k in span and (k in ("type", "name") and isinstance(span[k], str)
                                  or k not in ("type", "name"))}
        for k, v in span.items():
            if k in _TIMING_KEYS or k in ("text", "detail", "redacted"):
                continue
            num = _numbers_only(v)
            if num is not None:
                kept[k] = num
        out.append(kept)
    schema = trace.get("schema") if isinstance(trace, dict) else None
    return {"schema": schema, "spans": out} if schema else {"spans": out}


def contains_audio_name(path: str) -> str:
    """``path`` with ``-contains-audio`` added before the extension unless the
    name already says so."""
    root, ext = os.path.splitext(path)
    if "contains-audio" in os.path.basename(path):
        return path
    return f"{root}-contains-audio{ext or '.html'}"


def _inject(page: str, banner: str, meta: str) -> str:
    page = page.replace("</head>", meta + "</head>", 1) if meta else page
    # Replace the standalone report warning with the output-specific banner.
    if CLIP_WARNING in page:
        return page.replace(CLIP_WARNING, banner, 1)
    return re.sub(r"<body([^>]*)>", lambda m: f"<body{m.group(1)}>{banner}",
                  page, count=1)


_BANNER_STYLE = ("padding:10px 14px;font:700 15px system-ui,sans-serif;"
                 "color:#fff;background:%s")

CLIP_WARNING = (f'<div style="{_BANNER_STYLE % "#8a4b00"}">'
                'This HTML file contains call audio. Do not share it. '
                'Use <code>--handoff</code> for a summary without audio.</div>')


def has_audio_player(page: str) -> bool:
    """True when the page embeds call audio. The stricter handoff scan also
    matches ordinary text, such as a file name with 'ID3' in it."""
    return re.search(r"<audio\b|data:audio/", page, re.I) is not None


def label_local_view(page: str, recording_hint: str = "call.wav") -> str:
    """The local listening view: a banner, and the audio meta tag when the
    page really holds a clip."""
    has_audio = has_audio_player(page)
    if has_audio:
        text = ("Local view: contains audio. Not for sharing. To send this "
                f"call to engineering: hotato check {html.escape(quote_path(recording_hint))} --handoff")
        color = "#8a4b00"
    else:
        text = ("Local view: no audio clips in this copy. Not for sharing. Not a handoff "
                "file. To send this call to engineering: hotato check "
                f"{html.escape(quote_path(recording_hint))} --handoff")
        color = "#444"
    return _inject(page, f'<div style="{_BANNER_STYLE % color}">{text}</div>',
                   _audio_scan.AUDIO_META.decode() if has_audio else "")


def label_audio_view(page: str) -> str:
    """A file written with ``--include-audio``: red banner and meta tag."""
    if not has_audio_player(page):
        return label_local_view(page)
    banner = (f'<div style="{_BANNER_STYLE % "#b00020"}">Contains a recording '
              "of the call. Do not forward.</div>")
    return _inject(page, banner, _audio_scan.AUDIO_META.decode())


def label_demo_view(page: str) -> str:
    """The bundled demo report: it plays the audio of the two bundled demo
    calls, so it says so (the audio is not anyone's call)."""
    if not has_audio_player(page):
        return page
    banner = (f'<div style="{_BANNER_STYLE % "#8a4b00"}">Contains audio: the '
              "two bundled demo calls, played in this page. Do not forward.</div>")
    return _inject(page, banner, _audio_scan.AUDIO_META.decode())
