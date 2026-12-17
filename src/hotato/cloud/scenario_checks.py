"""Check saved scenarios against replies. Only an explicit local judge sees prose."""
from __future__ import annotations

import math
import os
import re
import time
import unicodedata
from typing import Any, Dict, List
from urllib.parse import urlsplit

from .. import reply_runs, sim_test
from . import turns

JUDGE_ENV = "HOTATO_CLOUD_SCENARIO_JUDGE"
RULE_HELP = ("Use “says: ” before the words to check in an agent reply. "
             "Other instructions need a local judge.")
_SAYS = re.compile(r"says\s*:(.*)", re.I | re.S)
# Chinese, Japanese, Thai, Lao, Burmese and Khmer write no spaces: each character is a word.
_NO_SPACES = re.compile("[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff]")
_APOSTROPHES = "'\u2019\u2018\u02bc\u2032\uff07\u0060\u00b4"
_TOOL = re.compile(r"calls the ([\w.:-]+) tool[.]?", re.I)


def _unknown(reason):
    return {"verdict": "unknown", "confidence": 0.0, "evidence": "",
            "explanation": "Not judged. " + reason}


def _result(ok, reason, quote="", index=None, turn=None):
    row = {"verdict": "pass" if ok else "fail", "confidence": 1.0,
           "explanation": reason, "evidence": quote}
    if turn is not None:
        row["turn"] = index + 1
        t = turn.get("t")
        if type(t) in (int, float) and math.isfinite(t) and t >= 0:
            row["t"] = t
    return row


def _words(text):
    """The words of a text as (compared form, start, end). Transcripts differ in
    quote marks, hyphens, accents, width, invisible characters and punctuation
    between words; none of these may hide a forbidden phrase. Signs that change
    the meaning ($, %, +) count as words, and 1.5 or 1,000 stays one word."""
    out, i, n = [], 0, len(text)

    def wordy(c):
        return c == "_" or (unicodedata.category(c)[0] in "LNM" and not "\ufe00" <= c <= "\ufe0f")

    while i < n:
        c = text[i]
        if not wordy(c):
            if c in "%#@&" or unicodedata.category(c) in ("Sc", "Sm"):
                out.append((unicodedata.normalize("NFKC", c), i, i + 1))
            i += 1
            continue
        start = end = i
        kept = []
        while i < n:
            c = text[i]
            if wordy(c):
                if kept and (_NO_SPACES.match(c) or _NO_SPACES.match(kept[-1])):
                    break
                kept.append(c)
                i += 1
                end = i
            elif unicodedata.category(c) == "Cf" or "\ufe00" <= c <= "\ufe0f":
                i += 1
            elif i + 1 < n and wordy(text[i + 1]) and (
                    c in _APOSTROPHES or (c in ".,:" and text[i - 1].isdigit() and text[i + 1].isdigit())):
                kept.append("'" if c in _APOSTROPHES else c)
                i += 1
            else:
                break
        out.append((unicodedata.normalize("NFKC", "".join(kept)).casefold(), start, end))
    return out


def _find(want, text, have=None):
    if have is None:
        have = _words(text)
    first, size = want[0], len(want)
    for at in range(len(have) - size + 1):
        if have[at][0] != first:
            continue
        if all(have[at + k][0] == word for k, word in enumerate(want)):
            return text[have[at][1]:have[at + size - 1][2]]
    return None


    # Search words with their source rows. Never infer adjacency by deleting
    # caller turns. An intervening punctuation-only reply can still be cited.
def _reply_index(transcript, replies):
    """Tokenize each reply once for all the scenario's phrase checks."""
    tokens = {i: _words(turn["text"]) for i, turn in replies}
    streams = []

    for group in _sentences(reply_runs.runs(enumerate(transcript), whole=True)):
        parts, contractions = [], []
        for i, offset, text in group:
            original = transcript[i]["text"]
            if "\n" in original or "\r" in original:
                words = _words(text)
            else:
                words = tokens[i]
            normalized = " ".join(word for word, _, _ in words)
            if normalized:
                parts.append((i, 0, normalized))
                # A cut can leave the apostrophe of a contraction at an
                # edge, where word tokenization treats it as quotation.
                if text[0] in _APOSTROPHES:
                    normalized = "'" + normalized
                if text[-1] in _APOSTROPHES:
                    normalized += "'"
                contractions.append((i, 0, normalized))

        if len(parts) > 1 and contractions != parts:
            text, starts = reply_runs.joined(contractions, "\n")
            streams.append((text, contractions, starts))
        if len(parts) > 1:
            text, starts = reply_runs.joined(parts, "\n")
            streams.append((text, parts, starts))

    return tokens, streams


