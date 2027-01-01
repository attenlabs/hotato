"""Ultravox pull: list, recording download, messages -> call record. Offline
(synthetic JSON shaped like the Ultravox API reference)."""

import json
import os

import pytest

from hotato import capture as cap
from hotato import ultravox_pull as uv
from tests import _platform_http as h

CALLS_PAGE_1 = {
    "results": [{"callId": "c-2", "created": "2026-11-30T10:00:00Z", "agentId": "ag-1"},
                {"callId": "c-1", "created": "2026-11-29T10:00:00Z"}],
    "next": "https://api.ultravox.ai/api/calls?cursor=CUR2&pageSize=2",
    "previous": None, "total": 3,
}
CALLS_PAGE_2 = {"results": [{"callId": "c-0", "created": "2026-11-28T10:00:00Z"}],
                "next": None, "previous": None, "total": 3}
MESSAGES = {
    "results": [
        {"role": "MESSAGE_ROLE_AGENT", "text": "Hi, how can I help?",
         "timespan": {"start": "0.4s", "end": "2.1s"}, "medium": "MESSAGE_MEDIUM_VOICE"},
        {"role": "MESSAGE_ROLE_USER", "text": "Book a table",
         "timespan": {"start": "2.9s", "end": "4s"}},
        {"role": "MESSAGE_ROLE_TOOL_CALL", "toolName": "book", "invocationId": "inv-1",
         "timespan": {"start": "4.2s", "end": "4.3s"}},
        {"role": "MESSAGE_ROLE_TOOL_RESULT", "text": "{\"ok\": true}"},
    ],
    "next": None,
}


def test_registered_everywhere():
    for reg in (cap.PULL_STACKS, cap.CONNECT_STACKS, cap.CAPTURE_STACKS, cap.LIST_STACKS):
        assert "ultravox" in reg
    assert cap.STACK_CHANNELS["ultravox"] == "mono"
    assert cap.CONNECT_SPECS["ultravox"]["env"]["api_key"] == "ULTRAVOX_API_KEY"


def test_list_follows_cursor_and_sends_key(monkeypatch):
    seen = []
    h.install(monkeypatch, {"cursor=CUR2": CALLS_PAGE_2, "calls?pageSize=10": CALLS_PAGE_1},
              seen)
    items = cap.list_calls("ultravox", {"api_key": "uv-key"}, limit=10)
    assert [i["id"] for i in items] == ["c-2", "c-1", "c-0"]
    assert items[0]["agent_id"] == "ag-1"
    assert all(h.header(r, "X-API-Key") == "uv-key" for r in seen)
    # the next URL is never fetched as given: only its cursor is reused
    assert all(r.full_url.startswith("https://api.ultravox.ai/api/calls?") for r in seen)


def test_list_since_clamped_to_90_days(monkeypatch):
    seen = []
    h.install(monkeypatch, {"api.ultravox.ai/api/calls?": CALLS_PAGE_2}, seen)
    cap.list_calls("ultravox", {"api_key": "k"}, since=0.0, limit=5)
    assert "fromDate=" in seen[0].full_url and "fromDate=1970" not in seen[0].full_url


def test_list_bad_payload_is_clean(monkeypatch):
    h.install(monkeypatch, {"api.ultravox.ai": {"oops": 1}})
    with pytest.raises(ValueError, match="results"):
        cap.list_calls("ultravox", {"api_key": "k"}, limit=1)


def test_missing_key_names_env_and_connect(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("ULTRAVOX_API_KEY", raising=False)
    with pytest.raises(ValueError) as exc:
        cap.resolve_creds("ultravox")
    assert "ULTRAVOX_API_KEY" in str(exc.value) and "hotato connect ultravox" in str(exc.value)


def test_pull_writes_audio_and_record(monkeypatch, tmp_path):
    wav = h.wav_bytes(tmp_path, channels=1)
    h.install(monkeypatch, {
        "/api/calls/c-1/recording": wav,
        "/api/calls/c-1/messages": MESSAGES,
        "search=c-1": {"results": [{"callId": "c-1", "joined": "2026-11-29T10:00:00Z",
                                    "ended": "2026-11-29T10:01:30Z", "endReason": "hangup",
                                    "agentId": "ag-9", "shortSummary": "booked"}]},
    })
    res = cap.pull("ultravox", {"api_key": "k"}, out_dir=str(tmp_path / "out"), ids=["c-1"],
                   allow_mono=True)
    assert len(res["pulled"]) == 1 and not res["skipped"]
    entry = res["pulled"][0]
    assert os.path.exists(entry["path"]) and entry["path"].endswith(".wav")
    rec = json.load(open(entry["record"]))
    assert rec["stack"] == "ultravox" and rec["call_id"] == "c-1"
    assert rec["duration_sec"] == 90.0 and rec["agent_id"] == "ag-9"
    assert rec["status"] == "hangup"
    segs = rec["transcript"]["segments"]
    assert [(s["role"], s["start"], s["end"]) for s in segs] == [("agent", 0.4, 2.1),
                                                                 ("caller", 2.9, 4.0)]
    assert rec["tool_calls"] == [{"name": "book", "t_sec": 4.2, "id": "inv-1"}]


def test_pull_refuses_without_allow_mono(tmp_path):
    with pytest.raises(ValueError, match="--allow-mono"):
        cap.pull("ultravox", {"api_key": "k"}, out_dir=str(tmp_path), ids=["c-1"])


def test_cli_pull_end_to_end(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("ULTRAVOX_API_KEY", "k")
    wav = h.wav_bytes(tmp_path, channels=1)
    h.install(monkeypatch, {"/recording": wav, "/messages": MESSAGES,
                            "search=": {"results": []}})
    out = tmp_path / "pulled"
    rc = cap.run_pull("ultravox", ids=["c-7"], allow_mono=True, out=str(out))
    assert rc == 0
    assert (out / "ultravox__c-7.wav").exists()
    rec = json.load(open(out / "ultravox__c-7.call.json"))
    assert rec["agent_id"] is None and len(rec["transcript"]["segments"]) == 2


def test_duration_and_role_parsing():
    assert uv._seconds("12.5s") == 12.5 and uv._seconds("bad") is None
    assert uv._role("MESSAGE_ROLE_USER") == "USER" and uv._role("agent") == "AGENT"


def test_scan_from_ultravox_lists_and_scores_mono(monkeypatch, tmp_path, capsys):
    from hotato import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ULTRAVOX_API_KEY", "k")
    seen = []
    h.install(monkeypatch, {
        "api.ultravox.ai/api/calls?": CALLS_PAGE_2,
        "/recording": h.wav_bytes(tmp_path, channels=1, seconds=4),
        "/messages": MESSAGES,
    }, seen)
    # Keep the November fixture inside the advertised seven-day window.
    monkeypatch.setattr("time.time", lambda: cap._as_epoch("2026-12-01T00:00:00Z"))
    cmd = ["scan", "--from", "ultravox", "--since", "7d"]
    assert cli.main(cmd) == 2
    assert "--allow-mono" in capsys.readouterr().err and not seen
    assert cli.main(cmd + ["--allow-mono", "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["pull"]["window"] == "7d" and result["pull"]["pulled"] == 1
    assert result["counts"]["analyzed"] == 1
    assert (tmp_path / "hotato-output/ultravox-calls/ultravox__c-0.wav").is_file()
