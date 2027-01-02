"""Literal, single-line values for GitHub reports (stdlib only)."""

from __future__ import annotations

import re

# GitHub also resolves references *after* Markdown entities have been
# decoded. Keep reference-like text in code, which that pass skips.
# An infix @ is not a mention. Only treat it as email syntax when a
# dotted domain follows (not, for example, the decimal in pass@1=0.400).
_AT = re.compile(r"(?<!\w)@(?=[\w-])|@(?=[\w-]+\.[\w-])")
_REFERENCE = re.compile(r"#\d|://|www\.|(?<![\w@.])[0-9a-f]{7,40}\b", re.I)
_HTML_OPEN = re.compile(r"<(?![ 0-9])")
# Inline links/images, reference links and definitions, footnotes and tasks.
# A standalone [annotation] or [low, high] is just text.
_BRACKET_MARKUP = re.compile(r"\][(\[]|^\[.*\]:|\[\^|^\[[ xX]\] ")


def line(value, cap=None):
    # JSON may even contain an unpaired surrogate, not encodable in UTF-8.
    raw = str(value if value is not None else "")
    raw = re.sub(r"[\ud800-\udfff\x00]", "�", raw)
    text = " ".join(raw.split()) if cap else re.sub(r"[^\S ]+", " ", raw).strip()
    if cap and len(text) > cap:
        text = text[:cap - 3].rstrip() + "..."
    return text


def text(value, *, cap=None, strict=False, code=False):
    """A phrase or GFM table cell, never a link target or trusted markup."""
    if type(value) in (int, float, bool) and not cap and not code:
        return str(value)
    s = line(value, cap)
    literal = code or _AT.search(s) or _REFERENCE.search(s)
    brackets = _BRACKET_MARKUP.search(s)
    # Preserve comparisons, ordinary ampersands and punctuation in prose.
    # The PR renderer also has an established, stricter punctuation style.
    s = re.sub(r"&(?=#|[a-zA-Z][a-zA-Z0-9]*;)", "&amp;", s)
    if _HTML_OPEN.search(s) or s.startswith(">"):
        s = _HTML_OPEN.sub("&lt;", s).replace(">", "&gt;")
    # Escape backslashes before pipes, even when a pipe already looks escaped.
    s = re.sub(r"[\\|*~]", r"\\\g<0>", s)
    if brackets:
        s = re.sub(r"[\[\]!()]", r"\\\g<0>", s)
    elif strict:
        s = re.sub(r"[!()]", r"\\\g<0>", s)
    if s.count("$") >= 2:
        s = s.replace("$", r"\$")
    s = re.sub(r"_" if strict else r"(?<!\w)_|_(?!\w)", r"\\_", s)
    s = re.sub(r"^(\d{1,9})([.)])(?= |$)", r"\1\\\2", s)
    s = re.sub(r"^(?:[-+](?= )|-(?=--)|=+$)", r"\\\g<0>", s)
    s = re.sub(r"^#|#(?=\d)", "&#35;", s)
    s = re.sub(r"(?i)www\.", lambda m: m[0][:3] + "&#46;", s)
    s = _AT.sub("&#64;", s)
    s = s.replace("`", "&#96;").replace("://", "&#58;//")
    return f"<code>{s}</code>" if literal else s


def bullet_label(value):
    """Include the separator when checking for a Markdown ``[name]:`` definition."""
    return text(f"{value}:")


def code(value, cap=None):
    """Keep simple identifiers in their original inline-code style."""
    s = line(value, cap) or "?"
    if ("\\" in s or _HTML_OPEN.search(s) or _BRACKET_MARKUP.search(s)
            or _AT.search(s) or re.search(r"#\d|://|www\.", s, re.I)):
        return text(s, code=True)
    return "`" + s.replace("`", "'").replace("|", "\\|") + "`"


def count(value):
    """Do not let a malformed counter supply prose on the verdict line."""
    return value if type(value) is int and value >= 0 else "?"


def comment(lines):
    """Fit GitHub's 65,536 character limit even in UTF-8 bytes. Never
    split a row, code span or fenced example. The marker and verdict come first.
    """
    body = "\n".join(lines) + "\n"
    limit = 60000
    if len(body.encode()) <= limit:
        return body
    notice = ("\n_Truncated to stay under the pull-request comment size limit; "
              "see the full result JSON._\n")
    remaining = limit - len(notice.encode())
    end = 0
    fenced = False
    for i, row in enumerate(lines):
        remaining -= len(row.encode()) + 1
        if remaining < 0:
            break
        if row.startswith("```"):
            fenced = not fenced
        if not fenced:
            end = i + 1
    return "\n".join(lines[:end]) + "\n" + notice


def fenced_command(command: str, *, from_argv: bool = False) -> str:
    """Keep shell quoting intact inside a fixed triple-backtick fence."""
    if (not from_argv and "\n" in command) or '```' in command or re.search(r'[\r\x00\ud800-\udfff]', command):
        return '# Command omitted: cannot display it literally in this code block.'
    return command


_XML = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;",
                      "\t": "&#9;", "\n": "&#10;", "\r": "&#13;"})
# XML 1.0 has no way to write these, not even as numbers.
_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def xml(value) -> str:
    """Text for a JUnit file, which stays readable whatever a test is called."""
    text = _NOT_XML.sub(lambda m: ascii(m[0])[1:-1], str(value if value is not None else ""))
    return text.translate(_XML)
