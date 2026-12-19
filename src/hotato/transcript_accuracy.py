"""Offline word and character error rates between two supplied transcripts."""

from __future__ import annotations

import math
import unicodedata
from collections import Counter, defaultdict
from functools import lru_cache
from typing import Iterator, Sequence

from . import errors

# Alignment time grows with the product of both lengths, after equal ends are
# skipped. This is 150,000 by 150,000 characters: over two hours of speech.
MAX_CELLS = 22_500_000_000
MAX_SPAN = 1_000_000  # both lengths together: every difference is listed


def load_text(path: str) -> str:
    """Read plain text or the same JSON turn shapes as judge and investigate."""
    if not path.lower().endswith(".json"):
        with errors.open_regular(path, "r", encoding="utf-8-sig") as stream:
            return stream.read()

    from .transcript_input import load_transcript_segments

    parts = []
    for n, turn in enumerate(load_transcript_segments(path), 1):
        if not isinstance(turn, dict) or not isinstance(turn.get("text"), str):
            raise ValueError(f"{path!r}: transcript turn #{n} needs a string 'text' field")
        parts.append(turn["text"])
    return " ".join(parts)


def _words(text: str) -> list[str]:
    folded = unicodedata.normalize("NFC", text.casefold())
    return "".join(" " if unicodedata.category(c).startswith("P") else c
                   for c in folded).split()


def _trace_columns(ref: Sequence[str], hyp: Sequence[str]) -> Iterator[tuple[int, int]]:
    """Myers' bit-vector Levenshtein recurrence, with checkpointed traceback.

    Column j contains distances from each reference prefix to hyp[:j].
    Bit i-1 of plus/minus records a +1/-1 change from row i-1 to i.
    The initial column is 0,1,...,n. One Python integer operation updates
    a whole column of bits, rather than looping over characters in Python.

    Keep every sqrt(m)-th column and replay one block at a time in reverse
    block order. This takes O(n sqrt(m)) bits for traceback, not an n*m
    table of Python objects. Bound the mask cache even for unique words.
    """
    if not ref or not hyp:
        return
    positions = defaultdict(list)
    for i, token in enumerate(ref):
        positions[token].append(i)

    @lru_cache(maxsize=256)
    def matches(token):
        bits = bytearray(len(ref) // 8 + 1)
        for i in positions.get(token, ()):
            bits[i >> 3] |= 1 << (i & 7)
        return int.from_bytes(bits, "little")

    mask = (1 << len(ref)) - 1

    def advance(plus, minus, token):
        # Carry through runs of +1s. A set bit in same means the distance
        # equals the diagonal predecessor; a clear bit means it costs one more.
        x = matches(token) | minus
        same = (((x & plus) + plus) ^ plus) | x
        right_plus = ((minus | ~(same | plus)) << 1) | 1  # row zero increases
        right_minus = (plus & same) << 1
        new_plus = (right_minus | ~(same | right_plus)) & mask
        new_minus = same & right_plus & mask
        return new_plus, new_minus, same

    block = math.isqrt(len(hyp)) + 1
    checkpoints = []
    plus, minus = mask, 0
    for start in range(0, len(hyp), block):
        checkpoints.append((start, plus, minus))
        if start + block < len(hyp):
            for token in hyp[start:start + block]:
                plus, minus, _ = advance(plus, minus, token)
    for start, plus, minus in reversed(checkpoints):
        columns = []
        for token in hyp[start:start + block]:
            plus, minus, same = advance(plus, minus, token)
            columns.append((same, plus))
        yield from reversed(columns)


def _differences(ref: Sequence[str], hyp: Sequence[str]) -> list[dict]:
    # Peel exact matches before allocating any vectors.
    i, j = len(ref), len(hyp)
    while i and j and ref[i - 1] == hyp[j - 1]:
        i -= 1
        j -= 1
    start = 0
    while start < min(i, j) and ref[start] == hyp[start]:
        start += 1

    if (i - start) * (j - start) > MAX_CELLS or i + j - 2 * start > MAX_SPAN:
        raise ValueError(f"transcripts differ over {i - start:,} by {j - start:,} words or characters, more than "
                         "can be aligned in reasonable time; compare shorter parts")

    edits = []
    columns = _trace_columns(ref[start:i], hyp[start:j])
    same, plus = next(columns, (0, 0))
    while i > start and j > start:
        # Prefer diagonal, then delete, then insert. A mismatch can
        # take the diagonal iff it costs one more than its predecessor.
        bit = 1 << (i - start - 1)
        if ref[i - 1] == hyp[j - 1] or not (same & bit):
            i -= 1
            j -= 1
            if ref[i] != hyp[j]:
                edits.append(("substitute", i, j))
        elif plus & bit:
            i -= 1
            edits.append(("delete", i, j))
            continue  # only deletion stays in the current column
        else:
            j -= 1
            edits.append(("insert", i, j))
        same, plus = next(columns, (0, 0))
    edits.extend(("delete", k, j) for k in range(i - 1, start - 1, -1))
    edits.extend(("insert", i, k) for k in range(j - 1, start - 1, -1))
    return [{"op": op, "ref_index": i, "hyp_index": j,
             "ref": None if op == "insert" else ref[i],
             "hyp": None if op == "delete" else hyp[j]}
            for op, i, j in reversed(edits)]


def _score(ref: Sequence[str], hyp: Sequence[str]) -> dict:
    edits = _differences(ref, hyp)
    counts = Counter(edit["op"] for edit in edits)
    return {
        "reference_length": len(ref), "hypothesis_length": len(hyp),
        "substitutions": counts["substitute"], "deletions": counts["delete"],
        "insertions": counts["insert"], "errors": len(edits),
        "rate": len(edits) / len(ref), "differences": edits,
    }


def measure(reference: str, hypothesis: str, *, max_wer: float | None = None,
            max_cer: float | None = None) -> dict:
    """Measure both rates. No denominator means no measurement, not a pass."""
    for name, limit in (("--max-wer", max_wer), ("--max-cer", max_cer)):
        if limit is not None and (not math.isfinite(limit) or limit < 0):
            raise ValueError(f"{name} must be a finite non-negative rate")
    ref, hyp = _words(reference), _words(hypothesis)
    if not ref:
        raise ValueError("empty reference after normalization: WER and CER are undefined")
    # Characters first: theirs is the larger table, so an input too long to align is refused early.
    cer = _score("".join(ref), "".join(hyp))
    wer = _score(ref, hyp)
    failed = ((max_wer is not None and wer["rate"] > max_wer)
              or (max_cer is not None and cer["rate"] > max_cer))
    return {
        "tool": errors.TOOL, "schema_version": errors.SCHEMA_VERSION,
        "kind": "transcript-accuracy", "deterministic": True, "label": "measured from text",
        "normalization": "casefold, NFC, punctuation to spaces, split whitespace; CER excludes spaces",
        "wer": wer, "cer": cer, "max_wer": max_wer, "max_cer": max_cer,
        "exit_code": int(failed),
    }
