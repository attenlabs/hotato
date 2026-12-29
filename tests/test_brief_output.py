"""`--brief` on check, pin and prove, and the `demo` replay target: the short
loop the README hero records is what a user gets, every line fits 80
columns, and the stand-in shorthand behaves like the cmd: form."""
import re

import pytest

from hotato import cli, evidence_mode, prove
from hotato.demo_agent import demo_replay_target
from hotato.replay import parse_target

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent


def _run(capsys, argv):
    rc = cli.main(argv)
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def test_brief_loop_red_then_green(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    monkeypatch.chdir(tmp_path)
    rc, out, err = _run(capsys, ["check", "--demo", "--brief"])
    assert rc == 0
    assert err == ""  # the bundled-file notice stays out of the brief view
    lines = out.replace("\\", "/").splitlines()  # paths print natively; compare in POSIX form
    assert lines[0].startswith("[CRITICAL] Did not stop when interrupted  t=2.00s  overlap=2.48s")
    assert lines[1] == "  first setting to check (vapi): lower stopSpeakingPlan.voiceSeconds to 0.1 s"
    assert lines[2] == '  only if the caller was interrupting, not saying "mm-hm" (listen at 2.00 s)'
    assert lines[3].startswith("report: hotato-output/local/listen-apx-")
    apx = re.fullmatch(r"pin: (apx-[0-9a-f]{12})", lines[4]).group(1)
    assert len(lines) == 5

    rc, out, _ = _run(capsys, ["pin", apx, "--brief"])
    assert rc == 0
    assert out.strip().replace("\\", "/") == ("pinned: contracts/pin-6b6440627a76-1-barge-in.hotato"
                           "  (expect yield, fails now)")

    rc, out, _ = _run(capsys, ["prove", "--contracts", "contracts", "--brief"])
    assert rc == 1
    assert out.startswith("FAIL  0 of 1 within limits  (stored clip re-scored; agent not run)")

    rc, out, _ = _run(capsys, ["prove", "--contracts", "contracts", "--brief",
                               "--replay-agent", "demo"])
    assert rc == 0
    assert out == f"PASS  1 of 1: {evidence_mode.LINE[evidence_mode.DEMO]}\n"

    rc, out, _ = _run(capsys, ["prove", "--contracts", "contracts", "--brief",
                               "--replay-agent", "demo:buggy"])
    assert rc == 1 and out == (f"FAIL  0 of 1: {evidence_mode.LINE[evidence_mode.DEMO]}\n"
                               "  Pinned call: agent did not yield; talk-over 2.50s\n")



def test_brief_lines_fit_80_columns(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _, out, _ = _run(capsys, ["check", "--demo", "--brief"])
    _, pin_out, _ = _run(capsys, ["pin", "apx-6b6440627a76", "--brief"])
    _, prove_out, _ = _run(capsys, ["prove", "--contracts", "contracts", "--brief"])
    for line in (out + pin_out + prove_out).splitlines():
        assert len(line) <= 80, line


@pytest.mark.parametrize("verdict, extra, said", [
    ("fail", {"failed_because": "agent stopped, then talked again"}, "agent stopped, then talked again"),
    ("fail", {"replay_issue": "not scorable", "failed_because": "other"}, "other. not scorable"),
    ("fail", {"measurement": {"did_yield": False, "talk_over_sec": 2.5}},
     "Pinned call: agent did not yield; talk-over 2.50s"),
    ("fail", {}, None),
    ("pass", {"measurement": {"did_yield": True, "seconds_to_yield": 0.06,
                              "talk_over_sec": 0.06}}, None),
])
@pytest.mark.parametrize("mode", [evidence_mode.REPLAY, evidence_mode.FROZEN])
def test_brief_gives_the_reason_of_a_failed_lane_only(verdict, extra, said, mode):
    entry = {"lane": "contracts", "verdict": verdict, "mode": mode,
             "counts": {"contracts": 1, "passed": int(verdict == "pass")}, **extra}
    out = prove.render_brief({"overall": verdict, "lanes": [entry]})
    assert out.splitlines()[1:] == ([f"  {said}"] if said else [])


def test_brief_names_the_first_failed_variant_in_80_columns(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    monkeypatch.chdir(tmp_path)
    _run(capsys, ["check", "--demo"])
    _run(capsys, ["pin", "apx-6b6440627a76"])
    args = ["prove", "--contracts", "contracts", "--replay-agent", "demo:buggy",
            "--variants", "2", "--variants-seed", "1"]
    rc, full, _ = _run(capsys, args)
    first = next(ln.strip() for ln in full.splitlines() if ln.startswith("  failed "))
    assert rc == 1
    rc, brief, _ = _run(capsys, [*args, "--brief"])
    assert rc == 1 and f"{first} (and 1 more)" in " ".join(brief.split())
    assert "Pinned call: agent did not yield" in brief
    assert all(len(ln) <= 80 for ln in brief.splitlines()), brief


def test_a_long_reason_is_wrapped():
    why = ("agent stopped, then talked over the caller again for 2.50s (limit 0.815s) "
           "(2 of 3 contracts; the longest is given)")
    out = prove.render_brief({"overall": "fail", "lanes": [{
        "lane": "contracts", "verdict": "fail", "mode": evidence_mode.REPLAY,
        "counts": {"contracts": 3, "passed": 1}, "failed_because": why}]})
    assert all(len(ln) <= 80 for ln in out.splitlines()) and why in " ".join(out.split())


def test_brief_leaves_json_unchanged(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _, full, _ = _run(capsys, ["check", "--demo", "--format", "json"])
    _, brief, _ = _run(capsys, ["check", "--demo", "--format", "json", "--brief"])
    assert full == brief


@pytest.mark.parametrize("spec,mode", [("demo", "--fixed"), ("demo:fixed", "--fixed"),
                                       ("demo:buggy", "--buggy")])
def test_demo_target_is_the_stand_in(spec, mode):
    assert parse_target(spec) == parse_target(demo_replay_target(mode))


def test_hero_tape_records_the_brief_loop():
    tape = (ROOT / "docs/media/src/hero.tape").read_text(encoding="utf-8")
    typed = re.findall(r"^Type `(hotato [^`]*)`", tape, flags=re.M)
    assert typed == [
        "hotato check --demo --brief",
        "hotato pin apx-6b6440627a76 --brief",
        "hotato prove --contracts contracts --brief",
        "hotato prove --contracts contracts --brief --replay-agent demo",
    ]
    for cmd in typed:  # bare commands: no pipes, filters or continuation lines
        assert not re.search(r"[|\\>]", cmd), cmd


def test_readme_shows_brief_output_and_guide_shows_full_output():
    for name in ('README.md', 'README.pypi.md', 'llms-full.txt'):
        assert ('[CRITICAL] Did not stop when interrupted  t=2.00s  overlap=2.48s\n'
                '  first setting to check (vapi):') in (ROOT / name).read_text(encoding="utf-8")
    guide = (ROOT / 'docs/GETTING-STARTED.md').read_text()
    assert 'first setting to check (vapi)' in guide and 'threshold is too high' not in guide
    assert 'proof: .hotato/proofs/proof/proof.json' in guide
