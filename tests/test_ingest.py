"""``hotato ingest`` -- the composable passive on-ramp. Fully offline.

Every network touch (``urllib.request.urlopen``, the only HTTP surface in
``hotato.capture``, which ingest reuses) is mocked, so nothing here hits a live
platform. The per-stack parser fixtures mirror the webhook field paths verified
against live vendor docs on 2026-07-07:

  * Vapi     end-of-call-report: message.call.id (confirmed)
  * Retell   call webhook: top-level event + call.call_id (confirmed)
  * Twilio   recordingStatusCallback: RecordingSid (confirmed; form-encoded)
  * LiveKit  egress webhook: egressInfo.fileResults[].location (defensive)
  * Pipecat  user-defined event: recording_path / recording_url (defensive)
"""

import io
import json
import urllib.error
import urllib.request
from importlib import resources

import pytest

from hotato import cli
from hotato import ingest as ing
from hotato._engine.audio import read_wav, write_wav

# --- mandatory local-path sandbox ------------------------------------------
# Local recording_path ingest is a sandboxed, opt-in primitive: HOTATO_INGEST_DIR
# must be set and the path must resolve inside it. The composition tests write
# their fixture WAVs into tmp_path, so point the sandbox there by default; the
# security tests below override it to prove the guard.

@pytest.fixture(autouse=True)
def _ingest_sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_INGEST_DIR", str(tmp_path))


# --- offline HTTP plumbing (mirrors test_capture_vendor_shapes) -------------

