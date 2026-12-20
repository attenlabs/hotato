"""The share file (``check --handoff``) carries no audio; the views that do are
labelled; ``--no-audio`` works with ``--out``; MCP's default output is audio-free."""

from __future__ import annotations

import json
import os
import re
import shutil

import pytest

import hotato
from hotato import audio_scan, cli, mcp_server
from hotato import handoff as handoff_mod

SRC = os.path.dirname(os.path.abspath(hotato.__file__))
DEMO = os.path.join(SRC, "data", "demo", "failing", "audio",
                    "fd-01-missed-interruption.example.wav")
EXAMPLES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "examples", "autopsy", "audio")
DEAD_AIR = os.path.join(EXAMPLES, "autopsy-02-latency-dead-air.example.wav")


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_NO_BROWSER", "1")
    return tmp_path


def _run(argv, capsys):
    code = cli._dispatch(argv)
    out = capsys.readouterr()
    return code, out.out, out.err


def _count(path, needle):
    with open(path, "rb") as fh:
        return fh.read().count(needle)


def _handoff_files(work):
    d = work / "hotato-output"
    return sorted(d.glob("handoff-apx-*.html")), sorted(d.glob("handoff-apx-*.json"))


def test_default_check_report_embeds_audio_only_in_local_view(work, capsys):
    assert cli._dispatch(["check", DEMO]) == 0
    capsys.readouterr()
    local = list((work / "hotato-output" / "local").glob("listen-apx-*.html"))
    assert len(local) == 1
    assert _count(local[0], b"data:audio") == 1
    page = local[0].read_text(encoding="utf-8")
    assert "contains audio" in page.lower() and "not for sharing" in page.lower()
    assert cli._dispatch(["check", DEMO, "--handoff"]) == 0
    capsys.readouterr()
    htmls, jsons = _handoff_files(work)
    assert len(htmls) == len(jsons) == 1
    for p in (htmls[0], jsons[0]):
        assert _count(p, b"data:audio") == 0


def test_handoff_export_contains_no_embedded_audio(work, capsys):
    code, out, _ = _run(["check", DEMO, "--handoff"], capsys)
    assert code == 0
    htmls, jsons = _handoff_files(work)
    assert len(htmls) == 1 and len(jsons) == 1
    assert "contains-audio" not in htmls[0].name and "contains-audio" not in jsons[0].name
    for p in (htmls[0], jsons[0]):
        data = p.read_bytes()
        assert b"data:audio" not in data
        assert b"<audio" not in data.lower()
        assert b"UklGR" not in data
        assert not re.search(rb"[A-Za-z0-9+/=]{2000,}", data)
        assert audio_scan.scan_bytes(data) == []
    assert str(htmls[0]).replace(str(work) + os.sep, "") in out
    assert "handoff json" in out


def test_handoff_export_refuses_audio_on_scan_hit(work, capsys):
    def bad(doc):
        return ('<html><body><audio src="data:audio/wav;base64,'
                + "A" * 40 + '"></audio></body></html>')
    result, _html = __import__("hotato.autopsy", fromlist=["x"]).run_autopsy(DEMO)
    with pytest.raises(handoff_mod.AudioInHandoff):
        handoff_mod.write_handoff(result, DEMO, out_dir=str(work / "o"),
                                  write_text=cli._atomic_write_text, renderer=bad)
    assert list((work / "o").glob("*")) == []


def test_handoff_refusal_exits_2(work, capsys, monkeypatch):
    monkeypatch.setattr(handoff_mod, "render_handoff_html",
                        lambda doc: "<audio></audio>")
    monkeypatch.setattr(handoff_mod.write_handoff, "__kwdefaults__",
                        {**handoff_mod.write_handoff.__kwdefaults__,
                         "renderer": lambda doc: "<audio></audio>"})
    assert cli.main(["check", DEMO, "--handoff"]) == 2
    err = capsys.readouterr().err
    assert "refusing to write an audio-bearing handoff" in err
    assert _handoff_files(work) == ([], [])


