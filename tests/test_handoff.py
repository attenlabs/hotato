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

from ._one import only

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
    local = only((work / "hotato-output" / "local").glob("listen-apx-*.html"))
    assert _count(local, b"data:audio") == 1
    page = local.read_text(encoding="utf-8")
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
    # the view with audio sits under local/, never beside the handoff pair
    assert list((work / "hotato-output").glob("*contains-audio*")) == []
    labelled = only((work / "hotato-output" / "local").glob("*contains-audio*.html"))
    page = labelled.read_bytes()
    assert b"Contains a recording of the call. Do not forward." in page
    assert b'<meta name="hotato-contains-audio" content="true">' in page
    assert audio_scan.scan_bytes(page)  # the no-audio scan reports hits
    assert audio_scan.labelled_as_audio(str(labelled))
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
    assert not (work / "s.html").exists()
    assert _count(work / "s-contains-audio.html", b"data:audio") >= 1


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
    # A hash of a guessable name confirms the name, so none is written.
    import hashlib
    assert "source_file_name_hash" not in doc
    assert hashlib.sha256(os.path.basename(DEMO).encode()).hexdigest() not in text
    assert "Run the retest command" in doc["how_to_reproduce"]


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
    assert not any(i["retest"] for i in doc["incidents"])
    assert "Run the retest command" not in doc["how_to_reproduce"]
    assert "holds no retest command" in doc["how_to_reproduce"]


def test_handoff_command_names_swapped_channels(work, capsys, monkeypatch):
    from hotato import handoff

    monkeypatch.setattr(handoff, "_retest_for", lambda *a: (None, "no retest: test"))
    for flags, tail in (([], "hotato check <recording>; "),
                        (["--caller-channel", "1", "--agent-channel", "0"],
                         "hotato check <recording> --caller-channel 1 --agent-channel 0; ")):
        for old in _handoff_files(work)[1]:
            old.unlink()
        cli._dispatch(["check", DEAD_AIR, "--handoff", *flags])
        capsys.readouterr()
        assert tail in json.loads(_handoff_files(work)[1][0].read_text())["how_to_reproduce"]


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
    local = only((work / "hotato-output" / "local").iterdir())
    assert json.loads(local.read_text()) == {"source_path": DEMO}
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
    assert cli.main(["check", "--demo", "--all", "--no-open", "--out", "d.html"]) == 0
    assert not audio_scan.scan_file("d.html")
    assert cli.main(["check", "--demo", "--all", "--no-open", "--include-audio", "--out", "d.html"]) == 0
    page = (work / "d-contains-audio.html").read_bytes()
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
    assert result["report_path"] == "" and "json_path" not in result
    paths = _handoff_files(work)
    assert list(map(len, paths)) == [1, 1]
    for p in (paths[0][0], paths[1][0]):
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
    assert list((work / "hotato-output").rglob("*contains-audio*")) == [] \
        if (work / "hotato-output").exists() else True
    out = server.tools["check"](recording="call.wav", include_audio=True)
    assert list((work / "hotato-output").rglob("*contains-audio*"))


