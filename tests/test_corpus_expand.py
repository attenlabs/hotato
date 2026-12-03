"""corpus/expand/fetch_and_label.py: mining, cutting and labelling, offline.

Builds a tiny synthetic NXT fixture (two speakers' words.xml, a meetings.xml
channel map, two short synthetic headset WAVs) in a temp cache, then runs the
script's build, dry-run and verify paths against it. urllib is patched to
raise, so any network attempt fails the test. No AMI data is downloaded.
"""

from __future__ import annotations

import array
import hashlib
import importlib.util
import io
import json
import math
import os
import shutil
import subprocess
import sys
import urllib.request
import wave

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPT = os.path.join(_REPO, "corpus", "expand", "fetch_and_label.py")
_MEETING = "TS9999z"
_RATE = 16000
_DUR = 32.0

# The same three CC BY policy differences tests/test_corpus_real.py accepts.
_EXPECTED_POLICY_DIFFS = (
    "attestation.right_to_release_mit must be true",
    'license must be "MIT"',
    "source_type must be one of",
)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def fal():
    return _load("hotato_corpus_fetch_and_label", _SCRIPT)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(urllib.request, "urlopen", boom)


# --- fixture ------------------------------------------------------------------

def _words(spans):
    """[(start, end, text)] from (t0, t1, step, text) runs of 0.3 s words."""
    out = []
    for t0, t1, text in spans:
        t = t0
        while t + 0.3 <= t1 + 1e-9:
            out.append((round(t, 2), round(t + 0.3, 2), text))
            t += 0.4
    return out


# Speaker A holds the floor 1.0-21.0 s and again 26.0-31.0 s. Speaker B drops a
# backchannel at 8.0 s and takes the floor at 20.0 s (A stops at ~20.9 s).
_A_WORDS = _words([(1.0, 21.0, "talk"), (26.0, 31.0, "again")])
_B_WORDS = [(8.0, 8.4, "Mm-hmm")] + [
    (20.0 + 0.4 * i, 20.3 + 0.4 * i, w)
    for i, w in enumerate(["so", "I", "think", "we", "should", "go", "on"])
]


def _write_words(path, words):
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<nite:root xmlns:nite="http://nite.sourceforge.net/">']
    for i, (s, e, w) in enumerate(words):
        lines.append(f'<w nite:id="x.{i}" starttime="{s}" endtime="{e}">{w}</w>')
    lines.append('<w nite:id="x.p" starttime="1.0" endtime="1.1" punc="true">.</w>')
    lines.append("</nite:root>")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def _write_headset(path, words, freq):
    n = int(_DUR * _RATE)
    pcm = array.array("h", [0] * n)
    for s, e, _ in words:
        for i in range(int(s * _RATE), min(n, int(e * _RATE))):
            pcm[i] = int(8000 * math.sin(2 * math.pi * freq * i / _RATE))
    if sys.byteorder == "big":
        pcm.byteswap()
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_RATE)
        wf.writeframes(pcm.tobytes())


@pytest.fixture(scope="module")
def cache_template(tmp_path_factory):
    root = tmp_path_factory.mktemp("ami-cache")
    os.makedirs(root / "words")
    os.makedirs(root / "corpusResources")
    _write_words(root / "words" / f"{_MEETING}.A.words.xml", _A_WORDS)
    _write_words(root / "words" / f"{_MEETING}.B.words.xml", _B_WORDS)
    (root / "corpusResources" / "meetings.xml").write_text(
        '<?xml version="1.0"?>\n<meetings>\n'
        f'<meeting observation="{_MEETING}">\n'
        '<speaker nxt_agent="A" channel="0" global_name="FXX001"/>\n'
        '<speaker nxt_agent="B" channel="1" global_name="MXX002"/>\n'
        "</meeting>\n</meetings>\n", encoding="utf-8")
    _write_headset(str(root / f"{_MEETING}.Headset-0.wav"), _A_WORDS, 200.0)
    _write_headset(str(root / f"{_MEETING}.Headset-1.wav"), _B_WORDS, 330.0)
    return root


@pytest.fixture
def cache(cache_template, tmp_path):
    dest = tmp_path / "cache"
    shutil.copytree(cache_template, dest)
    return str(dest)


def _sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


# --- build --------------------------------------------------------------------