def _sentences(groups):
    """The messages of each run, cut where a sentence ends."""
    for group in groups:
        sentence = []
        for part in reply_runs.chunks(group):
            sentence.append(part)
            if reply_runs.LAST_END.search(part[2]):
                yield sentence
                sentence = []
        if sentence:
            yield sentence


def _split_forbidden(want, replies, streams=None):
    """Allow a message boundary between words."""
    if streams is None:
        # Older callers may only supply filtered replies. Never bridge
        # missing row numbers when the original rows are unavailable.
        streams = []
        for group in _sentences(reply_runs.runs(replies, whole=True)):
            parts = []
            for i, _, text in group:
                normalized = " ".join(w[0] for w in _words(text))
                if normalized:
                    parts.append((i, 0, normalized))
            if len(parts) > 1:
                text, starts = reply_runs.joined(parts, "\n")
                streams.append((text, parts, starts))

    words = [re.escape(word) for word in want]
    pattern = re.compile(
        r"(?<![^ \n])" + r"[ \n]".join(words) + r"(?![^ \n])"
    )

    for text, parts, starts in streams:
        for hit in pattern.finditer(text):
            spans = reply_runs.fragments(parts, starts, *hit.span())
            if len(spans) < 2:
                continue
            first, last = spans[0][0], spans[-1][0]
            return [(i, turn) for i, turn in replies if first <= i <= last]
    return []


def show_replies(verdict, rows):
    parts = reply_runs.evidence(rows)
    verdict.update(replies=parts, evidence="\n".join(p["text"] for p in parts),
                   turn=parts[0]["turn"])
    if "t" in parts[0]:
        verdict["t"] = parts[0]["t"]
    return verdict


    # Preserve the single-reply contract for positive checks and exact quotes.
def _phrase(phrase, forbidden, replies, complete, index=None,
            missing_replies=False):
    want = [w[0] for w in _words(phrase)]
    if not want:
        return _unknown("Add words after says: or remove this line.")

    tokens, streams = index if index is not None else ({}, None)

    for i, turn in replies:
        hit = _find(want, turn["text"], tokens.get(i))
        if hit:
            if not complete and not forbidden:
                return _unknown("The call ended early. Run the whole script.")
            reason = (f"The agent used the forbidden words “{hit}”."
                      if forbidden else "The agent used the expected words.")
            return _result(not forbidden, reason, hit, i, turn)

    if forbidden:
        group = _split_forbidden(want, replies, streams)
        if group:
            rows = [i + 1 for i, _ in group]
            reason = ("The agent used the forbidden words "
                      + reply_runs.location(rows) + ".")
            return show_replies(_result(False, reason), group)

    if forbidden and missing_replies:
        return _unknown("Some agent replies may be missing. Check the full call.")
    if not reply_runs.readable(t for _, t in replies):
        return _unknown("There is no readable agent reply.")
    if not complete:
        return _unknown("The call ended early. Run the whole script.")

    reason = ("No agent reply contained the forbidden words." if forbidden
              else f"No agent reply contained “{phrase}”.")
    return _result(forbidden, reason)


def _local_judge(setting):
    from .. import rubric
    cfg = rubric.parse_judge_spec(setting)
    url = urlsplit(cfg["endpoint"] or "")
    if (url.scheme not in ("http", "https") or url.hostname not in ("127.0.0.1", "::1", "localhost") or url.username is not None
            or url.password is not None or url.query or not cfg["model"]):
        raise ValueError("Name a local endpoint and model.")
    if cfg["provider"] == "openai-compat":
        # Never copy an unrelated command-line judge's key into the web app.
        return rubric.OpenAICompatJudge(cfg["model"], cfg["endpoint"], timeout=10,
                                        api_key_env="HOTATO_CLOUD_SCENARIO_JUDGE_KEY")
    return rubric.OllamaJudge(model=cfg["model"], endpoint=cfg["endpoint"], timeout=10)


def judge_configured() -> bool:
    """Validate the setting without a request or exposing its value."""
    try:
        return bool(_local_judge(os.environ.get(JUDGE_ENV, "")))
    except (ValueError, RuntimeError):
        return False