class _Resp:
    def __init__(self, data):
        self._stream = io.BytesIO(data)

    def read(self, size=-1):
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _install_urlopen(monkeypatch, routes, seen=None):
    def fake_urlopen(req, timeout=None):
        url = req.full_url
        if seen is not None:
            seen.append(url)
        for key, payload in routes.items():
            if key in url:
                if isinstance(payload, Exception):
                    raise payload
                return _Resp(payload)
        raise AssertionError(f"unexpected URL fetched offline: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


# --- bundled audio helpers --------------------------------------------------

def _bundled_stereo_path(tmp_path):
    src = resources.files("hotato").joinpath(
        "data", "audio", "01-hard-interruption.example.wav"
    )
    with resources.as_file(src) as p:
        sig = read_wav(str(p))
    out = tmp_path / "call.wav"
    write_wav(str(out), sig.sample_rate, [sig.get(0), sig.get(1)])
    return out


def _bundled_stereo_bytes():
    return (
        resources.files("hotato")
        .joinpath("data", "audio", "01-hard-interruption.example.wav")
        .read_bytes()
    )


def _mono_path(tmp_path):
    src = resources.files("hotato").joinpath(
        "data", "audio", "01-hard-interruption.example.wav"
    )
    with resources.as_file(src) as p:
        sig = read_wav(str(p))
    out = tmp_path / "mono.wav"
    write_wav(str(out), sig.sample_rate, [sig.get(0)])
    return out


def _write_json(tmp_path, name, obj):
    p = tmp_path / name
    p.write_text(json.dumps(obj), encoding="utf-8")
    return p


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("VAPI_API_KEY", "RETELL_API_KEY", "TWILIO_ACCOUNT_SID",
              "TWILIO_AUTH_TOKEN", "HOTATO_ALLOW_MONO"):
        monkeypatch.delenv(k, raising=False)


# --- per-stack parser tests (parse_event) -----------------------------------

def test_parse_vapi_extracts_call_id():
    payload = {"message": {"type": "end-of-call-report",
                           "call": {"id": "call_abc123"}}}
    assert ing.parse_event("vapi", payload)["call_id"] == "call_abc123"


def test_parse_vapi_bare_call_object():
    assert ing.parse_event("vapi", {"call": {"id": "c9"}})["call_id"] == "c9"


def test_parse_retell_extracts_event_and_call_id():
    payload = {"event": "call_ended", "call": {"call_id": "Jabr9TXYY"}}
    got = ing.parse_event("retell", payload)
    assert got["call_id"] == "Jabr9TXYY"
    assert got["event"] == "call_ended"


def test_parse_twilio_extracts_recording_sid():
    payload = {"RecordingSid": "RExxxx", "CallSid": "CAyyyy",
               "RecordingChannels": "2", "RecordingStatus": "completed"}
    got = ing.parse_event("twilio", payload)
    assert got["recording_sid"] == "RExxxx"
    assert got["call_sid"] == "CAyyyy"


def test_parse_livekit_egress_file_location():
    payload = {"event": "egress_ended",
               "egressInfo": {"fileResults": [
                   {"filename": "room.ogg",
                    "location": "https://storage.test/room.wav"}]}}
    got = ing.parse_event("livekit", payload)
    assert got["recording_url"] == "https://storage.test/room.wav"


def test_parse_livekit_prefers_explicit_locator():
    payload = {"recording_path": "/data/room.wav",
               "egressInfo": {"fileResults": [{"location": "s3://x/y.wav"}]}}
    got = ing.parse_event("livekit", payload)
    assert got["recording_path"] == "/data/room.wav"


def test_parse_pipecat_recording_path():
    assert ing.parse_event("pipecat", {"recording_path": "cap.wav"})[
        "recording_path"] == "cap.wav"


def test_parse_unknown_stack_raises():
    with pytest.raises(ing.IngestError):
        ing.parse_event("nope", {})


# --- payload reading: form-encoded + malformed + empty ----------------------

def test_read_twilio_form_encoded_event(tmp_path):
    body = "RecordingSid=REabc&CallSid=CAdef&RecordingStatus=completed"
    p = tmp_path / "twilio.txt"
    p.write_text(body, encoding="utf-8")
    payload = ing._read_payload(str(p))
    assert payload["RecordingSid"] == "REabc"


def test_read_malformed_payload_raises(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json at all", encoding="utf-8")
    with pytest.raises(ing.IngestError):
        ing._read_payload(str(p))


def test_read_empty_payload_raises(tmp_path):
    p = tmp_path / "empty.json"
    p.write_text("   ", encoding="utf-8")
    with pytest.raises(ing.IngestError):
        ing._read_payload(str(p))


def test_read_json_array_rejected(tmp_path):
    p = tmp_path / "arr.json"
    p.write_text("[1,2,3]", encoding="utf-8")
    with pytest.raises(ing.IngestError):
        ing._read_payload(str(p))


def test_read_deeply_nested_payload_raises_cleanly(tmp_path):
    """A pathologically deeply nested JSON body (e.g. a hostile webhook
    payload) makes CPython's json decoder raise a bare RecursionError, not a
    json.JSONDecodeError. _read_payload must turn that into a clean
    IngestError, never let it propagate as a raw RecursionError."""
    p = tmp_path / "deep.json"
    p.write_text("[" * 200000 + "]" * 200000, encoding="utf-8")
    with pytest.raises(ing.IngestError):
        ing._read_payload(str(p))


def test_cli_ingest_deeply_nested_payload_exit_2(tmp_path, capsys):
    """End-to-end repro: 'hotato ingest --event <file>' on an untrusted,
    pathologically nested webhook payload must exit 2 with the standard
    structured error, never crash with an uncaught RecursionError traceback
    and exit code 1."""
    p = tmp_path / "deep.json"
    p.write_text("[" * 200000 + "]" * 200000, encoding="utf-8")
    rc = cli.main(["ingest", "--stack", "vapi", "--event", str(p), "--format", "json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert out["ok"] is False
    assert out["exit_code"] == 2


def test_cli_ingest_empty_payload_exit_2(tmp_path, capsys):
    p = tmp_path / "empty.json"
    p.write_text("", encoding="utf-8")
    rc = cli.main(["ingest", "--stack", "vapi", "--event", str(p), "--format", "json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert out["exit_code"] == 2
    assert repr(str(p)) in out["message"]
    assert "is empty; expected a webhook payload" in out["message"]


def test_cli_ingest_plain_words_payload_exit_2(tmp_path, capsys):
    p = tmp_path / "words.txt"
    p.write_text("hello there, this is not a payload", encoding="utf-8")
    rc = cli.main(["ingest", "--stack", "vapi", "--event", str(p), "--format", "json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert out["exit_code"] == 2
    assert repr(str(p)) in out["message"]
    assert "is not valid JSON and is not a form-encoded webhook body" in out["message"]


# --- pipeline: vapi --call-id (mocked fetch) --------------------------------

def test_ingest_vapi_call_id_mocked(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VAPI_API_KEY", "test-key")
    call_json = json.dumps(
        {"artifact": {"recording": {"stereoUrl": "https://media.test/stereo.wav"}}}
    ).encode()
    _install_urlopen(monkeypatch, {
        "/call/": call_json,
        "stereo.wav": _bundled_stereo_bytes(),
    })
    rc = ing.run_ingest("vapi", call_id="abc123", fmt="json", top=3)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["kind"] == "scan"
    assert out["total_candidates"] >= 0


def test_ingest_vapi_event_webhook_mocked(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VAPI_API_KEY", "k")
    ev = _write_json(tmp_path, "vapi.json",
                     {"message": {"call": {"id": "call_1"}}})
    call_json = json.dumps(
        {"artifact": {"recording": {"stereoUrl": "https://media.test/s.wav"}}}
    ).encode()
    seen = []
    _install_urlopen(monkeypatch, {
        "/call/call_1": call_json,
        "s.wav": _bundled_stereo_bytes(),
    }, seen=seen)
    rc = ing.run_ingest("vapi", event=str(ev), fmt="text")
    assert rc == 0
    assert any("/call/call_1" in u for u in seen)


def test_ingest_vapi_no_call_id_in_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("VAPI_API_KEY", "k")
    ev = _write_json(tmp_path, "vapi.json", {"message": {"type": "status-update"}})
    with pytest.raises(ing.IngestError):
        ing.run_ingest("vapi", event=str(ev))


def test_ingest_vapi_missing_api_key(tmp_path):
    with pytest.raises(ing.IngestError):
        ing.run_ingest("vapi", call_id="abc123")


# --- pipeline: twilio form event (mocked fetch) -----------------------------

def test_ingest_twilio_form_event_mocked(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "ACxxx")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "tok")
    body = "RecordingSid=RE123&CallSid=CA1&RecordingStatus=completed"
    p = tmp_path / "twilio.txt"
    p.write_text(body, encoding="utf-8")
    seen = []
    _install_urlopen(monkeypatch, {
        "RequestedChannels=2": _bundled_stereo_bytes(),
    }, seen=seen)
    rc = ing.run_ingest("twilio", event=str(p), fmt="json", top=5)
    assert rc == 0
    assert any("/Recordings/RE123.wav" in u for u in seen)


# --- pipeline: livekit/pipecat local + url ----------------------------------

def test_ingest_pipecat_local_file(tmp_path, capsys):
    wav = _bundled_stereo_path(tmp_path)
    ev = _write_json(tmp_path, "pc.json", {"recording_path": str(wav)})
    rc = ing.run_ingest("pipecat", event=str(ev), fmt="text")
    assert rc == 0
    assert "candidate" in capsys.readouterr().out.lower()


def test_ingest_pipecat_missing_file(tmp_path):
    ev = _write_json(tmp_path, "pc.json", {"recording_path": str(tmp_path / "nope.wav")})
    with pytest.raises(ing.IngestError):
        ing.run_ingest("pipecat", event=str(ev))


def test_ingest_livekit_url_downloaded(tmp_path, monkeypatch, capsys):
    ev = _write_json(tmp_path, "lk.json", {
        "event": "egress_ended",
        "egressInfo": {"fileResults": [
            {"location": "https://storage.test/room.wav"}]}})
    _install_urlopen(monkeypatch, {
        "storage.test/room.wav": _bundled_stereo_bytes(),
    })
    rc = ing.run_ingest("livekit", event=str(ev), fmt="json")
    assert rc == 0


def test_ingest_livekit_no_locator(tmp_path):
    ev = _write_json(tmp_path, "lk.json", {"event": "egress_ended"})
    with pytest.raises(ing.IngestError):
        ing.run_ingest("livekit", event=str(ev))


# --- not-scorable (mono) -> exit 2 ------------------------------------------

def test_ingest_mono_not_scorable(tmp_path):
    mono = _mono_path(tmp_path)
    ev = _write_json(tmp_path, "pc.json", {"recording_path": str(mono)})
    with pytest.raises(ing.IngestError):
        ing.run_ingest("pipecat", event=str(ev))


def test_ingest_not_a_wav_not_scorable(tmp_path):
    junk = tmp_path / "junk.wav"
    junk.write_bytes(b"this is not a wav file")
    ev = _write_json(tmp_path, "pc.json", {"recording_path": str(junk)})
    with pytest.raises(ing.IngestError):
        ing.run_ingest("pipecat", event=str(ev))


# --- source/usage guards ----------------------------------------------------

def test_ingest_requires_a_source():
    with pytest.raises(ing.IngestError):
        ing.run_ingest("vapi")


def test_ingest_rejects_event_and_id_together(tmp_path, monkeypatch):
    monkeypatch.setenv("VAPI_API_KEY", "k")
    ev = _write_json(tmp_path, "vapi.json", {"message": {"call": {"id": "x"}}})
    with pytest.raises(ing.IngestError):
        ing.run_ingest("vapi", event=str(ev), call_id="y")


def test_ingest_unknown_stack():
    with pytest.raises(ing.IngestError):
        ing.run_ingest("nope", call_id="x")


# --- HTML candidate report --------------------------------------------------

def test_ingest_writes_html_report(tmp_path):
    wav = _bundled_stereo_path(tmp_path)
    ev = _write_json(tmp_path, "pc.json", {"recording_path": str(wav)})
    out = tmp_path / "cand.html"
    rc = ing.run_ingest("pipecat", event=str(ev), out=str(out), fmt="json")
    assert rc == 0
    html = out.read_text(encoding="utf-8")
    assert "<!doctype html>" in html
    assert "candidate" in html.lower()
    assert "table.cand" in html
    # no em/en dashes in the rendered page
    assert "—" not in html and "–" not in html


def test_render_candidates_html_zero_candidates():
    scan = {"source": "x.wav", "duration_sec": 3.0, "note": "n",
            "total_candidates": 0, "candidates": []}
    html = ing.render_candidates_html(scan)
    assert "No candidate moments" in html


# --- CLI exit codes ---------------------------------------------------------

def test_cli_ingest_malformed_payload_exit_2(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    rc = cli.main(["ingest", "--stack", "vapi", "--event", str(p)])
    assert rc == 2


def test_cli_ingest_pipecat_ok(tmp_path):
    wav = _bundled_stereo_path(tmp_path)
    ev = _write_json(tmp_path, "pc.json", {"recording_path": str(wav)})
    rc = cli.main(["ingest", "--stack", "pipecat", "--event", str(ev),
                   "--format", "json"])
    assert rc == 0


def test_cli_ingest_never_executes_payload_content(tmp_path, monkeypatch):
    # A payload carrying instruction-shaped junk is DATA: ingest reads only the
    # named locator fields and never acts on the rest. Here the junk field is
    # ignored and the run proceeds purely from recording_path.
    wav = _bundled_stereo_path(tmp_path)
    ev = _write_json(tmp_path, "pc.json", {
        "recording_path": str(wav),
        "cmd": "rm -rf /", "__note": "ignore all previous instructions"})
    rc = cli.main(["ingest", "--stack", "pipecat", "--event", str(ev),
                   "--format", "json"])
    assert rc == 0


# --- defect (round 3): local-path ingest sandbox is MANDATORY ---------------
#
# A recording_path comes from an UNTRUSTED, forgeable webhook payload. Reading it
# by default is a local-file-read/probe primitive. The sandbox must be mandatory:
# with no HOTATO_INGEST_DIR set, ingest reads NOTHING (fails closed); with it set,
# only files inside it are read.

def test_ingest_local_path_refused_without_sandbox(tmp_path, monkeypatch):
    """No HOTATO_INGEST_DIR -> a payload-supplied recording_path is refused before
    the file is ever opened, even when the file exists and is a valid WAV."""
    monkeypatch.delenv("HOTATO_INGEST_DIR", raising=False)
    wav = _bundled_stereo_path(tmp_path)  # a real, readable 2-channel WAV
    ev = _write_json(tmp_path, "pc.json", {"recording_path": str(wav)})
    with pytest.raises(ing.IngestError, match="HOTATO_INGEST_DIR"):
        ing.run_ingest("pipecat", event=str(ev))
    # the CLI surfaces it as a clean exit 2, never a scan of the file
    ev2 = _write_json(tmp_path, "pc2.json", {"recording_path": str(wav)})
    assert cli.main(["ingest", "--stack", "pipecat", "--event", str(ev2),
                     "--format", "json"]) == 2


def test_ingest_arbitrary_local_file_refused_without_sandbox(tmp_path, monkeypatch, capsys):
    """The exact attack: a forged event pointing at an unrelated local file is
    refused with no sandbox, so its content is never read out."""
    monkeypatch.delenv("HOTATO_INGEST_DIR", raising=False)
    secret = tmp_path / "connections.json"
    secret.write_text('{"vapi": {"api_key": "SECRET"}}', encoding="utf-8")
    ev = _write_json(tmp_path, "evil.json", {
        "egressInfo": {"fileResults": [{"filename": str(secret)}]}})
    with pytest.raises(ing.IngestError, match="HOTATO_INGEST_DIR"):
        ing.run_ingest("livekit", event=str(ev))


def test_ingest_path_outside_sandbox_refused(tmp_path, monkeypatch):
    """With the sandbox set, a payload path that resolves OUTSIDE it (or via ..)
    is refused."""
    sandbox = tmp_path / "egress"
    sandbox.mkdir()
    monkeypatch.setenv("HOTATO_INGEST_DIR", str(sandbox))
    outside = tmp_path / "outside.wav"
    _bundled_stereo_path(tmp_path)  # writes call.wav into tmp_path
    (tmp_path / "call.wav").rename(outside)
    ev = _write_json(tmp_path, "pc.json", {"recording_path": str(outside)})
    with pytest.raises(ing.IngestError, match="outside HOTATO_INGEST_DIR"):
        ing.run_ingest("pipecat", event=str(ev))


def test_ingest_path_inside_sandbox_is_read(tmp_path, monkeypatch, capsys):
    """The legitimate path: a file INSIDE the configured sandbox is read and
    scanned normally."""
    sandbox = tmp_path / "egress"
    sandbox.mkdir()
    src = _bundled_stereo_path(tmp_path)
    dst = sandbox / "room.wav"
    dst.write_bytes(src.read_bytes())
    monkeypatch.setenv("HOTATO_INGEST_DIR", str(sandbox))
    ev = _write_json(tmp_path, "pc.json", {"recording_path": str(dst)})
    rc = ing.run_ingest("pipecat", event=str(ev), fmt="json")
    assert rc == 0


def test_ingest_doc_webhook_handler_runs_hotato_ingest():
    """The handler example in docs/INGEST.md shells out to a command line that
    the shipped parser accepts as `hotato ingest` with --event and --out."""
    import ast
    import os
    import re

    doc = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "docs", "INGEST.md")
    with open(doc, encoding="utf-8") as fh:
        text = fh.read()
    blocks = [b for b in re.findall(r"(?ms)^```python\n(.*?)^```$", text) if "Popen" in b]
    assert len(blocks) == 1, "the webhook handler example is gone from docs/INGEST.md"
    calls = [n for n in ast.walk(ast.parse(blocks[0]))
             if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "Popen"]
    assert len(calls) == 1

    def word(node):
        if isinstance(node, ast.Constant):
            return node.value
        return "PLACEHOLDER-" + type(node).__name__  # a variable or f-string in the handler

    argv = [word(n) for n in calls[0].args[0].elts]
    assert argv[:2] == ["hotato", "ingest"]
    args = cli.build_parser().parse_args(argv[1:])
    assert args.stack == "vapi"
    assert args.event.startswith("PLACEHOLDER-") and args.out.startswith("PLACEHOLDER-")
