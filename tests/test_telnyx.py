"""Telnyx: recording list paging, the dual-channel recording fetch, the TeXML
outbound drive against a local HTTP server that plays Telnyx, the adapter
gates, the telephony lifecycle contract, and the CLI wiring. Fully offline:
list/capture tests replace ``urllib.request.urlopen``; the drive test talks
to a throwaway ``http.server`` on 127.0.0.1."""

import io
import json
import os
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse

import pytest

from hotato import capture as cap
from hotato import cli, drive, telephony
from hotato._engine.audio import read_wav
from hotato.fleet import adapters
from hotato.fleet.adapters import CapabilityError
from tests import _drive_fakes as fakes


class _Resp:
    def __init__(self, data):
        self._data = data

    def read(self, size=-1):
        return self._data if size is None or size < 0 else self._data[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _install(monkeypatch, route, seen):
    def fake_urlopen(req, timeout=None):
        seen.append(req)
        payload = route(req.full_url)
        if isinstance(payload, Exception):
            raise payload
        return _Resp(payload)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def _http(code):
    return urllib.error.HTTPError("https://x.test", code, "err", None,
                                  io.BytesIO(b"nope"))


def _q(url):
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    for var in ("TELNYX_API_KEY", "TELNYX_CONNECTION_ID", "TELNYX_BASE_URL",
                "HOTATO_DRIVE_OPT_IN", "HOTATO_DRIVE_TO_NUMBER",
                "HOTATO_DRIVE_FROM_NUMBER", "HOTATO_ALLOW_MONO"):
        monkeypatch.delenv(var, raising=False)


def _scenario(**extra):
    doc = {
        "kind": "hotato.scenario", "version": 1, "id": "s-telnyx",
        "goal": {"type": "get_refund", "target": "order A-1001"},
        "caller": {"script": [{"say": "Hi, I need help"}, {"say": "with my order"}]},
    }
    doc.update(extra)
    return doc


# --- list: page[number] paging ----------------------------------------------

def test_list_telnyx_pages_until_total_pages(monkeypatch):
    pages = {
        "1": {"data": [{"id": "r1", "created_at": "2026-11-29T10:00:00Z"}],
              "meta": {"page_number": 1, "total_pages": 2}},
        "2": {"data": [{"id": "r2", "recording_started_at": "2026-11-29T11:00:00Z"}],
              "meta": {"page_number": 2, "total_pages": 2}},
    }
    seen = []
    _install(monkeypatch,
             lambda url: json.dumps(pages[_q(url)["page[number]"]]).encode(), seen)
    items = cap.list_calls("telnyx", {"api_key": "k"}, limit=50)
    assert sorted(it["id"] for it in items) == ["r1", "r2"]
    assert len(seen) == 2
    assert seen[0].get_header("Authorization") == "Bearer k"
    assert urlparse(seen[0].full_url).path == "/v2/recordings"


def test_list_telnyx_rejects_a_payload_without_data(monkeypatch):
    _install(monkeypatch, lambda url: b'{"errors": []}', [])
    with pytest.raises(Exception, match="telnyx"):
        cap.list_calls("telnyx", {"api_key": "k"}, limit=5)


# --- capture_telnyx ---------------------------------------------------------

def _recording(channels="dual", wav="https://media.test/r1.wav"):
    urls = {"mp3": "https://media.test/r1.mp3"}
    if wav:
        urls["wav"] = wav
    return json.dumps({"data": {"id": "r1", "channels": channels,
                                "download_urls": urls}}).encode()


def test_capture_telnyx_fetches_the_dual_channel_wav(tmp_path, monkeypatch):
    stereo = fakes.stereo_wav_bytes(tmp_path)
    seen = []
    _install(monkeypatch, lambda url: (_recording() if "/v2/recordings/" in url
                                       else stereo), seen)
    out = cap.capture_telnyx(recording_id="r1", api_key="k",
                             out_path=str(tmp_path / "o.wav"))
    assert read_wav(out).num_channels == 2
    # the pre-signed media URL on another origin never gets the API key
    media = [r for r in seen if "media.test" in r.full_url]
    assert media and media[0].get_header("Authorization") is None


def test_capture_telnyx_refuses_a_single_channel_recording(tmp_path, monkeypatch):
    _install(monkeypatch, lambda url: _recording(channels="single"), [])
    with pytest.raises(ValueError, match="single-channel"):
        cap.capture_telnyx(recording_id="r1", api_key="k",
                           out_path=str(tmp_path / "o.wav"))


def test_capture_telnyx_refuses_a_mono_wav_labelled_dual(tmp_path, monkeypatch):
    mono = fakes.stereo_wav_bytes(tmp_path, channels=1)
    _install(monkeypatch, lambda url: (_recording() if "/v2/recordings/" in url
                                       else mono), [])
    with pytest.raises(ValueError):
        cap.capture_telnyx(recording_id="r1", api_key="k",
                           out_path=str(tmp_path / "o.wav"))
    assert not (tmp_path / "o.wav").exists()


def test_capture_telnyx_without_a_wav_url_is_refused(tmp_path, monkeypatch):
    _install(monkeypatch, lambda url: _recording(wav=None), [])
    with pytest.raises(ValueError, match="download_urls.wav"):
        cap.capture_telnyx(recording_id="r1", api_key="k",
                           out_path=str(tmp_path / "o.wav"))


def test_connect_telnyx_401_is_refused_and_not_stored(monkeypatch):
    from hotato import connections

    _install(monkeypatch, lambda url: _http(401), [])
    rc = cli.main(["connect", "telnyx", "--api-key", "bad"])
    assert rc == 2
    assert not os.path.exists(connections.connections_path())


def test_connect_telnyx_probes_the_recordings_list(monkeypatch, capsys):
    seen = []
    _install(monkeypatch, lambda url: b'{"data": [], "meta": {"total_pages": 1}}', seen)
    rc = cli.main(["connect", "telnyx", "--api-key", "k"])
    assert rc == 0
    assert "/v2/recordings" in seen[0].full_url


# --- place_call_telnyx against a local fake Telnyx --------------------------

def _telnyx_handler(recorder, stereo, *, ends_with_404=False):
    Base = fakes.base_handler(recorder)

    class H(Base):
        def do_POST(self):
            self._record("POST")
            if urlparse(self.path).path == "/v2/texml/calls/conn_1":
                return self._json({"data": {"call_sid": "tx_call",
                                            "call_session_id": "sess_1"}}, 200)
            return self._404()

        def do_GET(self):
            self._record("GET")
            parsed = urlparse(self.path)
            path, query = parsed.path, parse_qs(parsed.query)
            if path == "/v2/calls/tx_call":
                recorder.status_polls += 1
                if recorder.status_polls < 2:
                    return self._json({"data": {"is_alive": True}})
                if ends_with_404:
                    return self._404()
                return self._json({"data": {"is_alive": False, "call_duration": 12}})
            if path == "/v2/recordings":
                recorder.recording_polls += 1
                assert query.get("filter[call_session_id]") == ["sess_1"]
                rows = [] if recorder.recording_polls < 2 else [
                    {"id": "rec_other", "call_session_id": "someone-else"},
                    {"id": "rec_1", "call_session_id": "sess_1"},
                ]
                return self._json({"data": rows})
            if path == "/v2/recordings/rec_1":
                host = self.headers.get("Host")
                return self._json({"data": {
                    "id": "rec_1", "channels": "dual",
                    "download_urls": {"wav": f"http://{host}/media/rec_1.wav"}}})
            if path == "/media/rec_1.wav":
                return self._wav(stereo)
            return self._404()

    return H


@pytest.mark.parametrize("ends_with_404", [False, True])
def test_place_call_telnyx_drives_polls_and_pulls(tmp_path, monkeypatch, ends_with_404):
    monkeypatch.setenv("HOTATO_ALLOW_PRIVATE_URLS", "1")
    recorder = fakes.Recorder()
    stereo = fakes.stereo_wav_bytes(tmp_path)
    server, base = fakes.start(_telnyx_handler(recorder, stereo,
                                               ends_with_404=ends_with_404))
    try:
        result = drive.place_call_telnyx(
            _scenario(), to_number="+15005550001", from_number="+15005550002",
            api_key="KEY_test", connection_id="conn_1", base_url=base,
            poll_interval=0, max_wait=5, out_path=str(tmp_path / "out.wav"),
        )
    finally:
        server.shutdown()

    assert read_wav(result["recording"]).num_channels == 2
    assert result["provider"] == "telnyx"
    assert result["provider_call_id"] == "tx_call"
    # the row for another call in the same list response was skipped
    assert result["recording_id"] == "rec_1"
    assert result["origin"]["kind"] == "real"
    assert result["origin"]["caller"] == "scripted-texml"
    assert result["origin"]["provider_call_id"] == "tx_call"

    posts = recorder.by("POST", "/v2/texml/calls/conn_1")
    assert len(posts) == 1
    body = posts[0]["body"]
    assert body["To"] == "+15005550001" and body["From"] == "+15005550002"
    assert body["Record"] is True and body["RecordingChannels"] == "dual"
    assert "<Say>Hi, I need help</Say>" in body["Texml"]
    api = [r for r in recorder.requests if r["path"].startswith("/v2/")]
    assert all(r["auth"] == "Bearer KEY_test" for r in api)
    assert recorder.status_polls >= 2 and recorder.recording_polls >= 2
    assert set(recorder.methods) <= {"GET", "POST"}


def test_place_call_telnyx_unanswered_call_stops_before_any_recording(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_ALLOW_PRIVATE_URLS", "1")
    recorder = fakes.Recorder()
    Base = _telnyx_handler(recorder, b"")

    class Unanswered(Base):
        def do_GET(self):
            if self.path.startswith("/v2/calls/"):
                self._record("GET")
                return self._json({"data": {"is_alive": False, "call_duration": 0}})
            return super().do_GET()

    server, base = fakes.start(Unanswered)
    try:
        with pytest.raises(ValueError, match="not answered"):
            drive.place_call_telnyx(
                _scenario(), to_number="+1", from_number="+2", api_key="k",
                connection_id="conn_1", base_url=base, poll_interval=0, max_wait=5)
    finally:
        server.shutdown()
    assert not recorder.by("GET", "/v2/recordings")


def test_recording_match_never_returns_another_calls_row():
    rows = [{"id": "x", "call_session_id": "other"}, {"id": "y"}]
    assert drive._telnyx_recording_for(rows, {"call_session_id": "mine"}) is None
    assert drive._telnyx_recording_for(None, {"call_session_id": "mine"}) is None
    # a malformed row (unhashable id) is skipped, never a TypeError
    bad = [{"id": "z", "call_session_id": {}}, {"id": "w", "call_leg_id": []}]
    assert drive._telnyx_recording_for(bad, {"call_session_id": "mine"}) is None


# --- TelnyxAdapter gates -----------------------------------------------------

def _boom(*a, **k):  # pragma: no cover - reached only if a gate fails
    raise AssertionError("a real call was attempted; a gate should have refused")


def test_adapter_refuses_without_key_opt_in_connection_or_numbers(monkeypatch):
    monkeypatch.setattr(drive, "place_call_telnyx", _boom)
    full = _scenario(egress_opt_in=True, connection_id="conn_1",
                     to_number="+1", from_number="+2")
    with pytest.raises(CapabilityError, match="TELNYX_API_KEY"):
        adapters.get_adapter("telnyx").run_scenario(None, full)
    a = adapters.get_adapter("telnyx", api_key="k")
    no_opt_in = dict(full, egress_opt_in=False)
    with pytest.raises(CapabilityError):
        a.run_scenario(None, no_opt_in)
    no_conn = {k: v for k, v in full.items() if k != "connection_id"}
    with pytest.raises(CapabilityError, match="connection_id"):
        a.run_scenario(None, no_conn)
    no_to = {k: v for k, v in full.items() if k != "to_number"}
    with pytest.raises(CapabilityError, match="to_number"):
        a.run_scenario(None, no_to)


def test_adapter_passes_the_gated_call_through(monkeypatch):
    calls = []
    monkeypatch.setattr(drive, "place_call_telnyx",
                        lambda scenario, **kw: calls.append(kw) or {"ok": True})
    a = adapters.get_adapter("telnyx", api_key="k", connection_id="conn_1")
    out = a.run_scenario(None, _scenario(egress_opt_in=True, to_number="+1",
                                         from_number="+2"))
    assert out == {"ok": True}
    assert calls[0]["connection_id"] == "conn_1"
    assert calls[0]["api_key"] == "k"
    assert calls[0]["base_url"] == "https://api.telnyx.com"


# --- telephony lifecycle contract + client ----------------------------------

class _Transport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def request(self, method, url, *, headers, body, timeout):
        self.requests.append({"method": method, "url": url,
                              "headers": dict(headers), "body": body})
        return self.responses.pop(0)


def test_lifecycle_urls_are_path_safe():
    assert telephony.provider_lifecycle_url(
        "telnyx", "create", connection_id="a/b") == \
        "https://api.telnyx.com/v2/texml/calls/a%2Fb"
    assert telephony.provider_lifecycle_url(
        "telnyx", "get", call_id="v3:x/y") == \
        "https://api.telnyx.com/v2/calls/v3%3Ax%2Fy"
    with pytest.raises(ValueError, match="connection_id"):
        telephony.provider_lifecycle_url("telnyx", "create")


@pytest.mark.parametrize("doc,status", [
    ({"data": {"is_alive": False}}, "ended"),
    ({"data": {"is_alive": True}}, "in-progress"),
    ({"status": "completed"}, "completed"),
    ({"data": {}}, "unknown"),
])
def test_telnyx_status_reads_is_alive_or_a_status_string(doc, status):
    assert telephony.telnyx_status(doc) == status


def test_client_create_and_get_keep_the_key_out_of_receipts(monkeypatch):
    monkeypatch.setenv("TELNYX_API_KEY", "super-secret-key")
    monkeypatch.setenv("TELNYX_CONNECTION_ID", "conn_1")
    transport = _Transport([
        (200, {}, json.dumps({"data": {"call_sid": "tx-1", "status": "queued"}}).encode()),
        (200, {}, json.dumps({"data": {"call_control_id": "tx-1", "is_alive": False}}).encode()),
    ])
    client = telephony.TelephonyClient(transport, clock=lambda: 1_700_000_000)
    created = client.create({
        "schema": "hotato.telephony-call.v1", "id": "telnyx-test",
        "provider": "telnyx", "to": "+15550001", "from": "+15550002",
        "twiml_url": "https://example.test/texml",
    })
    observed = client.get("telnyx", created.call_id)
    assert created.call_id == "tx-1"
    assert transport.requests[0]["url"] == "https://api.telnyx.com/v2/texml/calls/conn_1"
    body = json.loads(transport.requests[0]["body"])
    assert body["Url"] == "https://example.test/texml"
    assert body["RecordingChannels"] == "dual"
    assert transport.requests[1]["url"] == "https://api.telnyx.com/v2/calls/tx-1"
    assert observed.provider_status == "ended"
    assert observed.normalized_status == "completed"
    receipts = json.dumps([created.receipt, observed.receipt], sort_keys=True)
    assert "super-secret-key" not in receipts


def test_spec_needs_from_and_a_texml_url():
    with pytest.raises(ValueError, match="telnyx requires"):
        telephony.validate_spec({"schema": "hotato.telephony-call.v1", "id": "t",
                                 "provider": "telnyx", "to": "+1"})


# --- CLI wiring -------------------------------------------------------------

def test_cli_drive_telnyx_passes_the_connection_id(tmp_path, monkeypatch, capsys):
    from importlib import resources

    yields = str(resources.files("hotato").joinpath(
        "data", "audio", "01-hard-interruption.example.wav"))
    calls = []

    def spy(scenario, **kw):
        calls.append((scenario, kw))
        return {"recording": yields, "provider": "telnyx",
                "provider_call_id": "tx_call", "status": "ended",
                "origin": {"kind": "real", "provider": "telnyx",
                           "caller": "scripted-texml"}}

    monkeypatch.setattr(drive, "place_call_telnyx", spy)
    scen = tmp_path / "caller.scenario.json"
    scen.write_text(json.dumps(_scenario()), encoding="utf-8")
    rc = cli.main(["drive", str(scen), "--stack", "telnyx", "--api-key", "k",
                   "--connection-id", "conn_1", "--to", "+15550000001",
                   "--from", "+15550000002", "--yes"])
    assert rc == 0, capsys.readouterr().err
    scenario, kw = calls[0]
    assert kw["connection_id"] == "conn_1" and kw["api_key"] == "k"
    assert kw["to_number"] == "+15550000001"
    assert scenario["caller"]["script"][0]["say"] == "Hi, I need help"


def test_cli_drive_telnyx_without_a_key_places_no_call(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(drive, "place_call_telnyx", _boom)
    scen = tmp_path / "caller.scenario.json"
    scen.write_text(json.dumps(_scenario()), encoding="utf-8")
    rc = cli.main(["drive", str(scen), "--stack", "telnyx",
                   "--connection-id", "conn_1", "--to", "+1", "--from", "+2", "--yes"])
    assert rc == 2
    assert "TELNYX_API_KEY" in capsys.readouterr().err


def test_monitor_offers_elevenlabs_and_telnyx(capsys):
    from hotato import monitor

    assert {"elevenlabs", "telnyx"} <= set(monitor.STACKS)
    with pytest.raises(SystemExit):
        cli.main(["monitor", "run", "--help"])
    help_text = capsys.readouterr().out
    assert "telnyx" in help_text and "elevenlabs" in help_text