def test_build_mines_cuts_and_labels(fal, cache, tmp_path):
    out = str(tmp_path / "out")
    lock = str(tmp_path / "sources.lock.json")
    manifest = fal.build([_MEETING], cache, out, 10, lock_path=lock)

    assert manifest["counts"] == {"should_yield": 1, "should_not_yield": 1, "total": 2}
    ids = sorted(c["id"] for c in manifest["clips"])
    assert ids == ["amix-ts9999z-bc-0000800", "amix-ts9999z-take-0002000"]
    assert manifest["review"] == "unreviewed"
    assert manifest["builder"] == "corpus/expand/fetch_and_label.py"
    for c in manifest["clips"]:
        wav = os.path.join(out, c["audio"])
        assert c["sha256"] == _sha(wav)
        with wave.open(wav, "rb") as wf:
            assert (wf.getnchannels(), wf.getframerate()) == (2, 16000)
    # unpinned sources are reported honestly, and the lock is NOT written
    assert all(s["pinned_by"].startswith("none") for s in manifest["sources"])
    assert not os.path.exists(lock)

    take = json.load(open(os.path.join(out, "scenarios", "amix-ts9999z-take-0002000.json")))
    assert take["category"] == "should_yield"
    assert take["caller_onset_sec"] == 3.0
    assert take["expected"]["yield"] is True
    bc = json.load(open(os.path.join(out, "scenarios", "amix-ts9999z-bc-0000800.json")))
    assert bc["category"] == "should_not_yield"
    assert bc["expected"]["max_time_to_yield_sec"] is None
    for label in (take, bc):
        assert label["label_source"] == "ami-word-alignments, auto-mined"
        assert label["review"] == "unreviewed"
        assert "unreviewed" in label["tags"] and "auto-mined" in label["tags"]
        assert label["license"] == "CC-BY-4.0"
        assert "CC BY 4.0" in label["attribution"]["notice"]
        assert label["attribution"]["dataset"] == "AMI Meeting Corpus"
        assert "unreviewed" in label["attestation"]["contributor"]
        assert label["provenance"]["mining"]["kind"] in ("floor-take", "backchannel")

    attribution = open(os.path.join(out, "ATTRIBUTION.md"), encoding="utf-8").read()
    assert "CC BY 4.0" in attribution and "AMI Meeting Corpus" in attribution
    assert "Changes made" in attribution and "unreviewed" in attribution


def test_labels_have_the_corpus_real_shape(fal, cache, tmp_path):
    out = str(tmp_path / "out")
    fal.build([_MEETING], cache, out, 10, lock_path=str(tmp_path / "l.json"))
    real_dir = os.path.join(_REPO, "corpus", "real", "scenarios")
    real = json.load(open(os.path.join(real_dir, sorted(os.listdir(real_dir))[0])))
    for name in os.listdir(os.path.join(out, "scenarios")):
        label = json.load(open(os.path.join(out, "scenarios", name)))
        assert set(real) <= set(label), set(real) - set(label)


def test_labels_validate_like_corpus_real(fal, cache, tmp_path):
    """corpus/validate.py reports only the three CC BY policy differences that
    the committed corpus/real labels carry, and nothing else."""
    out = str(tmp_path / "out")
    manifest = fal.build([_MEETING], cache, out, 10, lock_path=str(tmp_path / "l.json"))
    val = _load("hotato_corpus_validate_expand", os.path.join(_REPO, "corpus", "validate.py"))
    for c in manifest["clips"]:
        report = val.validate(os.path.join(out, c["label"]), os.path.join(out, c["audio"]))
        unexpected = [e for e in report.errors
                      if not any(e.startswith(p) for p in _EXPECTED_POLICY_DIFFS)]
        assert not unexpected, unexpected
        assert len(report.errors) == len(_EXPECTED_POLICY_DIFFS)


def test_benchmark_reads_the_output(fal, cache, tmp_path):
    out = str(tmp_path / "out")
    fal.build([_MEETING], cache, out, 10, lock_path=str(tmp_path / "l.json"))
    from hotato.benchmark import load_set_from_dirs

    fs = load_set_from_dirs("ami-expanded", os.path.join(out, "scenarios"),
                            os.path.join(out, "audio"), kind="byo")
    assert len(fs.fixtures) == 2


def test_max_per_meeting_keeps_both_categories(fal, cache, tmp_path):
    out = str(tmp_path / "out")
    m = fal.build([_MEETING], cache, out, 1, lock_path=str(tmp_path / "l.json"))
    assert m["counts"]["total"] == 1
    m2 = fal.build([_MEETING], cache, out, 2, lock_path=str(tmp_path / "l.json"))
    assert m2["counts"]["should_yield"] == 1 and m2["counts"]["should_not_yield"] == 1


