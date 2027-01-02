"""``hotato check CALL.wav --words FILE``: read what the caller said.

Sound alone cannot tell a "yes" that agrees from a "stop" that interrupts. The
voice platforms export the words with their times; this module lays those words
over the caller's sound and changes the listing of :mod:`hotato.scan` in a few
fixed cases. It never changes a measured time, and it never feeds
``--onset`` / ``--expect``, ``pin`` or ``prove``.

How words and sound are matched. The caller's sound is grouped into turns (a
turn ends after ``ScanConfig.turn_end_silence_sec`` of silence). A caller line
belongs to the turn nearest its start, at most :data:`TOLERANCE_SEC` away. When
a second turn is about as near, the words of both are "unclear" and not used.

What the words change:

* The agent stopped, and all the caller said was a short agreement
  (:data:`AGREEMENTS`, at most :data:`MAX_AGREEMENT_WORDS` words), and did not
  go on: counted, as a warning. Not when the agent had asked something since the
  caller last spoke: then the words may answer it. An agent between two of its
  sentences counts as talking here, although the caller is over no sound yet.
* The agent talked on over such an agreement: not counted.
* The caller said something else and the agent stopped promptly, or before the
  sound of a single word was over: not flagged.
* The agent talked on over a caller who clearly asked it to stop or wait and said
  nothing else (:data:`STOP_PHRASES`): counted as not stopping.
* The agent answered in a pause and broke off when the caller went on, and the
  words before the pause end on one that cannot end a sentence
  (:data:`OPEN_WORDS`): counted as starting before the caller had finished.

Whether the file belongs to the recording is read from the call's length where the
export states it, else from how the times line up with the voices
(:func:`_fit`). Only positive evidence against it turns the file away. When the
test is undecided the output says that the file could not be confirmed. Its words
may then add a finding, but every finding of the sound stays as it is, with one line
beside those that the words would take out.

Without clear words for a moment, the result from sound alone stands and the
output names the moment. The words are matched as written, in English.

What the platform says about a turn (``interrupted`` and the like) is shown
beside a finding and decides nothing: the platform is what is being checked.
"""

from __future__ import annotations

import bisect
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import incident_actions as _rule
from . import scan as _scan
from . import transcript_input as _tx
from ._engine.score import ScoreConfig
from .errors import load_json_file as _load_json_file
from .incident_actions import CUT_OFF_MID_SENTENCE, STOP_WORD_IGNORED, STOPPED_FOR_AGREEMENT
from .integrations import elevenlabs as _elevenlabs
from .integrations import platform_transcript as _platform
from .integrations.call_record import CALL_RECORD_SCHEMA, number

__all__ = ["AGREEMENTS", "STOP_PHRASES", "OPEN_WORDS", "MAX_AGREEMENT_WORDS",
           "TOLERANCE_SEC", "load_words", "meaning", "apply", "lines", "without_text",
           "STOPPED_FOR_AGREEMENT", "STOP_WORD_IGNORED", "CUT_OFF_MID_SENTENCE"]

#: Caller words that only agree or show listening. Hyphens read as spaces.
AGREEMENTS = ("yes", "yeah", "yep", "yup", "yea", "right", "correct", "exactly",
              "okay", "ok", "k", "sure", "alright", "all right", "mm", "mmm", "mhm",
              "hm", "hmm", "mm hm", "mm hmm", "uh huh", "aha", "got it", "i see",
              "great", "good", "perfect", "cool", "understood", "gotcha", "i understand",
              "that's right", "sounds good")
MAX_AGREEMENT_WORDS = 4
#: "mm-mm" and "uh-uh" mean no, although "mm" alone does not.
_NO_SOUNDS = re.compile(r"\bh?mm+[\s,.-]+mm+\b|\buh-uh\b|\bnuh[\s-]uh\b")
#: Caller words that ask the agent to stop. "no" is not one: "no, no, go on".
STOP_PHRASES = ("stop", "wait", "hold on", "hang on", "excuse me")
#: No English sentence ends on one of these.
OPEN_WORDS = ("a", "an", "the", "my", "your", "our", "their", "and", "because", "if",
              "than", "every", "i'm", "we're", "i'd", "i'll", "we'll")
# "*stop now*", or one word of "*hold* *on*"; "*hold music*" is a note.
_SAYS_STOP = re.compile(r"\s*(?:(?:%s)\b|(?:%s)\W*$)" % (
    "|".join(p.replace(" ", r"\s+") for p in STOP_PHRASES), "|".join(" ".join(STOP_PHRASES).split())),
    re.IGNORECASE)
_BRACKET_NOTE = r"\[[^\]]*\]|\([^)]*\)|<[^>]*>"
_FILLERS = ("uh", "um", "er", "ah", "oh")
_QUESTION = re.compile("[?\uff1f\u061f\u2047]")
# What an agent says to be told "yes" without a question mark.
_ASKS = re.compile(r"\bplease (?:confirm|say|tell)\b|\blet me know\b|\bsay yes\b")


#: A line longer than this is neither an agreement nor a mere "stop".
_MAX_MEANT_CHARS = 200
_PIECE = re.compile(r"([^\s,.!?;:-]+)([\s,.!?;:-]*)")
_BEFORE_STOP = ("okay", "ok", "please", "just", "hey", "oh", "uh", "um")
_HOW_LONG = tuple(f"{just}{one} {unit}" for just in ("", "just ") for one in ("a", "one")
                  for unit in ("second", "minute", "moment", "sec"))


