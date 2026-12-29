"""``hotato simulate`` is a registered command: it runs end to end through the CLI."""

import json

import pytest

from hotato import cli


def run(argv, capsys):
    rc = cli.main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_simulate_is_listed_and_not_retired(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help-all"])
    assert "simulate" in capsys.readouterr().out


def test_init_then_render_with_audio(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert run(["simulate", "--init", "d.json"], capsys)[0] == 0
    rc, out, _ = run(["simulate", "d.json", "--out", "o", "--audio", "--format", "json"], capsys)
    assert rc == 0
    payload = json.loads(out)
    assert payload["kind"] == "simulate" and payload["all_simulated"] is True
    assert (tmp_path / "o" / "caller.wav").stat().st_size > 1000
    assert (tmp_path / "o" / "conversation.json").exists()


def test_pack_list_and_matrix(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rc, text, _ = run(["simulate", "--list"], capsys)
    assert rc == 0
    assert "hotato judge assert --pack pii-leak --transcript transcript.json" in text
    assert "hotato assert run" not in text
    rc, out, _ = run(["simulate", "--list", "--format", "json"], capsys)
    assert rc == 0 and json.loads(out)["count"] >= 9
    run(["simulate", "--init", "d.json"], capsys)
    rc, out, _ = run(["simulate", "--matrix", "d.json", "--out", "m"], capsys)
    assert rc == 0 and "pass@1" in out


def test_seeded_replay_is_byte_identical(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run(["simulate", "--init", "d.json"], capsys)
    for d in ("a", "b"):
        assert run(["simulate", "d.json", "--seed", "3", "--out", d], capsys)[0] == 0
    assert (tmp_path / "a" / "transcript.json").read_bytes() == (tmp_path / "b" / "transcript.json").read_bytes()


def test_bad_input_exits_2(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert run(["simulate"], capsys)[0] == 2
    assert run(["simulate", "--audio", "--example"], capsys)[0] == 2  # --audio needs --out
    assert run(["simulate", "--example", "--chat", "http://example.com/x"], capsys)[0] == 2


def test_record_writes_the_run_to_the_store(tmp_path, capsys, monkeypatch):
    from hotato import store

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_STORE", str(tmp_path / "h.db"))
    run(["simulate", "--init", "d.json"], capsys)
    rc, out, _ = run(["simulate", "d.json", "--record", "--format", "json"], capsys)
    assert rc == 0 and json.loads(out)["store"]["run_id"] >= 1
    with store.open_store() as db:
        assert [r["kind"] for r in db.runs()] == ["simulate"]
        calls = db.calls()
        assert calls[0]["platform"] == "simulated"
        res = db.results()
        assert res[0]["kind"] == "simulate" and res[0]["ok"] in (1, True)
    # without --record nothing is written
    monkeypatch.setenv("HOTATO_STORE", str(tmp_path / "none.db"))
    run(["simulate", "d.json"], capsys)
    assert not (tmp_path / "none.db").exists()