def test_update_lock_records_then_mismatch_is_refused(fal, cache, tmp_path):
    out = str(tmp_path / "out")
    lock = str(tmp_path / "sources.lock.json")
    fal.build([_MEETING], cache, out, 10, lock_path=lock, update_lock=True)
    entries = json.load(open(lock))["sources"]
    h0 = f"{_MEETING}.Headset-0.wav"
    assert entries[h0]["sha256"] == _sha(os.path.join(cache, h0))

    # a cached source that no longer matches its lock entry is refused
    with open(os.path.join(cache, h0), "ab") as fh:
        fh.write(b"\0\0")
    with pytest.raises(fal.SourceMismatch):
        fal.build([_MEETING], cache, out, 10, lock_path=lock)
    assert fal.verify(cache, lock, stream=io.StringIO()) == 1
    assert fal.main(["--verify", "--cache", cache, "--lock", lock]) == 1
    assert fal.main(["--meetings", _MEETING, "--cache", cache, "--lock", lock,
                     "--out", out]) == 1


def test_lock_mismatch_refuses_a_download_and_keeps_nothing(fal, tmp_path, monkeypatch):
    lock = str(tmp_path / "lock.json")
    fal.write_lock(lock, {"x.wav": {"url": "u", "sha256": "0" * 64, "bytes": 3}})

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: Resp(b"abc"))
    f = fal.Fetcher(str(tmp_path / "c"), {}, lock)
    with pytest.raises(fal.SourceMismatch):
        f.fetch("x.wav", "https://example.invalid/x.wav")
    assert os.listdir(tmp_path / "c") == []


def test_verify_passes_on_a_matching_lock(fal, cache, tmp_path):
    lock = str(tmp_path / "lock.json")
    h0 = f"{_MEETING}.Headset-0.wav"
    fal.write_lock(lock, {h0: {"url": "u", "sha256": _sha(os.path.join(cache, h0)),
                               "bytes": 1}})
    buf = io.StringIO()
    assert fal.verify(cache, lock, stream=buf) == 0
    assert f"ok        {h0}" in buf.getvalue()


def test_dry_run_lists_without_fetching_or_writing(fal, cache, tmp_path):
    before = sorted(os.listdir(cache))
    buf = io.StringIO()
    assert fal.dry_run([_MEETING], cache, 10, lock_path=str(tmp_path / "l.json"),
                       stream=buf) == 0
    text = buf.getvalue()
    assert "amix-ts9999z-take-0002000" in text and "amix-ts9999z-bc-0000800" in text
    assert f"{_MEETING}.Headset-0.wav: cached" in text
    assert sorted(os.listdir(cache)) == before


def test_dry_run_on_an_empty_cache_names_the_downloads(fal, tmp_path):
    empty = str(tmp_path / "empty")
    buf = io.StringIO()
    assert fal.dry_run(["ES2003a"], empty, 5, lock_path=str(tmp_path / "l.json"),
                       stream=buf) == 0
    text = buf.getvalue()
    assert "ami_public_manual_1.6.2.zip" in text and "would fetch" in text
    assert not os.path.exists(empty)


def test_icsi_is_refused_until_wired(fal, capsys):
    assert fal.main(["--dataset", "icsi"]) == 2
    assert "not yet wired" in capsys.readouterr().err


def test_default_cache_is_outside_the_repo(fal, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert fal.default_cache() == str(tmp_path / "xdg" / "hotato" / "corpus" / "ami")
    monkeypatch.delenv("XDG_CACHE_HOME")
    assert not fal.default_cache().startswith(_REPO + os.sep)


def test_refuses_a_foreign_nonempty_out_dir(fal, cache, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("x")
    with pytest.raises(SystemExit):
        fal.build([_MEETING], cache, str(out), 10, lock_path=str(tmp_path / "l.json"))
    assert (out / "keep.txt").exists()


# --- repo hygiene ---------------------------------------------------------------

def _git(*args):
    return subprocess.run(["git", "-C", _REPO, *args], capture_output=True, text=True)


def _in_git_checkout():
    try:
        return _git("rev-parse", "--is-inside-work-tree").stdout.strip() == "true"
    except OSError:
        return False


@pytest.mark.skipif(not _in_git_checkout(), reason="not a git checkout (e.g. an sdist)")
def test_build_output_is_gitignored_and_no_wav_is_tracked():
    r = _git("check-ignore", "-q", "corpus/expand/build/audio/x.example.wav")
    assert r.returncode == 0, "corpus/expand/build/ must be gitignored"
    tracked = _git("ls-files", "corpus/expand").stdout.split()
    assert not [p for p in tracked if p.endswith(".wav")]