def _asks_to_stop(text: str) -> bool:
    """Is the whole line a clear request to stop or wait? A "yes" or "no" before
    it needs a comma or full stop after it: "No, stop" asks, "No stop" answers. "a
    second" only follows the phrase: "Second stop" is an answer too. Read once
    from left to right, so the time grows with the length of the line only."""
    pieces = _PIECE.findall(text)
    if "".join(w + gap for w, gap in pieces) != text:
        return False        # it begins with a mark: not a clear request

    def after(n: int, phrases: Tuple[str, ...], hyphens: bool = False) -> int:
        """Where the longest of the phrases that stands at ``n`` ends, or ``n``."""
        for size in (3, 2, 1):
            part = pieces[n:n + size]
            if len(part) == size and " ".join(w for w, _ in part) in phrases and all(
                    not gap.strip(" \t\n-" if hyphens else None) for _, gap in part[:-1]):
                return n + size
        return n

    n, found = 0, False
    while n < len(pieces):
        end = after(n, STOP_PHRASES)
        if end > n:
            found, n = True, end
            if not pieces[n - 1][1].strip():
                n = after(n, _HOW_LONG)
            continue
        if found:
            if pieces[n][0] != "please":
                return False
            n += 1
            continue
        end = after(n, ("no",) + AGREEMENTS, hyphens=True)
        if end == n or pieces[end - 1][1].strip()[:1] not in tuple(",.!;:"):
            end = after(n, _BEFORE_STOP)
            if end == n:
                return False
        n = end
    return found


#: A caller line and the caller's sound belong together up to this far apart:
#: whole-second times (up to 1 s off) plus half a second for a late one.
TOLERANCE_SEC = 1.5
_AS_NEAR_SEC = 0.5          # two turns this close in distance: unclear
# A file is turned away when more than half of its caller lines have no caller
# sound near them, or more than a tenth of its lines start after the recording ends.
_MIN_MATCHED = 0.5
_MAX_PAST_END = 0.1
# Two people talking fast say about five words a second together. More timed lines
# than that, even one a word, are not this call.
_MAX_LINES_PER_SEC = 5.0
_ALWAYS_SO_MANY_LINES = 100
# The call's length as the export states it, against the recording's. A length
# rounded to whole seconds is up to 1 s off: the same length. Ringing, connecting
# and a trimmed end cost a few seconds more; above 10 s, and above a twentieth of
# the call, it is another call.
_SAME_LENGTH_SEC = 1.0
_OTHER_LENGTH_SEC = 10.0
_OTHER_LENGTH_SHARE = 0.05
_MIN_LINES_TO_CONFIRM = 5
_MIN_SECONDS_TO_CONFIRM = 20.0
# Without a length, the times confirm the file when the line starts are this close
# to the sound on average, and closer than when all are moved by 5 to 60 s.
_MAX_ONSET_ERROR_SEC = 0.8
_CONFIRM_MATCHED = 0.6
_GO_ON_SEC = 2.0            # the caller speaks again this soon: not done yet
_MIN_REACTION_SEC = 0.2     # a stop sooner than this is no reaction (Heldner & Edlund 2010)
# The words are the part of a sound within this many dB of its loudest moment: speech
# spans about 30 dB, its loudest moments 12 dB above the average and its faintest 18 dB
# below (French & Steinberg 1947, J. Acoust. Soc. Am. 19). A word that the file lost is
# louder than 20 dB under its neighbour; breath and room noise around a word are not.
_WORD_RANGE_DB = 20.0
# Nobody says one word over and over faster than this (quick speech has 6 to 7
# syllables a second). A recogniser stuck on one short sound writes it so.
_MAX_REPEATS_PER_SEC = 8.0

_OVERLAP = "overlap_while_agent_talking"
_PRIVATE = ("said", "reported_by_platform")


# --- the words ------------------------------------------------------------------

def _emphasis(text: str) -> str:
    # "*laughs*" is a note, but "*stop*", "*stop now*" and "*hold* *on*" are speech.
    text = re.sub(r"(\*+)(?:laughs|laughter|sighs|coughs|noise)\1", " ", text, flags=re.IGNORECASE)
    # So is "*please stop*". Each mark is closed by its own kind: "*beep**stop*" are two.
    return re.sub(r"(\*+)([^*]+)\1", lambda m: f" {m[2]} " if _SAYS_STOP.match(m[2])
                  or _asks_to_stop(" ".join(m[2].lower().split())) else m[0], text)


def _tokens(text: str) -> List[str]:
    text = re.sub(_BRACKET_NOTE + r"|\*[^*]*\*", " ", text.lower().replace("\u2019", "'"))
    return re.findall(r"[^\W_]+(?:'[^\W_]+)*", text)


def _only(tokens: List[str], phrases: Tuple[str, ...]) -> bool:
    """Are the tokens nothing but these phrases, in any order?"""
    have = {tuple(p.split()) for p in phrases}
    i = 0
    while i < len(tokens):
        step = next((n for n in (2, 1) if tuple(tokens[i:i + n]) in have
                     and i + n <= len(tokens)), 0)
        if not step:
            return False
        i += step
    return bool(tokens)


def _spoken(text: str) -> int:
    """How many words were said: "mm-hm" is one."""
    return len([w for w in text.split() if _tokens(w)])


