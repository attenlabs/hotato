"""Match agent replies while retaining their original transcript locations."""

import math
import re
import unicodedata
from bisect import bisect_right

_AGENT = {"agent", "assistant", "bot", "ai"}
_CALLER = {"caller", "user"}
# A phrase does not run on over the end of a sentence: "The answer is no." "Charge it?"
SENTENCE_END = re.compile(
    r"(?:[。．！？]|[.!?…؟।](?=\W|$))[\"'’”)\]»」』]*")
LAST_END = re.compile(SENTENCE_END.pattern + r"\s*$")
_NOT_SPEECH = {"tool", "function", "system", "developer"}
_PAUSE = " \t,.;:!?…-–—'\"‘’“”()[]{}«»"


def role_name(role):
    """Compare agent aliases without rewriting the recorded speaker."""
    if isinstance(role, str):
        name = unicodedata.normalize("NFKC", role)
        name = "".join(c for c in name if unicodedata.category(c) != "Cf").strip().casefold()
        if name in _AGENT:
            return "agent"
        if name in _CALLER:
            return "caller"
    return role


def readable(turns):
    """Require actual speech somewhere and no missing text among the selected turns.

    A reply that is empty or holds only invisible characters is read as saying
    nothing: it cannot hold a phrase, so it does not make a check unknown. Only a
    reply whose text is missing (not text at all) is missing evidence."""
    words = False
    for turn in turns:
        text = turn.get("text") if isinstance(turn, dict) else None
        if not isinstance(text, str):
            return False
        words = words or bool(re.search(r"[^\W_]", text))
    return words


def runs(indexed, whole=False):
    """Read the original rows. Another speaker with words ends a run, whatever the role is called. With ``whole``, a
    row whose text is missing ends it too: nobody knows what was said there."""
    group = []
    previous = None

    for i, turn in indexed:
        # A gap in an already filtered input is not safe to join.
        if previous is not None and i != previous + 1:
            if group:
                yield group
            group = []
        previous = i

        text = turn.get("text") if isinstance(turn, dict) else None
        if not isinstance(text, str):
            if whole and group:
                yield group
                group = []
            continue
        role = role_name(turn.get("role"))

        speaker = role.strip().casefold() if isinstance(role, str) else ""
        if ((speaker or whole) and speaker not in _NOT_SPEECH and role != "agent"
                and re.search(r"[^\W_]", text)):
            if group:
                yield group
            group = []
        elif role == "agent" and text.strip():
            group.append((i, turn))

    if group:
        yield group


def chunks(group, pause=False):
    """Return (original row, original character offset, message text)."""
    parts = []
    for i, turn in group:
        for match in re.finditer(r"[^\r\n]+", turn["text"]):
            raw = match.group()
            text = raw.strip()
            if text:
                offset = match.start() + len(raw) - len(raw.lstrip())
                parts.append((i, offset, text))

    if not pause or len(parts) < 2:
        return parts

    cleaned = []
    for k, (i, offset, text) in enumerate(parts):
        if k:
            left = text.lstrip(_PAUSE)
            offset += len(text) - len(left)
            text = left
        if k + 1 < len(parts):
            text = text.rstrip(_PAUSE)
        if text:
            cleaned.append((i, offset, text))
    return cleaned


def joined(parts, separator):
    """Join once, and retain a sorted index into the source messages."""
    starts = []
    pieces = []
    offset = 0
    for _, _, text in parts:
        starts.append(offset)
        pieces.append(text)
        offset += len(text) + len(separator)
    return separator.join(pieces), starts


def fragments(parts, starts, start, end):
    """Map a nonempty match to original, zero-based row and text spans."""
    if start >= end or not parts:
        return []

    k = max(0, bisect_right(starts, start) - 1)
    found = []
    while k < len(parts) and starts[k] < end:
        row, offset, text = parts[k]
        lo = max(0, start - starts[k])
        hi = min(len(text), end - starts[k])
        if lo < hi:
            found.append((row, offset + lo, offset + hi))
        k += 1
    return found


def location(rows):
    """Describe a split using one-based original transcript rows."""
    if rows[0] == rows[-1]:
        return f"across messages in reply {rows[0]}"
    return f"across replies {rows[0]} and {rows[-1]}"


def evidence(rows):
    """Copy only cited replies into the local display."""
    parts = []
    for i, turn in rows:
        part = {"turn": i + 1, "text": turn["text"]}
        t = turn.get("t", turn.get("start"))
        if type(t) in (int, float) and math.isfinite(t) and t >= 0:
            part["t"] = t
        parts.append(part)
    return parts
