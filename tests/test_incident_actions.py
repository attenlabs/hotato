"""The one rule for which moments of a call can become a yield/hold test."""

import json
import math
import os
import re
import shlex
import shutil
from html.parser import HTMLParser
from importlib import resources

import pytest

from hotato import cli, retire
from hotato import incident_actions as rule
from hotato._advice import quote_path
from hotato._engine.audio import write_wav

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VECTORS = os.path.join(ROOT, "spec", "incident_actions_vectors.json")
FD01 = "fd-01-missed-interruption"
FD02 = "fd-02-backchannel-yielded"


def _demo(name):
    return str(resources.files("hotato").joinpath(
        "data", "demo", "failing", "audio", name + ".example.wav"))


def _check(path, capsys, *extra):
    assert cli._dispatch(["check", str(path), *extra]) in (0, 1)
    return capsys.readouterr().out


def _no_bundles(out_dir="contracts"):
    return not os.path.isdir(out_dir) or not [
        n for n in os.listdir(out_dir) if n.endswith(".hotato")]


@pytest.fixture()
def fd02(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "fd02.wav"
    shutil.copy(_demo(FD02), src)
    out = _check(src, capsys)
    return src, re.search(r"(apx-[0-9a-f]{12})", out).group(1)


@pytest.fixture()
def slow_stop(tmp_path, monkeypatch, capsys):
    """The caller says one word at 2.0 s, the agent stops 0.9 s later and never
    answers: row 1 is dead air, row 2 a barge-in."""
    monkeypatch.chdir(tmp_path)
    src, rate = tmp_path / "slow.wav", 16000

    def tone(hz, start, end):
        return [0.3 * math.sin(2 * math.pi * hz * i / rate)
                if start <= i / rate < end else 0.0 for i in range(9 * rate)]

    write_wav(str(src), rate, [tone(300, 2.0, 2.45), tone(180, 0.2, 2.9)])
    out = _check(src, capsys)
    return src, re.search(r"(apx-[0-9a-f]{12})", out).group(1)


def _retired_re():
    names = ["analyze", "start", "investigate", "fixture promote",
             "fixture create", "sweep", "capture", "pull", "regression"]
    return re.compile(r"\bhotato (?:" + "|".join(map(re.escape, names)) + r")\b(?!:)")


# --- the rule ---------------------------------------------------------------

def test_dead_air_row_has_no_pin_action_and_refusal_text():
    inc = rule.normalize({"kind_key": "dead-air", "t_sec": 2.15,
                          "measurements": {"gap_sec": 5.81}})
    assert rule.eligible_actions(inc) == {}
    with pytest.raises(rule.ActionRefused) as exc:
        rule.check_action(inc, "pin", None, ["apx-c2c535b1337c#2"])
    assert exc.value.message == (
        "This is a DEAD AIR moment (5.81 s of silence from 2.15 s). A yield/hold "
        "test measures what the agent does when the caller cuts in, so pinning "
        "it would test a different moment and could pass. Pin a BARGE-IN or "
        "TALK-OVER row instead (apx-c2c535b1337c#2), or fix the dead air and "
        "run hotato check again.")
    assert rule.not_pinnable_line(inc) == "not pinnable: dead air (silence timing)"


def test_rederived_moment_must_match_kind_and_time():
    sel = rule.normalize({"kind_key": "barge-in", "t_sec": 2.0})
    rule.check_rederived(sel, rule.normalize({"kind_key": "barge-in", "t_sec": 2.019}))
    for bad in (rule.normalize({"kind_key": "barge-in", "t_sec": 2.05}),
                rule.normalize({"kind_key": "dead-air", "t_sec": 2.0}), None):
        with pytest.raises(rule.ActionRefused):
            rule.check_rederived(sel, bad)


def test_command_for_binds_the_exact_row():
    inc = rule.normalize({"kind_key": "talk-over", "t_sec": 4.0})
    assert rule.command_for(inc, "pin", ref="calls.json#2") == (
        f"hotato pin --promote {quote_path('calls.json#2')} --expect yield")
    with pytest.raises(rule.ActionRefused):
        rule.command_for(rule.normalize({"kind_key": "dead-air", "t_sec": 1}),
                         "pin", ref="calls.json#1")


def test_python_rule_matches_the_shared_vectors():
    doc = json.load(open(VECTORS, encoding="utf-8"))
    assert doc["refusal_template"] == rule._TEMPLATE
    for case in doc["cases"]:
        inc = rule.normalize(case["incident"], **{
            k: v for k, v in case["incident"].items()
            if k in ("two_channel", "verdict_eligible")})
        assert rule.eligible_actions_json(inc) == case["eligible_actions"], case["name"]
        if case["refusal"] is None:
            assert rule.check_action(inc, "pin", None, case["alternatives"]) == "yield"
        else:
            with pytest.raises(rule.ActionRefused) as exc:
                rule.check_action(inc, "pin", None, case["alternatives"])
            assert exc.value.message == case["refusal"]["message"], case["name"]


# --- the CLI paths ----------------------------------------------------------

def test_dead_air_promote_refused(slow_stop, capsys):
    cli._dispatch(["check", str(slow_stop[0]), "--rank", "--all"])
    capsys.readouterr()
    state = ".hotato/investigate-state.json"
    doc = json.load(open(state))
    n = next(i for i, c in enumerate(doc["candidates"], 1)
             if c["kind"] == "long_response_gap")
    assert cli._dispatch(["pin", "--promote", f"{state}#{n}",
                          "--expect", "yield", "--out", "p1"]) == 2
    err = capsys.readouterr().err
    assert "DEAD AIR moment" in err and f"{state}#" in err
    assert _no_bundles("p1")


def test_dead_air_onset_refused(fd02, capsys):
    assert cli._dispatch(["pin", "--stereo", str(fd02[0]), "--onset", "2.15",
                          "--expect", "yield", "--id", "deadair",
                          "--out", "p2"]) == 2
    assert "DEAD AIR moment" in capsys.readouterr().err
    assert _no_bundles("p2")


def test_onset_on_the_barge_in_still_pins(fd02, capsys):
    assert cli._dispatch(["pin", "--stereo", str(fd02[0]), "--onset", "2.0",
                          "--expect", "yield", "--id", "bi", "--out", "p3",
                          "--format", "json"]) == 0
    m = json.loads(capsys.readouterr().out)["contract"]["measurement"]
    assert m["passed"] is True
    assert m["seconds_to_yield"] == pytest.approx(0.19, abs=0.02)
    assert os.path.isdir("p3/bi.hotato")


def test_eligible_overlap_barge_in_row_pins_red(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "fd01.wav"
    shutil.copy(_demo(FD01), src)
    apx = re.search(r"(apx-[0-9a-f]{12})", _check(src, capsys)).group(1)
    assert cli._dispatch(["pin", f"{apx}#1", "--format", "json"]) == 0
    m = json.loads(capsys.readouterr().out)["contract"]["measurement"]
    assert m["passed"] is False
    assert m["talk_over_sec"] == pytest.approx(2.50, abs=0.01)


def test_a_slow_stop_within_the_limits_stays_green(slow_stop, capsys):
    assert cli._dispatch(["pin", f"{slow_stop[1]}#2", "--format", "json"]) == 0
    m = json.loads(capsys.readouterr().out)["contract"]["measurement"]
    assert m["passed"] is True
    assert m["seconds_to_yield"] == pytest.approx(0.9, abs=0.03)


def test_talk_over_row_agent_start_during_caller_default_yield(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "talk.wav"
    shutil.copy(os.path.join(ROOT, "examples", "autopsy", "audio",
                             "autopsy-03-talk-over.example.wav"), src)
    apx = re.search(r"(apx-[0-9a-f]{12})", _check(src, capsys)).group(1)
    assert cli._dispatch(["pin", apx, "--format", "json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["pin"]["scan_kind"] == "agent_start_during_caller"
    assert res["pin"]["expect"] == "yield"


def test_bare_apx_ref_skips_dead_air_and_names_eligible_rows(slow_stop, capsys):
    _, apx = slow_stop
    assert cli._dispatch(["pin", apx]) == 2
    err = capsys.readouterr().err
    assert "DEAD AIR" not in err and f"{apx}#2" in err
    assert _no_bundles()


def test_rank_output_has_no_pin_command_for_dead_air(slow_stop, capsys):
    out = _check(slow_stop[0], capsys, "--rank", "--all")
    assert "not pinnable: dead air (silence timing)" in out
    assert set(re.findall(r"""hotato pin --promote ['"][^'"]*#(\d+)['"]""", out)) == {"2"}


def test_check_json_incidents_carry_eligible_actions(slow_stop, capsys):
    assert cli._dispatch(["check", str(slow_stop[0]), "--format", "json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    by_kind = {i["kind_key"]: i for i in doc["incidents"]}
    assert by_kind["dead-air"]["eligible_actions"] == {}
    assert "pin" in by_kind["barge-in"]["eligible_actions"]


def test_selected_incident_preserved(slow_stop, capsys):
    _, apx = slow_stop
    inc = json.load(open(f"hotato-output/autopsy-{apx}.json"))["incidents"][1]
    assert cli._dispatch(["pin", f"{apx}#2", "--format", "json"]) == 0
    pin = json.loads(capsys.readouterr().out)["pin"]
    assert (pin["ref"], pin["incident_kind"], pin["scan_kind"], pin["t_sec"]) == (
        f"{apx}#2", inc["kind"], inc["scan_kind"], inc["t_sec"])


def test_no_retired_command_in_any_output(fd02, capsys):
    src, _ = fd02
    pat = _retired_re()
    for extra in (("--rank", "--all"), ()):
        out = _check(src, capsys, *extra)
        assert not pat.findall(out), (extra, pat.findall(out))
    for argv in (["pin", "--stereo", str(src), "--onset", "2.15",
                  "--expect", "yield", "--id", "px", "--out", "px"],):
        cli._dispatch(argv)
        cap = capsys.readouterr()
        assert not pat.findall(cap.out + cap.err), argv


# --- the scan demo page -------------------------------------------------------

class _Cmds(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards, self._card = [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "section" and "moment" in (a.get("class") or "").split():
            self._card = {"cmds": [], "text": ""}
            self.cards.append(self._card)
        if a.get("data-cmd") and self._card is not None:
            self._card["cmds"].append(a["data-cmd"])

    def handle_data(self, data):
        if self._card is not None:
            self._card["text"] += data


def test_scan_demo_html_has_only_existing_commands_for_eligible_rows(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["scan", "--from", "vapi", "--demo", "--no-open"]) == 0
    capsys.readouterr()
    html = open("hotato-sweep-demo.html", encoding="utf-8").read()
    assert not _retired_re().findall(html)
    assert "fixture promote" not in html and "investigate" not in html
    doc = json.load(open("hotato-sweep-demo.json"))  # the file the page names
    p = _Cmds()
    p.feed(html)
    assert len(p.cards) == len(doc["candidates"])
    parser = cli.build_parser()
    for n, card in enumerate(p.cards, 1):
        eligible = bool(rule.eligible_actions(rule.normalize(doc["candidates"][n - 1])))
        if eligible:
            assert len(card["cmds"]) == 2
            for cmd in card["cmds"]:
                assert quote_path(f"hotato-sweep-demo.json#{n}") in cmd
                argv = shlex.split(cmd)[1:]
                parser.parse_args(retire.fold(parser, argv) or argv)
        else:
            assert card["cmds"] == [] and "not pinnable" in card["text"]
    for i, c in enumerate(doc["candidates"], 1):
        if not rule.eligible_actions(rule.normalize(c)):
            assert cli._dispatch(["pin", "--promote", f"hotato-sweep-demo.json#{i}",
                                  "--expect", "yield", "--out", "never"]) == 2
            capsys.readouterr()
    assert _no_bundles("never")