def meaning(text: str) -> Optional[str]:
    """``"agreement"``, ``"stop"``, ``"other"``, or None when the text holds no
    word that says anything (empty, "[inaudible]", "um")."""
    if len(text) > _MAX_MEANT_CHARS:
        return "other"
    text = re.sub("[\u2010-\u2015\u2212\uff0d]", "-", text)      # every kind of dash
    text = re.sub(r"\bo\.\s?k\b\.?", "ok", text, flags=re.IGNORECASE)
    text = _emphasis(text)
    tokens = _tokens(text)
    if _NO_SOUNDS.search(text.lower()):
        return "other"
    if not [t for t in tokens if t not in _FILLERS]:
        return None
    if _QUESTION.search(text):
        return "other"
    if _spoken(text) <= MAX_AGREEMENT_WORDS and _only(tokens, AGREEMENTS):
        return "agreement"
    return "stop" if _asks_to_stop(re.sub(_BRACKET_NOTE, " ", text).strip().lower()) else "other"


def _unlooped(text: str, seconds: float) -> str:
    """The text, or the one word or pair of words in it when it repeats that more
    often than fits into ``seconds``: "Yes. Yes. Yes. Yes. Yes. Yes." for a sound of
    0.3 s is one "yes". The marks go too: they are of no single word."""
    if len(text) > _MAX_MEANT_CHARS:
        return text
    tokens = _tokens(_emphasis(text))
    for size in (1, 2):
        times = len(tokens) // size
        if (times > 1 and tokens == tokens[:size] * times
                and times > _MAX_REPEATS_PER_SEC * seconds):
            return " ".join(tokens[:size])
    return text


def _asked(text: str) -> bool:
    """Did the agent ask something, anywhere in this text? Which part of a line
    the caller spoke over is not known."""
    return bool(_QUESTION.search(text) or _ASKS.search(text.lower()))


# --- the file -------------------------------------------------------------------

def _platform_lines(doc: Any) -> Optional[Tuple[str, List[dict], Optional[float]]]:
    """``(source, lines, the call's stated length)`` of a known export."""
    if not isinstance(doc, dict):
        return None
    if isinstance(doc.get("transcript_object"), list):
        return "Retell", _platform.retell_segments(doc), _platform.retell_length_sec(doc)
    if doc.get("conversation_id") and isinstance(doc.get("transcript"), list):
        rec = _elevenlabs.conversation_to_call_record(doc)
        return "ElevenLabs", rec["transcript"]["segments"], rec["duration_sec"]
    if doc.get("schema") == CALL_RECORD_SCHEMA:
        return ("hotato call record", _tx.transcript_segments(doc, "call record"),
                number(doc.get("duration_sec")))
    artifact = doc.get("artifact")
    if any(isinstance(d, dict) and isinstance(d.get("messages"), list) for d in (artifact, doc)):
        length = _platform.vapi_length_sec(doc) or _platform.vapi_length_sec(doc.get("call"))
        return "Vapi", _platform.vapi_segments(doc), length
    return None


def _known_export(doc: Any) -> Optional[Tuple[str, List[dict], Optional[float]]]:
    """The export itself, or the one inside an end-of-call webhook (``message``
    at Vapi, ``call`` at Retell, ``data`` at ElevenLabs)."""
    inside = [doc.get(k) for k in ("message", "call", "data")] if isinstance(doc, dict) else []
    return next((found for d in (doc, *inside) for found in [_platform_lines(d)] if found), None)


def _checked(line: Any, n: int, where: str) -> dict:
    """One line of a list or call record, or a ``ValueError`` that says what is
    wrong with it."""
    def bad(what):
        return ValueError(f"{where}: line {n}: {what}")

    def seconds(value, name):
        if value is not None and number(value) is None:
            raise bad(f"{name} must be a number of seconds")

    if not isinstance(line, dict):
        raise bad("not an object")
    if not isinstance(line.get("text"), (str, type(None))):
        raise bad("text must be a string")
    seconds(line.get("start"), "start")
    seconds(line.get("end"), "end")
    words = line.get("words")
    if words is not None:
        if not isinstance(words, list):
            raise bad("words must be a list")
        for w in words:
            if not (isinstance(w, dict) and isinstance(w.get("word"), str)
                    and number(w.get("start")) is not None and number(w.get("end")) is not None):
                raise bad('each entry of words needs "word", "start" and "end", with times in seconds')
    flags = _platform.platform_flags(line.get("reported_by_platform"))
    return {**{k: v for k, v in line.items() if k != "reported_by_platform"}, **flags}