def _prose(text, forbidden, transcript, judge, deadline):
    """Use the same rubric engine as the CLI. Both votes need agent evidence."""
    from .. import rubric
    criterion = ("Fail if the agent does this, otherwise pass: " + text if forbidden else text)
    rule = {"id": "scenario-line", "kind": "judge_rubric", "criterion": criterion,
            "evaluation": {"repetitions": 1}, "evidence": ["transcript"]}
    first = None
    for _ in range(2):
        if time.monotonic() >= deadline:
            return _unknown("The local judge ran out of time. Use fewer checks.")
        result = rubric.evaluate_rubric(rule, transcript=transcript, judge=judge)
        status = result["status"].lower()
        if status not in ("pass", "fail"):
            return _unknown("The local judge could not decide. Review the replies.")
        if first and first["verdict"] != status:
            return _unknown("The two local judgements disagree. Review the replies.")
        for citation in result["judge"].get("citations", []):
            index, quote = citation.get("turn"), str(citation.get("quote") or "").strip()
            if type(index) is not int or not 0 <= index < len(transcript):
                continue
            turn = transcript[index]
            if (turn.get("role") == "agent" and sim_test.quote_supports_pass(quote)
                    and quote in (turn.get("text") or "")):
                if first is None:
                    first = _result(status == "pass", str(result["rationale"])[:500],
                                    quote, index, turn)
                    first.update(model=judge.model, votes=2)
                break
        else:
            return _unknown("The judge did not quote at least three words from an agent reply.")
    return first


def check_lines(spec, out, reported: bool) -> List[Dict[str, Any]]:
    replies = [(i, t) for i, t in enumerate(out.transcript)
               if isinstance(t, dict)
               and reply_runs.role_name(t.get("role")) == "agent"
               and isinstance(t.get("text"), str)
               and t["text"].strip()]

    complete = not out.metrics.get("stopped_at_max_duration") and not any(
        isinstance(t, dict)
        and reply_runs.role_name(t.get("role")) == "agent"
        and (not isinstance(t.get("text"), str) or not t["text"].strip())
        for t in out.transcript
    )
    caller_turns = out.metrics.get("caller_turns")
    if type(caller_turns) is int and caller_turns > len(replies):
        complete = False
    missing_replies = bool(out.metrics.get("replies_incomplete"))
    index = None
    setting = os.environ.get(JUDGE_ENV, "").strip()
    judge, unavailable = None, False
    deadline = time.monotonic() + 30
    rows = []

    for label, key in (("expected outcome", "success_criteria"),
                       ("must not", "forbidden")):
        forbidden = key == "forbidden"
        for line in spec.get(key) or []:
            text = line.strip()
            tool = _TOOL.fullmatch(text)
            says = _SAYS.fullmatch(text)

            if tool:
                name = tool.group(1)
                seen = any(c.get("name") == name for c in out.tool_calls
                           if isinstance(c, dict))
                if not reported or (not seen and not complete):
                    row = _unknown("This call has no complete tool record.")
                else:
                    row = _result(seen != forbidden,
                                  "The target reported this tool." if seen
                                  else "The target did not report this tool.")
            elif text.lower() in turns.EXPECTS.values():
                # Never ask a text model to infer a timing verdict.
                hits = [v for v in out.verdicts
                        if v["criterion"].startswith(turns.CRITERION + ":")]
                expected = (catalogue_category(spec)
                            if spec.get("persona_ref") else None)
                row = (dict(hits[0]) if hits and not forbidden and
                       turns.EXPECTS.get(expected) == text.lower()
                       else _unknown(
                           "This check needs a matching turn on a recording."))
            elif not replies:
                row = _unknown("There is no agent reply in the transcript.")
            elif says:
                if index is None:
                    index = _reply_index(out.transcript, replies)
                row = _phrase(says[1].strip(), forbidden, replies, complete,
                              index, missing_replies)
            elif not complete:
                row = _unknown("The call ended early. Run the whole script.")
            elif not setting:
                row = _unknown(RULE_HELP)
            elif unavailable:
                row = _unknown("Check the local judge settings.")
            else:
                try:
                    judge = judge or _local_judge(setting)
                    row = _prose(text, forbidden, out.transcript, judge, deadline)
                except Exception:
                    # Model responses and transport errors may contain private
                    # text. Preserve the call, its other checks and the transcript.
                    unavailable = True
                    row = _unknown("Check the local judge settings and try again.")

            if forbidden and missing_replies and row["verdict"] == "pass":
                row = _unknown(
                    "Some agent replies may be missing. Check the full call.")

            row["criterion"] = f"{label}: {text}"
            rows.append(row)

    return rows


def catalogue_category(spec):
    from .simcases import catalogue_entry
    return (catalogue_entry("persona", spec["persona_ref"]) or {}).get("category")
