"""A replay scores the answers to its own frames, in its own recording."""

import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from hotato import cli
from hotato import contract as _contract
from hotato import replay as _replay
from hotato import variants as _variants

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_contract_replay import FAKE_AGENT, _write_stereo  # noqa: E402

SLOW_READER = "import sys; sys.stdin.buffer.read()"


@pytest.fixture(scope="module")
def pinned(tmp_path_factory):
    d = tmp_path_factory.mktemp("own")
    wav = _write_stereo(d / "incident.wav", [(2.0, 4.0)], [(0.3, 5.5)])
    out = d / "contracts"
    assert cli.main(["contract", "create", "--stereo", wav, "--id", "own-001", "--onset", "2.0",
                     "--expect", "yield", "--out", str(out)]) == 0
    return str(out)


def _agent(mode):
    return f"cmd:{sys.executable} {FAKE_AGENT} {mode}"


def _verify(capsys, pinned, mode, out):
    capsys.readouterr()
    rc = cli.main(["contract", "verify", pinned, "--replay", "--agent", _agent(mode),
                   "--replay-out", str(out), "--format", "json"])
    return rc, json.loads(capsys.readouterr().out)["results"][0]


# --- one answer for each frame -------------------------------------------------

def test_a_second_answer_does_not_stand_in_for_a_missing_one(pinned, tmp_path, capsys):
    assert _verify(capsys, pinned, "--fixed", tmp_path)[0] == 0
    rc, r = _verify(capsys, pinned, "--double", tmp_path)
    assert (rc, r["passed"], r["scorable"]) == (1, False, False)
    assert r["not_scorable_reason"] == ("replay failed: extra stdout bytes; answer each frame "
                                        "once and send logs to stderr")


def test_an_answer_that_is_there_before_the_frame_is_refused():
    agent = _replay._PipeAgent([sys.executable, "-c", SLOW_READER], {}, 5)
    try:
        agent._q.put(b"abcd")
        with pytest.raises(_replay.ReplayError, match="extra bytes"):
            agent.exchange(b"1111")
    finally:
        agent.close()


def test_the_end_of_the_output_is_not_taken_for_an_extra_answer():
    agent = _replay._PipeAgent([sys.executable, "-c", "import sys; sys.exit(4)"], {}, 5)
    try:
        agent._reader.join(timeout=5)
        with pytest.raises(_replay.ReplayError, match="the agent process"):
            agent.exchange(b"1111")
    finally:
        agent.close()


# --- the file itself -----------------------------------------------------------