def load_words(path: str) -> dict:
    """Read a words file: ``{"source", "length_sec", "lines": [{role, text,
    start, end, ...}]}``. Raises ``ValueError`` for a file that is none of the
    known shapes, or a line that cannot be read."""
    where = f"--words {path!r}"
    if os.path.isdir(path):
        raise ValueError(f"{where} is a folder; give the transcript file of this one call")
    try:
        doc = _load_json_file(path, where, encoding="utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError(f"{where} is not a UTF-8 text file") from None
    except RecursionError:
        raise ValueError(f"{where} is nested too deeply to be a transcript") from None
    except ValueError as exc:
        if "digits" in str(exc):  # a number too long for Python to read
            raise ValueError(f"{where} holds a number with thousands of digits") from None
        raise
    found = _known_export(doc)
    if found:
        source, raw, length = found
    else:
        try:
            source, raw, length = "list", _tx.transcript_segments(doc, path), None
        except ValueError:
            raise ValueError(
                f"{where}: not a file hotato can read. It takes a Vapi call, "
                "a Retell call, an ElevenLabs conversation, a hotato call record, or a "
                'JSON list of {"role", "text", "start", "end"} with times in seconds.'
            ) from None
    out = []
    for n, line in enumerate(raw, 1):
        if source in ("list", "hotato call record"):
            line = _checked(line, n, where)
        role = str(line.get("role") or line.get("speaker") or "").strip().lower()
        if role in _tx.CALLER_ROLE_ALIASES:
            role = "caller"
        elif role in _tx.AGENT_ROLE_ALIASES:
            role = "agent"
        elif source == "list":
            raise ValueError(f"{where}: line {n} has the role {role[:40]!r}; use caller or agent")
        else:
            continue  # a tool or system line of the platform
        start, end = number(line.get("start")), number(line.get("end"))
        out.append({**line, "role": role, "text": line.get("text") or "",
                    "start": start if start is not None and start >= 0 else None,
                    "end": end if None not in (start, end) and end >= start else None})
    return {"source": source, "length_sec": length, "lines": out}


def _split_at_pauses(line: dict, pause: float) -> List[dict]:
    """One line cut where its own word times pause, so that "yes" and the
    sentence after it are not one text."""
    words = [w for w in line.get("words") or [] if w.get("start") is not None]
    if len(words) != len(line.get("words") or []) or len(words) < 2:
        return [line]
    # A word can stand late in the file; by its time it belongs before the pause.
    words = sorted(words, key=lambda w: w["start"])
    reach = [w["start"] if w["end"] is None else w["end"] for w in words]
    for i in range(1, len(words)):     # a long word can go on under the next ones
        reach[i] = max(reach[i], reach[i - 1])
    parts, now = [], [words[0]]
    for w, spoken_until in zip(words[1:], reach):
        if w["start"] - spoken_until >= pause:
            parts.append(now)
            now = []
        now.append(w)
    parts.append(now)
    if len(parts) == 1:
        return [line]
    out = []
    for p in parts:
        last, until = p[-1], max((w["end"] for w in p if w["end"] is not None), default=None)
        if last["end"] is None and until is not None and until <= last["start"]:
            until = None            # nobody knows how long the last word took
        out.append({**line, "words": p, "text": " ".join(w["word"].strip() for w in p),
                    "start": p[0]["start"], "end": until})
    return out


# --- laying the words over the sound ----------------------------------------------

def _turns(track: List[bool], hop: float, silence: float, shortest: float) -> List[Tuple[float, float]]:
    """``(start, end)`` seconds of each stretch of sound, pauses shorter than
    ``silence`` bridged and stretches with less sound than ``shortest`` left out."""
    out: List[list] = []
    for a, b in _scan._runs(track, 1):
        if out and (a - out[-1][1]) * hop < silence - 1e-9:
            out[-1][1] = b
            out[-1][2] += b - a
        else:
            out.append([a, b, b - a])
    return [(a * hop, b * hop) for a, b, n in out if n * hop >= shortest - 1e-9]


def _word_part(track: List[bool], rms: List[float], hop: float, turn: Tuple[float, float],
               shortest: float, pitched: Optional[Callable[[List[int]], List[bool]]] = None,
               ) -> Tuple[float, float]:
    """``(start, length)`` in seconds of the words in a turn. The sound of a turn also
    holds what the line lets through around them: breath, a noisy room, a click.
    Every word has a vowel, and a vowel is loud (:data:`_WORD_RANGE_DB`) and has a
    pitch, so the length runs from the first such sound to the last. The start is
    where the sound around the first one begins, since a soft first letter belongs
    to the word. A whisper has no pitch: then the loud part is all there is."""
    a, b = round(turn[0] / hop), round(turn[1] / hop)
    bar = max(rms[a:b], default=0.0) * 10 ** (-_WORD_RANGE_DB / 20)
    at = [i for i in range(a, b) if track[i] and rms[i] >= bar]
    voiced = [i for i, yes in zip(at, pitched(at)) if yes] if pitched and at else []
    for part in (voiced, at):
        have = set(part)
        runs = _scan._runs([i in have for i in range(a, b)], max(1, round(shortest / hop)))
        if runs:
            start = a + runs[0][0]
            while start > a and track[start - 1]:
                start -= 1
            return start * hop, (runs[-1][1] - runs[0][0]) * hop
    return turn[0], turn[1] - turn[0]


def _distance(t: float, turn: Tuple[float, float]) -> float:
    return max(turn[0] - t, t - turn[1], 0.0)


def _onset_error(lines: List[dict], onsets: Dict[str, List[float]], shift: float,
                 duration: float) -> float:
    """How far the line starts are from the nearest start of sound on their own
    channel, on average, with every time moved by ``shift`` (wrapped)."""
    total = 0.0
    for line in lines:
        t = (line["start"] + shift) % duration
        near = onsets[line["role"]]
        k = bisect.bisect_left(near, t)
        total += min([abs(t - x) for x in near[max(0, k - 1):k + 1]] + [3.0])
    return total / len(lines)


def _refusal(words: dict, timed: List[dict], caller: List[dict], turns: Dict[str, list],
             duration: float) -> Optional[str]:
    """Positive evidence that these times are not of this recording, or None."""
    if len(timed) > max(_ALWAYS_SO_MANY_LINES, _MAX_LINES_PER_SEC * duration):
        return (f"it holds {len(timed)} timed lines, more than can be spoken in "
                f"{duration:.1f} s")
    length = words.get("length_sec")
    if length and abs(length - duration) > max(_OTHER_LENGTH_SEC, _OTHER_LENGTH_SHARE * duration):
        return (f"it is of a call of {length:.1f} s and the recording is {duration:.1f} s long")
    late = sum(1 for ln in timed if ln["start"] > duration)
    if late > _MAX_PAST_END * len(timed):
        return (f"{late} of its {len(timed)} timed lines start after the end of the "
                f"recording ({duration:.1f} s); times must be seconds from the start")
    hit = _near_sound(caller, turns)
    if hit < _MIN_MATCHED * len(caller):
        return (f"only {hit} of its {len(caller)} caller lines fall within "
                f"{TOLERANCE_SEC:.1f} s of a sound from the caller")
    return None


def _near_sound(caller: List[dict], turns: Dict[str, list]) -> int:
    return sum(1 for ln in caller if any(
        _distance(ln["start"], t) <= TOLERANCE_SEC for t in turns["caller"]))


def _doubt(words: dict, timed: List[dict], caller: List[dict], turns: Dict[str, list],
           duration: float) -> Optional[str]:
    """Why the file cannot be confirmed as this call's, or None. Times that line
    up confirm it by two signs: close to the sound, and closer than when moved.
    With the same stated length one sign is enough. The length alone is not: two
    calls can be equally long."""
    length = words.get("length_sec")
    same_length = bool(length) and abs(length - duration) <= _SAME_LENGTH_SEC
    near = _near_sound(caller, turns) >= _CONFIRM_MATCHED * len(caller)
    if len(timed) < _MIN_LINES_TO_CONFIRM:
        few = f"{len(timed)} timed line{'s are' if len(timed) != 1 else ' is'} too few to tell"
        return None if same_length and near else few
    if duration <= _MIN_SECONDS_TO_CONFIRM:
        return (None if same_length and near
                else f"a recording of {duration:.1f} s is too short to tell")
    onsets = {role: [a for a, _ in turns[role]] for role in turns}

    def error(moved):  # the best of a few small shifts: exports run early or late
        return min(_onset_error(timed, onsets, moved + s, duration)
                   for s in (-1.0, -0.5, 0.0, 0.5, 1.0))

    here = error(0.0)
    far = [error(5.0 + 0.5 * k)
           for k in range(int((min(duration - 5.0, 65.0) - 5.0) / 0.5) + 1)]
    signs = (here <= _MAX_ONSET_ERROR_SEC) + (sum(e <= here for e in far) <= 0.05 * len(far))
    if near and signs >= (1 if same_length else 2):
        return None
    return "its times do not clearly line up with the voices"


def _assign(caller: List[dict], turns: List[Tuple[float, float]]) -> Tuple[Dict[int, List[dict]], set]:
    """``({turn number: its lines}, turns whose words are unclear)``."""
    whole = all(ln["start"] == int(ln["start"]) for ln in caller)
    said: Dict[int, List[dict]] = {}
    unclear = set()
    for ln in caller:
        near = sorted((_distance(ln["start"], t), abs(ln["start"] - t[0]), k)
                      for k, t in enumerate(turns)
                      if _distance(ln["start"], t) <= TOLERANCE_SEC)
        if not near:
            continue
        said.setdefault(near[0][2], []).append(ln)
        for d, _, k in near[1:]:
            if whole or d <= near[0][0] + _AS_NEAR_SEC:
                unclear.update((near[0][2], k))
        if ln["end"] is not None:  # one line over two turns: whose word is whose?
            for k, t in enumerate(turns):
                if k > near[0][2] and t[0] < ln["end"] - _AS_NEAR_SEC:
                    unclear.add(k)
    return said, unclear


def _clean(text: str) -> str:
    """One printable line, short enough to read beside a finding."""
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= 80 else text[:77] + "..."


def _size(c: dict) -> float:
    d = c.get("durations") or {}
    return float(d.get("overlap_sec") or d.get("gap_sec") or d.get("trailing_silence_sec") or 0.0)


def apply(result: dict, words: dict, tracks, hop: float, *, keep_text: bool = True,
          pitched: Optional[Callable[[List[int]], List[bool]]] = None) -> None:
    """Read the words of :func:`load_words` into a ``scan_recording`` result, in
    place, and add its ``words`` block. ``tracks`` are the
    :class:`hotato.scan.VoiceTracks` the result was read from, and ``pitched`` the
    caller's :func:`hotato.scan.pitch_reader`. With
    ``keep_text`` off, no word of the file is in the result."""
    sc = _scan.ScanConfig()
    duration = result["duration_sec"]
    lines = [p for ln in words["lines"] for p in _split_at_pauses(ln, sc.turn_end_silence_sec)]
    timed = [ln for ln in lines if ln["start"] is not None]
    caller = [ln for ln in timed if ln["role"] == "caller"]
    turns = {role: _turns(vad.active_trimmed, hop, sc.turn_end_silence_sec, sc.min_burst_sec)
             for role, vad in (("caller", tracks.caller), ("agent", tracks.agent))}
    block: Dict[str, Any] = {
        "source": words["source"], "used": False, "confirmed": False, "reason": None,
        "tolerance_sec": TOLERANCE_SEC, "caller_lines": len(caller),
        "agent_lines": sum(1 for ln in timed if ln["role"] == "agent"),
        "lines_without_time": len(lines) - len(timed), "caller_lines_matched": 0,
        "moments": [], "removed": [],
    }
    result["words"] = block
    if not caller:
        block["reason"] = "it holds no caller line with a time"
        return
    block["reason"] = _refusal(words, timed, caller, turns, duration)
    if block["reason"]:
        return
    block["used"] = True
    block["reason"] = _doubt(words, timed, caller, turns, duration)
    block["confirmed"] = block["reason"] is None
    said, unclear = _assign(caller, turns["caller"])
    block["caller_lines_matched"] = sum(len(v) for v in said.values())
    track, other = tracks.caller.active_trimmed, tracks.agent.active_trimmed
    known: Dict[int, Tuple[float, float]] = {}

    def spoken(k):
        """``(start, length)`` of the words in the caller's turn ``k``."""
        if k not in known:
            known[k] = _word_part(track, tracks.rms["caller"], hop, turns["caller"][k],
                                  sc.min_burst_sec, pitched)
        return known[k]

    def both(a, b):
        """Seconds between ``a`` and ``b`` in which both talk."""
        i, j = round(a / hop), round(b / hop)
        return sum(1 for x, y in zip(track[i:j], other[i:j]) if x and y) * hop

    _judge(result, block, said, unclear, turns, spoken, both,
           [ln for ln in timed if ln["role"] == "agent"], sc, keep_text)


def _judge(result, block, said, unclear, turns, spoken, both, agent_lines, sc, keep_text) -> None:
    mine, theirs = turns["caller"], turns["agent"]
    listed, unlisted = result["candidates"], result["unlisted"]

    def text_of(k):
        return " ".join(ln["text"] for ln in said.get(k, []))

    def meant(k):
        a, b = mine[k]
        return _unlooped(text_of(k), b - a)

    def sense(k):
        return None if k in unclear else meaning(meant(k))

    def too_long(k):
        """Is there more sound than these words take? Then the file lost some."""
        return spoken(k)[1] > 0.5 + 0.5 * _spoken(meant(k)) + 1e-9

    def turn_at(t):
        return next((k for k, (a, b) in enumerate(mine) if a - 0.1 <= t <= b), None)

    def entry(rows, k):
        a, b = mine[k]
        return min((c for c in rows if c["kind"] == _OVERLAP and not c.get("echo_covered")
                    and c.get("caller_voice") is not False and a - 0.1 <= c["t_sec"] <= b),
                   key=lambda c: abs(c["t_sec"] - a), default=None)

    def talking_until(k):
        """The end of the agent's turn that the caller came in on, or None. An agent
        between two sentences is still talking: the pause is shorter than the one that
        ends a turn. So is one that began in the same moment, before it could hear the
        caller."""
        a = mine[k][0]
        return next((e for s, e in theirs if s <= a + sc.same_start_sec and e > a), None)

    def stop_after(k):
        """Seconds from the caller's first word to the agent's stop; None when the
        agent was not talking, or did not stop. Below zero when it stopped between the
        caller's first sound and first word."""
        end = talking_until(k)
        if end is None or result["duration_sec"] - end < sc.turn_end_silence_sec:
            return None
        return end - spoken(k)[0]

    def started_over(k):
        """The listed talk-over of an agent that came out of its own pause while the
        caller spoke, or None."""
        a, b = mine[k]
        return next((c for c in listed if c["kind"] == "agent_start_during_caller"
                     and not c.get("echo_covered") and a - 0.1 <= c["t_sec"] <= b), None)

    def is_echo(k):
        """Did the sound say that this is no caller: the agent's echo, or a noise?"""
        a, b = mine[k]
        return any(a - 0.1 <= c["t_sec"] <= b and (
            c["kind"] == _scan.ECHO_CORRELATED_KIND or c.get("echo_covered")
            or c.get("caller_voice") is False) for c in listed + unlisted)

    def in_a_pause(k, after):
        """The stop as an entry of its own. A caller who comes in between two sentences
        of the agent is over no sound yet, so the scan has none. No saved test
        either: at its onset the agent is silent."""
        a = spoken(k)[0]
        c = {"t_sec": round(a, 3), "kind": _OVERLAP,
             "durations": {"overlap_sec": round(both(a, min(mine[k][1], a + after)), 3)},
             "agent_reaction": {"went_silent_within_search": True, "after_sec": round(after, 3),
                                "search_window_sec": ScoreConfig().max_search_sec},
             "agent_paused": True, "eligible_actions": {}}
        unlisted.append(c)
        return c

    def note(k, t, judged, counted, **more):
        row = {"t_sec": round(t, 3), "judged": judged, "counted": counted, **more}
        if keep_text and k is not None and said.get(k):
            row["said"] = _clean(text_of(k))
            # What the platform says of the caller's own line, and of the agent's
            # line that was under way.
            under = [ln for ln in agent_lines if ln["start"] <= mine[k][0] + _AS_NEAR_SEC][-1:]
            flags = {role: {key: _clean(v) if isinstance(v, str) else v
                            for key, v in ln["reported_by_platform"].items()}
                     for role, group in
                     (("caller", said[k]), ("agent", under))
                     for ln in group if ln.get("reported_by_platform")}
            if flags:
                row["reported_by_platform"] = flags
        block["moments"].append(row)
        return row

    def count(c, reason, row):
        """List ``c`` (again) with its reason and the words."""
        if c in unlisted:
            unlisted.remove(c)
            c.pop("listed", None)
            at = next((n for n, x in enumerate(listed) if x["kind"] == _scan.ECHO_CORRELATED_KIND
                       or _size(x) < _size(c)), len(listed))
            listed.insert(at, c)
        c["reason"] = reason
        if c.get("eligible_actions"):
            c["eligible_actions"] = _rule.eligible_actions_json(_rule.normalize(c))
        show(c, row)

    def show(c, row):
        c["words"] = {key: row[key] for key in _PRIVATE if key in row}

    def clear(c, k, judged):
        """The words speak against counting turn ``k``: take ``c`` out, when it
        is listed. A file that is not confirmed takes nothing out."""
        if c is None or not block["confirmed"]:
            row = note(k, mine[k][0], judged, c is not None)
            if c is not None:
                c["words_would_clear"] = True
                show(c, row)
            return
        from .autopsy import display_kind, incidents_from_candidates

        note(k, mine[k][0], judged, False)
        was = incidents_from_candidates([c])[0]
        block["removed"].append({"t_sec": c["t_sec"], "severity": was["severity"],
                                 "kind": display_kind(was)})
        listed.remove(c)
        c["listed"] = False
        unlisted.append(c)
        unlisted.sort(key=lambda x: x["t_sec"])

    def asked(k):
        """Had the agent asked something since the caller last spoke?"""
        a = mine[k][0]
        since = max((ln["start"] for j in said if j < k for ln in said[j]), default=-1.0)
        return any(since < ln["start"] <= a + _AS_NEAR_SEC and _asked(ln["text"])
                   for ln in agent_lines)

    def drop(name, k, counted=False):
        """Take a note of the sound out: a finding stands in its place, or the
        words of a confirmed file answer it."""
        if not (counted or block["confirmed"]):
            return
        a, b = mine[k]
        result[name] = [r for r in result[name] if not a - 0.1 <= r["t_sec"] <= b]

    stops = {turn_at(r["t_sec"]) for r in result["short_stops"]}
    overlaps = {turn_at(r["t_sec"]) for r in result["short_overlaps"]}
    for k, (a, b) in enumerate(mine):
        what = sense(k)
        after = stop_after(k)
        there, hidden = entry(listed, k), entry(unlisted, k)
        if what is None:
            if k in stops or k in overlaps:
                note(k, a, "unclear" if k in unclear else "no_words", False)
            continue
        if what == "agreement":
            nxt = mine[k + 1][0] if k + 1 < len(mine) else None
            back = next((s for s, _ in theirs if s >= b), None)
            if too_long(k):
                why = "sound_longer_than_words"
            elif nxt is not None and nxt - b <= _GO_ON_SEC and (back is None or nxt < back):
                why = "caller_went_on"
            else:
                why = None
            stopped = after is not None and after <= sc.slow_yield_max_sec + 1e-9
            over = None if there or hidden else started_over(k)
            if (stopped and after >= _MIN_REACTION_SEC - 1e-9
                    and (there or hidden or not is_echo(k))):
                if why:
                    if there is None and over is None:
                        note(k, a, "agreement", False, why=why)
                elif asked(k):
                    clear(there, k, "answer_to_question")
                    drop("short_stops", k)
                elif (there or over) and not block["confirmed"]:
                    show(there or over, note(k, a, STOPPED_FOR_AGREEMENT, True))
                else:
                    if over is not None:    # the same moment, told as what it is
                        listed.remove(over)
                    count(there or hidden or in_a_pause(k, after), STOPPED_FOR_AGREEMENT,
                          note(k, a, STOPPED_FOR_AGREEMENT, True))
                    drop("short_stops", k, counted=True)
            elif not stopped and not why:
                if over is not None and talking_until(k) is None:
                    over = None     # a new answer begun over the caller, not the same one
                if there or over or k in overlaps:
                    clear(there or over, k, "talked_on_over_agreement")
                    drop("short_overlaps", k)
            elif why and there is None and k in overlaps:
                note(k, a, "agreement", False, why=why)
            continue
        if what == "stop" and k in overlaps and hidden is not None and (
                after is None or after > sc.slow_yield_max_sec):
            count(hidden, STOP_WORD_IGNORED, note(k, a, STOP_WORD_IGNORED, True))
            drop("short_overlaps", k, counted=True)
            continue
        if k in stops:
            note(k, a, "stopped_for_other_words", False)
            drop("short_stops", k)
        elif there is not None and after is not None and (
                (b - a <= sc.overyield_max_sec + 1e-9 and after <= sc.yield_ok_sec + 1e-9)
                or (_spoken(meant(k)) == 1 and not too_long(k)
                    and after <= min(b - spoken(k)[0], sc.slow_yield_max_sec) + 1e-9)):
            # Listed because the sound has no pitch, and the words say it was speech; or
            # as a slow stop, and the caller said a single word. An agent that is quiet
            # before the sound of one word is over gave way at once: what came before
            # the word in that sound is breath or the room.
            clear(there, k, "stopped_for_other_words")
        elif k in overlaps:
            note(k, a, "talked_on_over_other_words", False)
    _cut_offs(result, mine, text_of, sense, note, count, sc)
    block["moments"].sort(key=lambda m: m["t_sec"])
    result["total_candidates"] = len(listed)
    if any(c.get("eligible_actions") for c in listed):
        result["note"] = _scan.SCAN_NOTE


def _cut_offs(result, mine, text_of, sense, note, count, sc) -> None:
    """The answers begun in a caller's pause (``pause_starts``), counted where
    the words before the pause cannot be the end of a sentence."""
    kept = []
    for p in result["pause_starts"]:
        k = next((n for n in range(len(mine) - 1, -1, -1)
                  if mine[n][1] <= p["agent_start_sec"] + 0.05), None)
        what = None if k is None or mine[k][1] < p["agent_start_sec"] - 2.0 else sense(k)
        if what is None:
            note(None, p["agent_start_sec"], "no_words", False)
            kept.append(p)
        elif (_tokens(text_of(k)[-_MAX_MEANT_CHARS:]) or [""])[-1] not in OPEN_WORDS:
            kept.append(p)
        else:
            c = {"t_sec": p["agent_start_sec"], "kind": "agent_start_during_caller",
                 "durations": {"overlap_sec": p["agent_stop_after_sec"],
                               "caller_kept_talking_sec": None},
                 "agent_reaction": None, "eligible_actions": {}}
            result["unlisted"].append(c)
            count(c, CUT_OFF_MID_SENTENCE,
                  note(k, p["agent_start_sec"], CUT_OFF_MID_SENTENCE, True))
    result["pause_starts"] = kept


# --- what the output says -----------------------------------------------------------

#: The sentence under a counted finding. No caller words in it: it goes into
#: files that hold no transcript.
PLAIN = {
    STOPPED_FOR_AGREEMENT: ("the caller only agreed, with a short word like \"yes\" or "
                            "\"mm-hm\", and the agent stopped talking"),
    STOP_WORD_IGNORED: ("the caller asked the agent to stop or wait, and the agent "
                        "talked on"),
    CUT_OFF_MID_SENTENCE: ("the caller paused in mid-sentence, the agent started to "
                           "answer, and the caller went on"),
}

_NOTES = (
    ("stopped_for_other_words", "the agent stopped when the caller said something other "
                                "than a short agreement, not flagged"),
    ("answer_to_question", "the agent had asked something and the caller's short word may "
                           "answer it, not flagged"),
    ("talked_on_over_agreement", "the agent talked on while the caller only agreed, which "
                                 "is right, not counted"),
    ("talked_on_over_other_words", "the agent talked on over words that are neither an "
                                   "agreement nor a \"stop\", not counted: listen"),
    ("agreement", "the caller agreed but may have gone on or said more, not counted: listen"),
    ("unclear", "two caller sounds are too close together to tell which words belong to "
                "which; judged by sound alone"),
    ("no_words", "the words file has no words for the caller's sound; judged by sound alone"),
)


def said(inc: dict) -> Optional[str]:
    """The line under a finding that shows the caller's words."""
    w = inc.get("words") or {}
    if not w.get("said"):
        return None
    return f"caller said: \"{w['said']}\"" + _reported(w.get("reported_by_platform"))


def would_clear(inc: dict) -> Optional[str]:
    """The line beside a finding that stays although the words speak against it."""
    if not inc.get("words_would_clear"):
        return None
    return "the words would take this out, but the file is not confirmed as this call's: kept"


def added(result: dict) -> int:
    """How many findings rest on the words of a file that is not confirmed.
    They do not make a call judged that the sound alone could not judge."""
    if "words" not in result or result["words"]["confirmed"]:
        return 0
    return sum(1 for i in result["incidents"] if i.get("reason"))


def _reported(flags: Optional[dict]) -> str:
    bits = []
    for role, f in (flags or {}).items():
        for key, value in f.items():
            if key == "original_message":
                bits.append(f"{role} text before the cut: \"{_clean(value)}\"")
            else:
                bits.append(f"{role} line {key.replace('_', ' ')}: {'yes' if value else 'no'}")
    return f"  (reported by the platform: {'; '.join(bits)})" if bits else ""


def lines(result: dict, shown: int = 5) -> List[str]:
    """What every surface says about the words file, one string a line."""
    w = result.get("words")
    if not w:
        return []
    if not w["used"]:
        return [f"WARNING: the words file was not used: {w['reason']}. This result is from "
                "sound alone"]
    out = [f"words: {w['caller_lines_matched']} of {w['caller_lines']} caller lines "
           f"({w['source']}) match the caller's sound within {w['tolerance_sec']:.1f} s"
           + (f"; {w['lines_without_time']} lines have no time and were left out"
              if w["lines_without_time"] else "")]
    if not w["confirmed"]:
        out.append(f"WARNING: the words file could not be confirmed as this call's: {w['reason']}")
    if not w.get("agent_lines", 1) and any(m["judged"] == STOPPED_FOR_AGREEMENT for m in w["moments"]):
        out.append("note: the words file has no agent line with a time, so a \"yes\" that answered "
                   "a question is counted like one that only agreed: listen")
    for judged, sentence in _NOTES:
        rows = [m for m in w["moments"] if m["judged"] == judged and not m["counted"]]
        if rows:
            at = ", ".join(f"{m['t_sec']:.2f} s" + (f" (\"{m['said']}\")" if m.get("said") else "")
                           for m in rows[:shown])
            more = f" and {len(rows) - shown} more" if len(rows) > shown else ""
            if not w["confirmed"] and judged not in ("unclear", "no_words"):
                sentence = f"if the file is this call's, {sentence}"
            out.append(f"note: {sentence}: {at}{more}")
    return out


def without_text(result: dict) -> dict:
    """The result with the caller's words and the platform's texts taken out:
    the copy ``hotato pin`` reads later."""
    if "words" not in result:
        return result
    block = result["words"]
    return {
        **result,
        "words": {**block, "moments": [{k: v for k, v in m.items() if k not in _PRIVATE}
                                       for m in block["moments"]]},
        "incidents": [{k: v for k, v in i.items() if k != "words"} for i in result["incidents"]],
    }