@pytest.mark.parametrize("flag", ["--include-audio", "--embed-audio"])
def test_include_audio_is_labelled(work, capsys, flag):
    code, out, err = _run(["check", DEMO, flag], capsys)
    assert code == 0
    files = list((work / "hotato-output").glob("*contains-audio*.html"))
    assert len(files) == 1
    page = files[0].read_bytes()
    assert b"Contains a recording of the call. Do not forward." in page
    assert b'<meta name="hotato-contains-audio" content="true">' in page
    assert audio_scan.scan_bytes(page)  # the no-audio scan reports hits
    assert audio_scan.labelled_as_audio(str(files[0]))
    assert ("deprecated" in err) == (flag == "--embed-audio")
    if flag == "--embed-audio":
        assert err.count("deprecated") == 1


def test_include_audio_out_name_says_contains_audio(work, capsys):
    code, out, err = _run(["check", DEMO, "--out", "ticket.html", "--include-audio"], capsys)
    assert code == 0
    assert not (work / "ticket.html").exists()
    assert audio_scan.labelled_as_audio(str(work / "ticket-contains-audio.html"))


def test_no_audio_accepted_with_out(work, capsys):
    code, out, err = _run(["check", DEMO, "--no-audio", "--out", "r.html"], capsys)
    assert code == 0, err
    assert "unrecognized" not in err
    assert _count(work / "r.html", b"data:audio") == 0


def test_no_audio_with_out_and_embed_audio_precedence(work, capsys):
    # --no-audio wins over --embed-audio on every route of --out
    for extra in ([], ["--score-yield"]):
        code, _, err = _run(["check", DEMO, "--out", "p.html", "--embed-audio",
                             "--no-audio"] + extra, capsys)
        assert code in (0, 1), err
        assert "unrecognized" not in err
        assert _count(work / "p.html", b"data:audio") == 0
    # the legacy report path is still reachable and still embeds without --no-audio
    code, _, _ = _run(["check", DEMO, "--out", "s.html", "--score-yield",
                       "--embed-audio"], capsys)
    assert _count(work / "s.html", b"data:audio") >= 1


def _title(path):
    return re.search(r"<title>(.*?)</title>", path.read_text(encoding="utf-8")).group(1)


def test_check_out_is_same_report_with_and_without_fail_on(work, capsys):
    c1, _, _ = _run(["check", DEMO, "--out", "a.html"], capsys)
    c2, _, _ = _run(["check", DEMO, "--out", "b.html", "--fail-on", "critical"], capsys)
    assert (work / "a.html").read_bytes() == (work / "b.html").read_bytes()
    assert _title(work / "a.html") == _title(work / "b.html")
    assert "hotato report, " not in _title(work / "a.html")
    assert (c1, c2) == (0, 1)  # exit code from --fail-on only


def test_score_yield_keeps_the_old_scored_report(work, capsys):
    code, _, err = _run(["check", DEMO, "--out", "y.html", "--score-yield"], capsys)
    assert code == 1
    assert "hotato report" in _title(work / "y.html")


def test_handoff_json_has_required_fields(work, capsys):
    assert cli._dispatch(["check", DEMO, "--handoff"]) == 0
    capsys.readouterr()
    jpath = _handoff_files(work)[1][0]
    doc = json.loads(jpath.read_text())
    assert doc["schema"] == "hotato.handoff.v1"
    assert doc["hotato_version"] == hotato.__version__
    assert doc["audio_included"] is False
    assert re.fullmatch(r"[0-9a-f]{64}", doc["source_sha256"])
    assert doc["source_sha256"].startswith(doc["id"][4:])
    assert doc["channel_roles"]["caller_channel"] == 0
    assert doc["duration_sec"] and doc["channels"] == 2
    inc = doc["incidents"][0]
    assert inc["start_sec"] == 2.0 and inc["end_sec"] == 4.48
    assert inc["retest"]["command"] == (
        "hotato check <recording> --onset 2.00 --expect yield --max-talk-over 1.5")
    assert inc["retest"]["pin_command"] == "hotato pin " + inc["id"]
    assert "fingerprint" in doc["identifiers_note"]
    text = jpath.read_text() + _handoff_files(work)[0][0].read_text()
    assert "source_path" not in text
    assert os.path.basename(DEMO) not in text and "fd-01" not in text
    assert str(work) not in text and SRC not in text
    assert doc["source_file_name_hash"] != os.path.basename(DEMO)