def test_a_one_channel_handoff_says_what_was_not_measured(work, capsys):
    import wave

    with wave.open("mono.wav", "wb") as f:
        f.setparams((1, 2, 8000, 0, "NONE", ""))
        f.writeframes(b"".join(int(6000 * (1 if i // 20 % 2 else -1)).to_bytes(2, "little", signed=True)
                               for i in range(24000)))
    assert cli.main(["check", "mono.wav", "--handoff", "sent"]) == 0
    capsys.readouterr()
    (page,), (doc,) = [[p.read_text(encoding="utf-8") for p in (work / "sent").glob(g)]
                       for g in ("*.html", "*.json")]
    assert "talk-over and barge-in attribution comes from a two-channel recording" in page
    assert "No long silences were found" in page and "No incidents were found" not in page
    assert json.loads(doc)["scope_note"].startswith("Mono scope")


def test_mcp_check_out_names_the_handoff(work):
    server = mcp_server.build_server()
    shutil.copy(DEMO, work / "call.wav")
    out = server.tools["check"](recording="call.wav", handoff=True, out="send/h.html", no_call_id=True)
    assert out["exit_code"] == 0
    assert (work / "send" / "h.html").exists() and (work / "send" / "h.json").exists()


@pytest.mark.parametrize('data', [
    b'data:video/webm;base64,QQ==', b'DATA:text/plain;base64,QQ==',
    b'data:;base64,QQ==', b'<SoUrCe>', b'<source srcset="x">',
    b'OggS', b'ID3', b'\xff\xfb\x90\x00', b'fLaC', b'\x1f\x8b\x08',
    b'Uk\nlG RgAAAABXQVZF', b'T2dnUw==', b'ZkxhQw==', b'SUQzBAAA',
    b'H4sIAAAA', b'A' * 512, (b'X' * 64 + b'\r\n') * 40,
    (b'X' * 80 + b'\\n') * 30, (b'A' * 80 + b'" + "') * 30,
])
def test_more_audio_signs(data):
    assert audio_scan.scan_bytes(data)


@pytest.fixture
def private_call(work):
    import wave

    from ._turn_audio import bad_call

    p = work / 'secret-customer-937.wav'
    a, b = bad_call()
    frames = bytearray(len(a) + len(b))
    frames[::4], frames[1::4] = a[::2], a[1::2]
    frames[2::4], frames[3::4] = b[::2], b[1::2]
    with wave.open(str(p), 'wb') as f:
        f.setparams((2, 2, 16000, 0, 'NONE', ''))
        f.writeframes(frames)
    return p


def test_sidecar_pin_roundtrip(work, private_call):
    assert cli.main(['check', str(private_call), '--handoff']) == 0
    env = only(work.glob('hotato-output/autopsy-*.json'))
    doc = json.loads(env.read_text())
    assert 'source_path' not in doc and 'secret-customer-937' not in env.read_text()
    sidecar = env.parent / 'local' / env.name
    assert json.loads(sidecar.read_text()) == {'source_path': str(private_call)}
    assert cli.main(['pin', doc['id'] + '#2']) == 0
    sidecar.unlink()
    assert cli.main(['pin', doc['id'] + '#2']) == 2


@pytest.mark.parametrize('extra', [{}, {'handoff': False}, {'out': 'private/send.html'},
                                   {'handoff': True}, {'include_audio': True}])
def test_mcp_check_no_local_details(work, private_call, extra):
    p = private_call
    out = mcp_server.build_server().tools['check'](recording=str(p), **extra)
    assert out['ok'], out
    blob = json.dumps(out)
    assert 'secret-customer-937' not in blob and str(work) not in blob and 'private/' not in blob
    assert out['result']['report_path'] == ''
    if not extra.get('include_audio'):
        assert out['result']['audio_included'] is False
        assert not list(work.rglob('listen-*'))
        assert list(work.rglob('*.html'))


def test_mcp_failure_hides_bad_path(work):
    out = mcp_server.build_server().tools['check'](recording='secret-customer-937.wav')
    assert not out['ok'] and 'secret-customer-937' not in json.dumps(out)


@pytest.mark.parametrize('ext', ['md', 'html'])
def test_private_trace_and_names_stay_local(work, private_call, ext):
    from .test_autopsy_trace import GAP_SPANS, _write_trace
    p = private_call
    tr = _write_trace(work / 't', [dict(s, name='secret-customer-937 transcript') for s in GAP_SPANS],
                      fmt='/secret-customer-937/name')
    assert cli.main(['check', str(p), '--trace', tr, '--out', 'result.' + ext]) == 0
    for path in [work / ('result.' + ext), *work.glob('hotato-output/*.json')]:
        assert 'secret-customer-937' not in path.read_text()
        assert 'hotato-output/' not in path.read_text()
        assert not audio_scan.scan_file(path)


def test_folder_handoff_refuses_instead_of_silently_scanning(work, private_call, capsys):
    assert cli.main(['check', '.', '--handoff']) == 2
    assert '--handoff' in capsys.readouterr().err
    assert not (work / 'hotato-output').exists()


def test_staged_handoff_scan_failure(work, private_call, monkeypatch, capsys):
    def fail(path):
        raise OSError('read failed')
    monkeypatch.setattr(audio_scan, 'scan_file', fail)
    assert cli.main(['check', str(private_call), '--handoff']) == 2
    assert _handoff_files(work) == ([], [])
    assert 'scan' in capsys.readouterr().err


def test_local_warning_no_clips():
    assert 'not for sharing' in handoff_mod.label_local_view('<body></body>').lower()


def test_local_warning_for_audio_uri_without_player():
    page = '<html><head></head><body><a href="data:audio/wav;base64,AAAA">Clip</a></body></html>'
    labelled = handoff_mod.label_local_view(page)
    assert "Local view: contains audio" in labelled
    assert audio_scan.AUDIO_META.decode() in labelled


def test_listening_command_pins_only_the_eligible_moment(work, private_call, capsys, monkeypatch):
    args = ["check", str(private_call)]
    code, out, err = _run([*args, "--format", "json"], capsys)
    assert code == 0, err
    path = only(work.glob("hotato-output/local/listen-*.html"))
    page = path.read_bytes()
    assert cli.main(args) == 0
    assert path.read_bytes() == page

    result = json.loads(out)
    refs = [i["id"] for i in result["incidents"] if i["eligible_actions"].get("pin")]
    assert len(refs) == 1 < len(result["incidents"])
    assert re.findall(r'<code class="pin-cmd">hotato pin ([^<]+)</code>', page.decode()) == refs
    assert cli.main(["pin", refs[0]]) == 0

    from hotato import fixline

    monkeypatch.setattr(fixline, "live_context", lambda *a, **kw: ({}, []))
    assert cli.main([*args, "--from", "vapi", "--call-id", "private-call-937",
                     "--handoff", "--no-call-id"]) == 0
    htmls, docs = _handoff_files(work)
    assert len(htmls) == len(docs) == 1
    assert json.loads(docs[0].read_text())["source_call_id"] is None
    for file in htmls + docs:
        text = file.read_text()
        assert "private-call-937" not in text
        assert private_call.name not in text and str(work) not in text
        assert not audio_scan.scan_file(file)


@pytest.mark.parametrize("extra", [[], ["--include-audio"]])
def test_clean_call_does_not_claim_to_contain_audio(work, capsys, extra):
    from hotato.turn_checks import write_stereo_wav

    from ._turn_audio import SR, clean_call

    # ID3 is a media signature to the handoff scanner, not an embedded clip.
    path = write_stereo_wav(work / "ID3.wav", *clean_call(), SR)
    code, out, err = _run(["check", str(path), *extra], capsys)
    assert code == 0, err
    page = only(work.glob("hotato-output/local/listen-*.html")).read_text()
    assert "<audio" not in page
    assert audio_scan.AUDIO_META.decode() not in page
    assert "contains audio" not in (page + out).lower()
    assert "Contains a recording" not in page


def test_listening_banners_match_rendered_clips(private_call):
    from hotato import autopsy

    _, page = autopsy.run_autopsy(str(private_call), embed_audio=True)
    assert page.count(handoff_mod.CLIP_WARNING) == 1
    assert "Agent cut in on the caller" in page
    for label, warning in [(handoff_mod.label_local_view, "Not for sharing"),
                           (handoff_mod.label_audio_view, "Contains a recording"),
                           (handoff_mod.label_demo_view, "Contains audio:")]:
        labelled = label(page)
        assert handoff_mod.CLIP_WARNING not in labelled
        assert labelled.count(warning) == 1
        assert "data:audio/wav" in labelled
        assert labelled.count(audio_scan.AUDIO_META.decode()) == 1
        empty = label("<html><head></head><body></body></html>")
        assert audio_scan.AUDIO_META.decode() not in empty


def test_audio_without_a_player_still_counts_as_audio():
    assert handoff_mod.has_audio_player('<a href="data:audio/wav;base64,UklGRg==">clip</a>')
    assert not handoff_mod.has_audio_player("<h1>ID3.wav</h1>")


def test_folder_out_no_clips(work, private_call):
    assert cli.main(['check', '.', '--out', 'folder.html']) == 0
    assert not audio_scan.scan_file('folder.html')
    assert 'secret-customer-937' not in (work / 'folder.html').read_text()
    for path in (work / 'hotato-output').glob('*.*'):
        assert 'secret-customer-937' not in path.read_text()
        assert str(work) not in path.read_text()


def test_score_yield_audio_warning(work, private_call, capsys):
    assert cli.main(['check', str(private_call), '--score-yield', '--onset', '2', '--embed-audio',
                     '--out', 'ticket.html']) in (0, 1)
    assert 'deprecated' in capsys.readouterr().err
    assert audio_scan.labelled_as_audio('ticket-contains-audio.html')


def test_missing_handoff_input(work, capsys):
    assert cli.main(['check', '--handoff', 'missing.wav']) == 2
    assert '--handoff' in capsys.readouterr().err


def test_privacy_monitor_pin(work, private_call):
    from .test_monitor import FakeVendor, _monitor, mon
    vendor = FakeVendor(work)
    vendor.add('one', 1_999_999_000.0, 'agent', str(private_call))
    m, store = _monitor(work, vendor, [], mon.Destinations())
    assert m.run_cycle()['scored'] == 1
    apx = store.load_state()['index']['one']
    assert mon.run_monitor_pin('one', store=store.root, incident=2)['pin']['autopsy_id'] == apx


@pytest.mark.parametrize('fmt', ['md', 'html', 'csv'])
def test_privacy_scored_copy(work, private_call, fmt):
    dest = 'result' if fmt == 'csv' else 'result.' + fmt
    args = ['check', str(private_call), '--onset', '2', '--out', dest]
    if fmt == 'csv':
        args += ['--format', 'csv']
    assert cli.main(args) in (0, 1)
    paths = list((work / dest).iterdir()) if fmt == 'csv' else [work / dest]
    assert paths
    for path in paths:
        assert 'secret-customer-937' not in path.read_text()
        assert not audio_scan.scan_file(path)


def test_privacy_zip_warning(work, private_call, capsys):
    assert cli.main(['check', str(private_call), '--handoff']) == 0
    out = capsys.readouterr().out.lower()
    assert 'do not zip' in out and 'local/' in out
    assert 'do not zip' in _handoff_files(work)[0][0].read_text().lower()


def test_privacy_explicit_scored_audio(work, private_call):
    assert cli.main(['check', str(private_call), '--onset', '2', '--out', 'x.html',
                     '--include-audio', '--score-yield']) in (0, 1)
    assert audio_scan.labelled_as_audio('x-contains-audio.html')


def test_privacy_default_mcp_contract(work, private_call):
    from pathlib import Path

    import jsonschema

    from .test_agent_layer import _rpc

    schema = json.loads((Path(SRC) / 'schema/output.v1.json').read_text())['$defs']['check']
    call = _rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                 'params': {'protocolVersion': '2025-06-18'}},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                 'params': {'name': 'check', 'arguments': {'recording': str(private_call),
                                                           'platform': 'vapi'}}}, cwd=work)[2]['result']
    doc = call['structuredContent']['result']
    jsonschema.validate(doc, schema)
    assert doc['schema'] == 'hotato.handoff.v1' and doc['audio_included'] is False
    assert doc['incidents'][0]['fix'] and doc['incidents'][0]['t_sec'] == doc['incidents'][0]['start_sec']
    assert 'secret-customer-937' not in json.dumps(call) and 'file://' not in json.dumps(call)
    assert doc['report_path'] == '' and 'json_path' not in doc


