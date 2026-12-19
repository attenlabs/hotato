"""Exact, repeatable edit counts and positions on text, without a recognizer."""

from __future__ import annotations

import itertools
import time

import pytest

from hotato import transcript_accuracy
from hotato.transcript_accuracy import measure


@pytest.mark.parametrize("reference,hypothesis,s,d,i", [
    ("the cat sat", "the cat sat", 0, 0, 0),
    ("the cat sat", "the dog sat", 1, 0, 0),
    ("the cat sat", "the sat", 0, 1, 0),
    ("the cat sat", "the fat cat sat", 0, 0, 1),
    ("a b c d e f", "a x c e f g", 1, 1, 1),
    ("a b c d", "b c d a", 0, 1, 1),  # not four substitutions
    ("go", "go go go", 0, 0, 2),       # WER can exceed one
    ("a b", "b a", 2, 0, 0),           # diagonal wins a tie
])
def test_word_edits(reference, hypothesis, s, d, i):
    w = measure(reference, hypothesis)["wer"]
    assert (w["substitutions"], w["deletions"], w["insertions"]) == (s, d, i)
    assert w["reference_length"] == len(reference.split())
    assert w["hypothesis_length"] == len(hypothesis.split())
    assert w["errors"] == len(w["differences"]) == s + d + i
    assert w["rate"] == (s + d + i) / len(reference.split())


def test_character_alignment_is_independent_of_words():
    report = measure("kitten", "sitting")
    assert report["wer"]["rate"] == 1
    c = report["cer"]
    assert c["rate"] == 3 / 6
    assert (c["substitutions"], c["deletions"], c["insertions"]) == (2, 0, 1)
    assert c["differences"] == [
        {"op": "substitute", "ref_index": 0, "hyp_index": 0, "ref": "k", "hyp": "s"},
        {"op": "substitute", "ref_index": 4, "hyp_index": 4, "ref": "e", "hyp": "i"},
        {"op": "insert", "ref_index": 6, "hyp_index": 6, "ref": None, "hyp": "g"},
    ]


def test_normalization():
    report = measure("  STRAẞE,\tCafe\u0301—ice-cream!\n", "strasse café  ice cream")
    assert report["wer"]["reference_length"] == 4
    assert report["wer"]["rate"] == report["cer"]["rate"] == 0
    assert measure("ice cream", "icecream")["cer"]["rate"] == 0
    assert measure("two", "2")["wer"]["rate"] == 1
    assert measure("cafe", "café")["cer"]["rate"] == 1 / 4


@pytest.mark.parametrize("hypothesis", ["", "hallucinated"])
def test_empty_reference_has_no_denominator(hypothesis):
    with pytest.raises(ValueError, match="reference"):
        measure("", hypothesis)


def test_empty_hypothesis():
    report = measure("no reply", "...")
    for metric, count in (("wer", 2), ("cer", 7)):
        score = report[metric]
        assert score["rate"] == 1
        assert score["deletions"] == score["errors"] == count
        assert score["differences"][0]["hyp"] is None


def _distance(a, b):
    """Small scalar oracle, independent of the fast traceback."""
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row = row, [i]
        for j, y in enumerate(b, 1):
            row.append(min(prev[j] + 1, row[-1] + 1, prev[j - 1] + (x != y)))
    return row[-1]


def test_short_alignments_are_minimal_and_reconstruct_hypothesis():
    strings = ["".join(t) for n in range(5) for t in itertools.product("ab", repeat=n)]
    for a, b in itertools.product(strings[1:], strings):
        edits = measure(a, b)["cer"]["differences"]
        assert len(edits) == _distance(a, b)
        i = j = 0
        for edit in edits:
            x, y = edit["ref_index"], edit["hyp_index"]
            assert x >= i and y >= j and a[i:x] == b[j:y]
            i, j = x + (edit["op"] != "insert"), y + (edit["op"] != "delete")
            assert (edit["ref"], edit["hyp"]) == (a[x:i] or None, b[y:j] or None)
        assert a[i:] == b[j:]


def test_long_transcript_under_five_seconds():
    # Widely spaced errors: trimming equal ends alone won't solve this case.
    words = ["read", "back", "the", "code"] * 1000
    heard = words.copy()
    heard[::100] = ["lead"] * 40
    start = time.perf_counter()
    report = measure(" ".join(words), " ".join(heard))
    elapsed = time.perf_counter() - start
    assert report["wer"]["rate"] == 40 / 4000
    assert report["cer"]["rate"] == 40 / 15000
    assert elapsed < 5


@pytest.mark.parametrize("reference, transcript", [
    (" ".join(f"a{i}" for i in range(100_000)), " ".join(f"b{i}" for i in range(100_000))),
    ("a" * 1_000_000, "b" * 1_000_000),
    ("a" * 2_000_000, "b"),
])
def test_transcripts_too_long_to_align_are_refused_before_the_work(reference, transcript, monkeypatch):
    def unexpected(*args):
        pytest.fail("must refuse before aligning")
    monkeypatch.setattr(transcript_accuracy, "_trace_columns", unexpected)
    with pytest.raises(ValueError, match="compare shorter parts"):
        measure(reference, transcript)


def test_a_long_transcript_with_few_differences_is_measured():
    words = [f"w{i}" for i in range(100_000)]
    heard = [*words[:50_000], "other", *words[50_001:]]
    result = measure(" ".join(words), " ".join(heard))
    assert result["wer"]["errors"] == 1 and result["wer"]["reference_length"] == 100_000


def test_two_hours_of_speech_is_within_the_limit(monkeypatch):
    """20,000 words of six characters, different from the first word to the last."""
    monkeypatch.setattr(transcript_accuracy, "_trace_columns", lambda ref, hyp: iter(()))
    reference = " ".join(f"a{i:05d}" for i in range(20_000))
    measure(reference, reference.replace("a", "b"))
