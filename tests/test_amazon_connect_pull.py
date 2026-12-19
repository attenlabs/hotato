"""Amazon Connect pull: SigV4 signing (AWS's published test vector),
SearchContacts paging, DescribeContact -> S3 recording, stereo check. Offline."""

import datetime
import json

import pytest

from hotato import amazon_connect_pull as acp
from hotato import capture as cap
from tests import _platform_http as h

CREDS = {"access_key_id": "AKIDEXAMPLE", "secret_access_key": "secret", "region": "us-east-1",
         "instance_id": "inst-1"}
CONTACT = {"Contact": {
    "Id": "ct-1", "Channel": "VOICE", "InitiationTimestamp": 1764500000.0,
    "DisconnectTimestamp": 1764500095.5, "AgentInfo": {"Id": "agent-7"},
    "Recordings": [
        {"Location": "gone/x.wav", "StorageType": "S3", "MediaStreamType": "AUDIO",
         "Status": "DELETED"},
        {"Location": "my-bucket/connect/inst/CallRecordings/2026/11/30/ct-1_x.wav",
         "StorageType": "S3", "MediaStreamType": "AUDIO", "ParticipantType": "AGENT",
         "Status": "AVAILABLE"}]}}


def test_sigv4_matches_aws_get_vanilla_vector():
    hdrs = acp.sigv4_headers(
        "GET", "https://example.amazonaws.com/", region="us-east-1", service="service",
        access_key="AKIDEXAMPLE", secret_key="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
        now=datetime.datetime(2015, 8, 30, 12, 36, 0, tzinfo=datetime.timezone.utc))
    assert hdrs["Authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/service/aws4_request, "
        "SignedHeaders=host;x-amz-date, "
        "Signature=5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31")
    assert hdrs["x-amz-date"] == "20150830T123600Z"


def test_s3_signing_adds_payload_hash_and_token():
    hdrs = acp.sigv4_headers("GET", "https://b.s3.us-east-1.amazonaws.com/k.wav",
                             region="us-east-1", service="s3", access_key="A", secret_key="S",
                             session_token="TOK")
    assert hdrs["x-amz-content-sha256"] == acp._EMPTY_SHA256
    assert hdrs["x-amz-security-token"] == "TOK"
    assert "x-amz-security-token" in hdrs["Authorization"]


def test_search_contacts_pages_and_keeps_voice(monkeypatch):
    seen = []
    pages = ("seq", [
        {"Contacts": [{"Id": "c1", "Channel": "VOICE", "InitiationTimestamp": 1764500000},
                      {"Id": "c2", "Channel": "CHAT", "InitiationTimestamp": 1764400000}],
         "NextToken": "NT"},
        {"Contacts": [{"Id": "c3", "Channel": "VOICE", "InitiationTimestamp": 1764300000}]},
    ])
    h.install(monkeypatch, {"connect.us-east-1.amazonaws.com/search-contacts": pages}, seen)
    items = cap.list_calls("amazon-connect", CREDS, limit=10)
    assert [i["id"] for i in items] == ["c1", "c3"]
    first, second = json.loads(seen[0].data), json.loads(seen[1].data)
    assert first["InstanceId"] == "inst-1" and first["TimeRange"]["Type"] == "INITIATION_TIMESTAMP"
    assert second["NextToken"] == "NT"
    assert h.header(seen[0], "Authorization").startswith(
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/us-east-1/connect/aws4_request" in h.header(seen[0], "Authorization")


def test_fetch_s3_recording_two_channels_and_record(monkeypatch, tmp_path):
    seen = []
    stereo = h.wav_bytes(tmp_path, channels=2)
    h.install(monkeypatch, {
        "/contacts/inst-1/ct-1": CONTACT,
        "my-bucket.s3.us-east-1.amazonaws.com/connect/inst/CallRecordings": stereo,
    }, seen)
    res = cap.pull("amazon-connect", CREDS, out_dir=str(tmp_path / "o"), ids=["ct-1"])
    assert res["pulled"] and not res["skipped"]
    s3 = [r for r in seen if ".s3." in r.full_url][0]
    assert "/s3/aws4_request" in h.header(s3, "Authorization")
    rec = json.load(open(res["pulled"][0]["record"]))
    assert rec["audio"]["channels"] == "dual" and rec["audio"]["caller_channel"] == 0
    assert rec["agent_id"] == "agent-7" and rec["duration_sec"] == 95.5
    assert rec["provider"]["recording_participant_type"] == "AGENT"


def test_mono_s3_recording_refused(monkeypatch, tmp_path):
    h.install(monkeypatch, {
        "/contacts/inst-1/ct-1": CONTACT,
        ".s3.us-east-1.amazonaws.com": h.wav_bytes(tmp_path, channels=1),
    })
    res = cap.pull("amazon-connect", CREDS, out_dir=str(tmp_path / "o"), ids=["ct-1"])
    assert not res["pulled"] and "channel" in res["skipped"][0]["reason"]
    assert not list((tmp_path / "o").glob("*.wav"))


def test_dotted_bucket_is_path_style(monkeypatch, tmp_path):
    seen = []
    contact = json.loads(json.dumps(CONTACT))
    contact["Contact"]["Recordings"][1]["Location"] = "my.bucket/k/ct-1.wav"
    h.install(monkeypatch, {
        "/contacts/inst-1/ct-1": contact,
        "s3.us-east-1.amazonaws.com/my.bucket/k/ct-1.wav": h.wav_bytes(tmp_path, channels=2),
    }, seen)
    res = cap.pull("amazon-connect", CREDS, out_dir=str(tmp_path / "o"), ids=["ct-1"])
    assert res["pulled"]
    assert any(r.full_url.startswith("https://s3.us-east-1.amazonaws.com/my.bucket/")
               for r in seen)


def test_no_recording_is_clean(monkeypatch, tmp_path):
    h.install(monkeypatch, {"/contacts/inst-1/ct-2": {"Contact": {"Id": "ct-2",
                                                                  "Recordings": []}}})
    with pytest.raises(ValueError, match="no S3 audio recording"):
        acp.fetch("ct-2", CREDS, str(tmp_path / "x.wav"))


def test_trusted_dual_and_location_parsing():
    assert "amazon-connect" in cap.DUAL_PULL_STACKS
    assert acp.split_location("s3://b-1/a/b.wav") == ("b-1", "a/b.wav")
    with pytest.raises(ValueError):
        acp.split_location("nobucket")
    with pytest.raises(ValueError, match="AWS_REGION"):
        acp._region({"region": "us east"})


def test_scan_from_amazon_connect_downloads_and_scores(monkeypatch, tmp_path, capsys):
    from pathlib import Path

    from hotato import cli, investigate

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    for field, value in CREDS.items():
        monkeypatch.setenv(cap.CONNECT_SPECS["amazon-connect"]["env"][field], value)
    h.install(monkeypatch, {
        "/search-contacts": {"Contacts": [{"Id": "ct-1", "Channel": "VOICE"}]},
        "/contacts/inst-1/ct-1": CONTACT,
        ".s3.us-east-1.amazonaws.com": Path(investigate.demo_recording_path()).read_bytes(),
    })
    assert cli.main(["scan", "--from", "amazon-connect", "--since", "1d",
                     "--format", "json", "--out", "health.html"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["pull"]["window"] == "1d" and result["pull"]["pulled"] == 1
    assert result["counts"]["analyzed"] == 1
    assert (tmp_path / "health.html").is_file()