@pytest.mark.parametrize('data', [b'data:application/octet-stream;base64', b'data: image/png ;base64,AAA=',
                                  b'data:text/plain; charset=utf-8,body', b'uklgr', b'//OQAA==',
                                  (b'X'*52 + b'\\r\\n')*20])
def test_privacy_scan_variants(data):
    assert audio_scan.scan_bytes(data)


def test_privacy_demo_copy(work, monkeypatch):
    from hotato import report

    def build(**kwargs):
        audio = '<audio></audio>' if kwargs['embed_audio'] else ''
        return f'<html><head></head><body>{audio}</body></html>', {'exit_code': 1}

    monkeypatch.setattr(report, 'build_report_html', build)
    args = ['check', '--demo', '--all', '--no-open', '--format', 'json']
    assert cli.main([*args, '--out', 'test.html']) == 0
    assert not audio_scan.scan_file('test.html')
    assert cli.main([*args, '--include-audio', '--out', 'demo.html']) == 0
    assert audio_scan.labelled_as_audio('demo-contains-audio.html')


def test_privacy_injected_measurements_and_fixes(work, private_call):
    from hotato import autopsy

    result, _ = autopsy.run_autopsy(str(private_call), platforms=['vapi'])
    inc = result['incidents'][0]
    inc['measurements']['transcript'] = 'private speech'
    inc['fix'][0]['current_source'] = '/private/secret'
    inc['fix'][0]['current'] = {'transcript': 'private speech'}
    doc = handoff_mod.build_handoff(result, str(private_call))
    assert 'private' not in json.dumps(doc)
    assert doc['incidents'][0]['platform_fix'][0]['text']


