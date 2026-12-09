"""Generated suites validate; persona/mock output contracts; documentation ranges."""

import json

import pytest

from hotato import cli, llm


def _run(argv, capsys):
    rc = cli.main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_generate_then_validate_exits_zero(tmp_path, capsys):
    prompt = tmp_path / "p.txt"
    prompt.write_text("You are a booking agent. You can book appointments and cancel "
                      "appointments. Never give medical advice. Ask for the caller's name.")
    out = tmp_path / "gen"
    assert _run(["generate", "--from-prompt", str(prompt), "--out", str(out)], capsys)[0] == 0
    assert (out / "evaluators.json").exists() and (out / "prompt-tests.json").exists()
    for f in (out / "scenarios").iterdir():
        assert f.read_text().startswith('kind: "hotato.test-case"')
    rc, text, _ = _run(["scenario", "validate", str(out), "--format", "json"], capsys)
    assert rc == 0
    doc = json.loads(text)
    assert doc["ok"] and doc["results"]
    assert not any(r["path"].endswith(("evaluators.json", "prompt-tests.json"))
                   for r in doc["results"])
    assert _run(["scenario", "validate", str(out / "scenarios")], capsys)[0] == 0


def test_validate_still_rejects_a_bad_case(tmp_path, capsys):
    (tmp_path / "bad.yaml").write_text('kind: "hotato.test-case"\nname: "x"\n')
    assert _run(["scenario", "validate", str(tmp_path)], capsys)[0] == 2


@pytest.mark.parametrize("argv", [["persona"], ["persona", "build"], ["persona", "list"],
                                  ["mock"], ["mock", "init"], ["mock", "serve"],
                                  ["mock", "calls"]])
def test_help_ends_with_exit_codes(argv, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(argv + ["--help"])
    assert e.value.code == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert any(ln.startswith("Exit codes: 0 = done") for ln in lines)


def test_persona_build_mock_init_and_serve_json(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rc, text, _ = _run(["persona", "build", "calm-caller", "--format", "json"], capsys)
    assert rc == 0 and isinstance(json.loads(text), dict)
    rc, text, _ = _run(["mock", "init", "t.json", "--format", "json"], capsys)
    assert rc == 0 and json.loads(text)["path"] == "t.json"
    rc, text, _ = _run(["mock", "serve", "t.json", "--port", "0", "--duration", "0",
                        "--format", "json", "--log", "c.jsonl"], capsys)
    assert rc == 0
    first = json.loads(text.splitlines()[0])
    assert first["state"] == "listening" and first["host"] == "127.0.0.1"
    assert isinstance(first["port"], int) and first["log"] == "c.jsonl"


def test_load_groups_take_format(capsys):
    for fam in ("telephony", "caller"):
        with pytest.raises(SystemExit):
            cli.main(["load", fam, "--format", "json"])  # group parses it; subcommand missing
        assert "--format" not in capsys.readouterr().err


@pytest.mark.parametrize("url", [
    "http://192.0.2.5:11434", "http://198.51.100.7/v1", "http://203.0.113.9",
    "http://[2001:db8::1]:8080"])
def test_documentation_ranges_are_not_local(url):
    assert not llm.is_local_url(url)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:11434", "http://10.1.2.3", "http://172.16.0.4", "http://192.168.1.2",
    "http://169.254.1.1", "http://[::1]:80", "http://[fd00::1]", "http://localhost:1",
    "http://box.local"])
def test_local_ranges_stay_local(url):
    assert llm.is_local_url(url)