def test_handoff_retest_is_null_with_reason_for_ineligible_kind(work, capsys):
    assert cli._dispatch(["check", DEAD_AIR, "--handoff"]) == 0
    capsys.readouterr()
    doc = json.loads(_handoff_files(work)[1][0].read_text())
    kinds = {i["kind_key"] for i in doc["incidents"]}
    assert kinds & {"dead-air", "latency-spike"}
    for inc in doc["incidents"]:
        if inc["kind_key"] in ("dead-air", "latency-spike", "echo-suspected"):
            assert inc["retest"] is None
            assert inc["retest_unavailable_reason"]


def test_retest_command_runs(work, capsys):
    assert cli._dispatch(["check", DEMO, "--handoff"]) == 0
    capsys.readouterr()
    doc = json.loads(_handoff_files(work)[1][0].read_text())
    argv = doc["incidents"][0]["retest"]["command"].replace("<recording>", DEMO).split()[1:]
    assert cli._dispatch(argv) in (0, 1)


def test_no_call_id_drops_the_call_id(work, capsys, monkeypatch):
    from hotato import fixline

    monkeypatch.setattr(fixline, "live_context", lambda *a, **k: ({}, []))
    base = ["check", DEMO, "--handoff", "--from", "vapi", "--call-id", "call_abc123"]
    assert cli._dispatch(base) == 0
    capsys.readouterr()
    jpath = _handoff_files(work)[1][0]
    doc = json.loads(jpath.read_text())
    assert doc["source_call_id"] == "call_abc123"
    assert "call id" in doc["identifiers_note"] and "fingerprint" in doc["identifiers_note"]
    assert cli._dispatch(base + ["--no-call-id"]) == 0
    capsys.readouterr()
    doc = json.loads(jpath.read_text())
    assert doc["source_call_id"] is None
    assert "call_abc123" not in jpath.read_text()
    assert "call_abc123" not in _handoff_files(work)[0][0].read_text()
    assert "fingerprint" in doc["identifiers_note"]


def test_handoff_path_argument_and_recording_after_flag(work, capsys):
    assert cli._dispatch(["check", "--handoff", DEMO]) == 0
    assert cli._dispatch(["check", DEMO, "--handoff", str(work / "sent")]) == 0
    assert cli._dispatch(["check", DEMO, "--handoff", str(work / "x" / "mine.html")]) == 0
    capsys.readouterr()
    assert len(list((work / "sent").glob("handoff-apx-*.html"))) == 1
    assert (work / "x" / "mine.html").exists() and (work / "x" / "mine.json").exists()


def test_handoff_exit_code_comes_from_fail_on_only(work, capsys):
    assert cli._dispatch(["check", DEMO, "--handoff"]) == 0
    assert cli._dispatch(["check", DEMO, "--handoff", "--fail-on", "critical"]) == 1
    capsys.readouterr()


def test_handoff_refuses_audio_flags(work, capsys):
    assert cli.main(["check", DEMO, "--handoff", "--include-audio"]) == 2
    assert cli.main(["check", DEMO, "--handoff", "--out", "x.html"]) == 2
    assert cli.main(["check", DEMO, "--no-call-id"]) == 2
    capsys.readouterr()
    assert _handoff_files(work) == ([], [])


def test_handoff_same_name_cannot_hold_audio(work, capsys):
    for argv in (["check", DEMO], ["check", DEMO, "--handoff"], ["check", DEMO],
                 ["check", DEMO, "--include-audio"]):
        assert cli._dispatch(argv) == 0
        capsys.readouterr()
        for p in _handoff_files(work)[0] + _handoff_files(work)[1]:
            assert audio_scan.scan_bytes(p.read_bytes()) == []