def test_privacy_out_rejects_audio(work, private_call, monkeypatch, capsys):
    from hotato import autopsy

    monkeypatch.setattr(autopsy, 'build_report_html', lambda *a, **kw: '<source src="blob:x">')
    assert cli.main(['check', str(private_call), '--out', 'ticket.html']) == 2
    assert 'audio' in capsys.readouterr().err
    assert not (work / 'ticket.html').exists()


def test_privacy_reject_path_id(work, private_call, monkeypatch, capsys):
    from hotato import fixline

    monkeypatch.setattr(fixline, 'live_context', lambda *a, **kw: ({}, []))
    argv = ['check', str(private_call), '--handoff', '--from', 'vapi', '--call-id', str(private_call)]
    assert cli.main(argv) == 2
    assert '--no-call-id' in capsys.readouterr().err
    assert cli.main(argv + ['--no-call-id']) == 0
    assert 'secret-customer-937' not in _handoff_files(work)[1][0].read_text()


def test_privacy_folder_mcp(work, private_call):
    out = mcp_server.build_server().tools['check'](recording=str(work))
    assert out['ok'] and out['result']['kind'] == 'scan-folder'
    assert str(work) not in json.dumps(out) and private_call.name not in json.dumps(out)
    assert out['result']['report_path'] == '' and out['result']['calls'][0]['autopsy_id']


