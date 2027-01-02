"""Audio under a licence that asks for credit keeps it on the reports made from it."""

import html
import json
import shutil
from pathlib import Path

import pytest

from hotato.report import build_report_html, build_report_md

REAL = Path(__file__).resolve().parents[1] / "corpus" / "real"
CLIP = "ami-en2002b-take-0149"
LICENCE_URL = "https://creativecommons.org/licenses/by/4.0/"

pytestmark = pytest.mark.skipif(
    not (REAL / "audio" / f"{CLIP}.example.wav").is_file(),
    reason="corpus/real/audio not present (partial checkout / sdist)")


def _attribution(clip=CLIP):
    label = json.loads((REAL / "scenarios" / f"{clip}.json").read_text(encoding="utf-8"))
    return label["attribution"]


def _single(path):
    return dict(stereo=str(path), expect="yield", onset_sec=3.0)


def test_one_recording_with_a_label_beside_it_is_credited():
    notice = _attribution()["notice"]
    options = _single(REAL / "audio" / f"{CLIP}.example.wav")

    page, _ = build_report_html(**options)
    text, _ = build_report_md(**options)

    assert page.count("<b>Audio credit.</b>") == 1
    assert html.escape(notice) in page
    assert LICENCE_URL in page
    assert text.count("Audio credit.") == 1
    assert LICENCE_URL in text


def test_whole_set_is_credited_once():
    options = dict(suite="barge-in", scenarios_dir=str(REAL / "scenarios"),
                   audio_dir=str(REAL / "audio"))

    page, _ = build_report_html(**options)
    text, _ = build_report_md(**options)

    assert page.count("<b>Audio credit.</b>") == 1
    assert text.count("Audio credit.") == 1


def test_a_missing_or_broken_label_adds_no_credit_and_breaks_nothing(tmp_path):
    (tmp_path / "audio").mkdir()
    (tmp_path / "scenarios").mkdir()
    clip = tmp_path / "audio" / f"{CLIP}.example.wav"
    shutil.copyfile(REAL / "audio" / f"{CLIP}.example.wav", clip)
    label = tmp_path / "scenarios" / f"{CLIP}.json"

    for body in (None, "not json", "[]", '{"attribution": "x"}'):
        if body is not None:
            label.write_text(body, encoding="utf-8")
        page, _ = build_report_html(**_single(clip))
        assert "Audio credit." not in page


def test_a_credit_stays_inside_its_markdown_code_span(tmp_path):
    (tmp_path / "audio").mkdir()
    (tmp_path / "scenarios").mkdir()
    clip = tmp_path / "audio" / f"{CLIP}.example.wav"
    shutil.copyfile(REAL / "audio" / f"{CLIP}.example.wav", clip)
    (tmp_path / "scenarios" / f"{CLIP}.json").write_text(json.dumps(
        {"attribution": {"notice": "By someone` @team\n# not a heading"}}),
        encoding="utf-8")

    text, _ = build_report_md(**_single(clip))

    assert "Audio credit. `By someone' @team # not a heading`" in text


def test_the_stored_sample_report_is_credited():
    stored = REAL / "sample-report.html"
    if not stored.exists():
        pytest.skip("the source distribution leaves the sample report out")
    page = stored.read_text(encoding="utf-8")

    assert html.escape(_attribution()["notice"]) in page
    assert LICENCE_URL in page


def _clip_with_label(tmp_path, body):
    (tmp_path / "audio").mkdir()
    (tmp_path / "scenarios").mkdir()
    clip = tmp_path / "audio" / f"{CLIP}.example.wav"
    shutil.copyfile(REAL / "audio" / f"{CLIP}.example.wav", clip)
    (tmp_path / "scenarios" / f"{CLIP}.json").write_text(body, encoding="utf-8")
    return clip


def test_a_label_nested_too_deep_adds_no_credit_and_stops_nothing(tmp_path):
    clip = _clip_with_label(tmp_path, "[" * 100_000 + "]" * 100_000)

    page, _ = build_report_html(**_single(clip))

    assert "Audio credit." not in page


def test_half_a_character_in_the_notice_keeps_the_credit_and_the_report_writable(tmp_path):
    clip = _clip_with_label(
        tmp_path, '{"attribution": {"notice": "By someone \\ud800 else"}}')

    page, _ = build_report_html(**_single(clip))
    text, _ = build_report_md(**_single(clip))

    assert "Audio credit." in page
    assert "Audio credit." in text
    page.encode("utf-8")
    text.encode("utf-8")