def test_hotato_output_folder_has_no_audio_file_without_local_view(work, capsys):
    assert cli._dispatch(["check", DEMO, "--handoff"]) == 0
    assert cli._dispatch(["check", DEMO, "--out", "o.html"]) == 0
    capsys.readouterr()
    for p in (work / "hotato-output").rglob("*"):
        if p.is_file():
            assert audio_scan.scan_bytes(p.read_bytes()) == [], p
    assert not (work / "hotato-output" / "local").exists()
    # with the local view the audio file lives only in local/ and is labelled
    assert cli._dispatch(["check", DEMO]) == 0
    capsys.readouterr()
    holders = [p for p in (work / "hotato-output").rglob("*")
               if p.is_file() and audio_scan.scan_bytes(p.read_bytes())]
    assert [p.parent.name for p in holders] == ["local"]


def test_pin_still_resolves_after_handoff(work, capsys):
    shutil.copy(DEMO, work / "call.wav")
    assert cli._dispatch(["check", "call.wav", "--handoff"]) == 0
    out = capsys.readouterr().out
    apx = re.search(r"apx-[0-9a-f]{12}", out).group(0)
    assert cli._dispatch(["pin", apx + "#1"]) == 0


def test_demo_report_is_labelled_as_containing_audio(work, capsys):
    code, out, _ = _run(["demo", "--no-open"], capsys) if False else (
        cli.main(["check", "--demo", "--all", "--no-open", "--out", "d.html"]), "", "")
    capsys.readouterr()
    page = (work / "d.html").read_bytes()
    assert b'<meta name="hotato-contains-audio" content="true">' in page
    assert b"Contains audio" in page


def test_saved_test_bundle_readme_says_it_contains_audio():
    from hotato import initcmd

    text = initcmd._starter_contracts_readme()
    assert "contains call audio" in text and "--handoff" in text


def test_library_default_does_not_embed_audio():
    from hotato import autopsy

    _result, page = autopsy.run_autopsy(DEMO)
    assert "data:audio" not in page
    _result, page = autopsy.run_autopsy(DEMO, embed_audio=True)
    assert page.count("data:audio") == 1


def test_readme_share_advice_matches_cli():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = open(os.path.join(root, "README.md"), encoding="utf-8").read()
    assert "hotato check call.wav --handoff" in text
    assert "share with `--no-audio`" not in text.lower()
    args = cli.build_parser().parse_args(["check", "call.wav", "--handoff"])
    assert args.handoff == "" and args.recording == "call.wav"


# --- MCP --------------------------------------------------------------------------

def test_mcp_check_default_is_audio_free(work, monkeypatch):
    server = mcp_server.build_server()
    shutil.copy(DEMO, work / "call.wav")
    out = server.tools["check"](recording="call.wav", handoff=True)
    assert out["exit_code"] == 0
    result = out["result"]
    path = result["report_path"]
    assert os.path.basename(path).startswith("handoff-apx-")
    for p in (path, result["json_path"]):
        assert audio_scan.scan_file(p) == []
    blob = json.dumps(out)
    assert "source_path" not in blob and "listen" not in blob


def test_mcp_check_never_returns_source_path_with_include_audio(work):
    server = mcp_server.build_server()
    shutil.copy(DEMO, work / "call.wav")
    out = server.tools["check"](recording="call.wav", include_audio=True)
    assert out["exit_code"] == 0
    assert "source_path" not in json.dumps(out)


def test_mcp_check_rejects_audio_without_include_audio(work):
    server = mcp_server.build_server()
    shutil.copy(DEMO, work / "call.wav")
    out = server.tools["check"](recording="call.wav", extra_args=["--include-audio"])
    assert out["exit_code"] == 2 and "unsupported extra_args" in out["stderr"]
    assert list((work / "hotato-output").glob("*contains-audio*")) == [] \
        if (work / "hotato-output").exists() else True
    out = server.tools["check"](recording="call.wav", include_audio=True)
    assert list((work / "hotato-output").glob("*contains-audio*"))


def test_mcp_check_out_names_the_handoff(work):
    server = mcp_server.build_server()
    shutil.copy(DEMO, work / "call.wav")
    out = server.tools["check"](recording="call.wav", handoff=True, out="send/h.html", no_call_id=True)
    assert out["exit_code"] == 0
    assert (work / "send" / "h.html").exists() and (work / "send" / "h.json").exists()