def test_privacy_folder_cost(work, private_call):
    cfg = work / 'prices-for-secret-client.json'
    cfg.write_text(json.dumps({'currency': 'USD', 'per_incident': {'dead-air': 1}}))
    assert cli.main(['check', '.', '--cost-config', str(cfg), '--out', 'folder.html']) == 0
    for path in [work / 'folder.html', *work.glob('hotato-output/*.html')]:
        assert cfg.name not in path.read_text()


def test_privacy_handoff_redaction_on_renderer_hit(work, private_call, monkeypatch, capsys):
    monkeypatch.setattr(handoff_mod, 'render_handoff_html', lambda doc: '<source>')
    assert cli.main(['check', str(private_call), '--handoff']) == 2
    assert 'refusing' in capsys.readouterr().err
    assert _handoff_files(work) == ([], [])


def test_handoff_keeps_the_short_interruptions_the_report_shows(work, capsys):
    """The person who ran the check saw "2 short overlaps ... not counted"; the
    engineer who got the file read only "No incidents were found"."""
    import math

    from hotato._engine import audio

    def tone(spans, hz):
        return [0.25 * math.sin(2 * math.pi * hz * i / 8000)
                if any(a <= i / 8000 < b for a, b in spans) else 0.0 for i in range(72000)]

    audio.write_wav("twice.wav", 8000, [tone([(1.5, 1.95), (4.2, 4.65)], 180), tone([(0.3, 8.0)], 240)])
    code, out, _ = _run(["check", "twice.wav", "--handoff"], capsys)
    assert code == 0 and "2 short overlaps" in out and "0 incidents" in out
    page, data = (files[0].read_text() for files in _handoff_files(work))
    doc = json.loads(data)
    assert doc["incidents"] == []
    rows = doc["not_counted"]["short_overlaps"]
    assert [r["t_sec"] for r in rows] == pytest.approx([1.5, 4.2], abs=0.05)
    assert [set(r) for r in rows] == [{"t_sec", "overlap_sec"}] * 2
    assert len(doc["not_counted"]["notes"]) == 1
    assert "Needs listening:</b> 2 short overlaps" in page
    assert "twice.wav" not in page + data


def test_handoff_without_short_moments_asks_for_no_listening(work, capsys):
    assert _run(["check", DEMO, "--handoff"], capsys)[0] == 0
    page, data = (files[0].read_text() for files in _handoff_files(work))
    assert json.loads(data)["not_counted"] == {
        "notes": [], "short_overlaps": [], "short_stops": [], "pause_starts": []}
    assert "Needs listening" not in page