def test_two_writers_of_one_path_do_not_share_a_temporary_file(tmp_path, monkeypatch):
    path = str(tmp_path / "answer.wav")
    ready, lock, replace, held = threading.Barrier(2, timeout=10), threading.Lock(), os.replace, {}

    def publish(src, dst):
        ready.wait()  # both recordings are written, neither is in place
        with lock:
            replace(src, dst)
            held[threading.get_ident()] = _replay.read_caller_channel(dst)["agent"]

    def write(reply):
        _replay._write_stereo(path, bytes(4), reply, 8000)
        return held[threading.get_ident()]

    monkeypatch.setattr(os, "replace", publish)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(write, [b"abcd", b"efgh"])) == [b"abcd", b"efgh"]
    assert os.listdir(tmp_path) == ["answer.wav"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_a_recording_has_the_usual_file_mode(tmp_path):
    (tmp_path / "plain").write_bytes(b"")
    _replay._write_stereo(str(tmp_path / "call.wav"), bytes(4), bytes(4), 8000)
    assert (tmp_path / "call.wav").stat().st_mode == (tmp_path / "plain").stat().st_mode


def test_a_write_that_fails_leaves_no_temporary_file(tmp_path, monkeypatch):
    def refuse(src, dst):
        raise PermissionError("in use")
    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(PermissionError):
        _replay._write_stereo(str(tmp_path / "call.wav"), bytes(4), bytes(4), 8000)
    assert os.listdir(tmp_path) == []


# --- another run in the same folder ---------------------------------------------

def _second_run(monkeypatch, mode):
    """After each replay, and before it is scored, another run with agent
    ``mode`` puts its files under the shared names."""
    real, shared = _replay.replay_call, []

    def both(audio, target, **kw):
        receipt = real(audio, target, **kw)
        folder = os.path.dirname(kw["out_wav"])
        this = kw["contract_id"].split("/")[-1] + "."
        for name in (n for n in shared if n.startswith(this)):
            real(audio, _replay.parse_target(_agent(mode)), **{**kw, "out_wav": os.path.join(folder, name)})
        return receipt
    monkeypatch.setattr(_replay, "replay_call", both)
    return shared


@pytest.mark.parametrize("mine, other, want", [("--buggy", "--fixed", 1), ("--fixed", "--buggy", 0)])
def test_each_run_is_judged_by_its_own_recording(pinned, tmp_path, capsys, monkeypatch, mine, other, want):
    _second_run(monkeypatch, other).append("own-001.wav")
    rc, r = _verify(capsys, pinned, mine, tmp_path)
    assert (rc, r["passed"], r["scorable"]) == (want, want == 0, True)
    assert os.listdir(tmp_path) == ["own-001.wav"]
    # What stands in the folder is a whole recording: this run's, which finished last.
    kept = _replay.read_caller_channel(str(tmp_path / "own-001.wav"))
    assert _replay._sha(kept["agent"]) == r["replay"]["agent_pcm_sha256"]
    assert os.path.basename(r["replay"]["recording"]) == "own-001.wav"


def test_a_scoring_error_leaves_the_recording_under_its_usual_name(pinned, tmp_path, monkeypatch):
    def stop(*args, **kw):
        raise ValueError("no")
    monkeypatch.setattr(_contract, "run_single", stop)
    with pytest.raises(ValueError, match="no"):
        _contract.verify_contracts(pinned, replay={
            "target": _replay.parse_target(_agent("--fixed")), "out_dir": str(tmp_path)})
    assert os.listdir(tmp_path) == ["own-001.wav"]


@pytest.mark.parametrize("variants", [False, True])
def test_a_recording_that_cannot_be_put_in_place(pinned, tmp_path, variants):
    """The usual name is a folder: the error names it, and no hidden file stays."""
    options = {"target": _replay.parse_target(_agent("--fixed")), "out_dir": str(tmp_path)}
    if variants:
        first = _variants.run_variants(pinned, options, 1)["variants"][0]["id"]
        folder = tmp_path / "variants" / "own-001"
        taken = folder / (first + ".input.wav")
        taken.unlink()
        (folder / (first + ".wav")).unlink()
    else:
        folder, taken = tmp_path, tmp_path / "own-001.wav"
    (taken / "inside").mkdir(parents=True)
    with pytest.raises(OSError) as caught:
        if variants:
            _variants.run_variants(pinned, options, 1)
        else:
            _contract.verify_contracts(pinned, replay=options)
    assert caught.value.filename == str(taken)
    assert sorted(os.listdir(folder)) == ([taken.name, first + ".wav"] if variants else [taken.name])


def test_each_run_of_variants_is_judged_by_its_own_recordings(pinned, tmp_path, monkeypatch):
    options = {"target": _replay.parse_target(_agent("--fixed")), "out_dir": str(tmp_path)}
    alone = _variants.run_variants(pinned, options, 2)
    assert alone["held"] == 2
    _second_run(monkeypatch, "--buggy").extend(
        r["id"] + end for r in alone["variants"] for end in (".wav", ".input.wav"))
    assert _variants.run_variants(pinned, options, 2) == alone
    folder = tmp_path / "variants" / "own-001"
    assert sorted(os.listdir(folder)) == sorted(
        r["id"] + end for r in alone["variants"] for end in (".wav", ".input.wav"))
    for r in alone["variants"]:
        kept = _replay.read_caller_channel(str(folder / (r["id"] + ".input.wav")))
        assert _replay._sha(kept["caller"]) == r["caller_sha256"]
