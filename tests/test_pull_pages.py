"""Reading a list of calls page by page, for every platform that pages. Offline.

Two things hold for each: no call is listed twice or takes the place of another,
and a list that is cut off at hotato's own page limit says so.
"""

import json
from urllib.parse import parse_qsl, urlsplit

import pytest

from hotato import capture as cap
from tests import _platform_http as h

AGENT = "projects/p/locations/global/agents/a"
# platform: (credentials, most rows on one page, answer(rows, next, page) -> payload)
PLATFORMS = {
    "amazon-connect": (
        {"access_key_id": "AKIDEXAMPLE", "secret_access_key": "s", "region": "us-east-1",
         "instance_id": "inst-1"}, 100,
        lambda ids, nxt, page: {"Contacts": [{"Id": i} for i in ids], "NextToken": nxt}),
    "daily": ({"api_key": "k"}, 100, lambda ids, nxt, page: {
        "data": [{"id": i} for i in ids], "total_count": 10 ** 6}),
    "dialogflow-cx": (
        {"access_token": "t", "agent": AGENT, "audio_bucket": "b"}, 1000,
        lambda ids, nxt, page: {"nextPageToken": nxt, "conversations": [
            {"name": f"{AGENT}/conversations/{i}"} for i in ids]}),
    "elevenlabs": ({"api_key": "k"}, 100, lambda ids, nxt, page: {
        "conversations": [{"conversation_id": i} for i in ids], "has_more": True,
        "next_cursor": nxt}),
    "genesys": ({"client_id": "c", "client_secret": "s",
                 "base_url": "https://api.mypurecloud.ie"}, 100, lambda ids, nxt, page: {
        "conversations": [{"conversationId": i} for i in ids]}),
    "kore": ({"api_key": "k", "project_id": "p"}, 1000, lambda ids, nxt, page: {
        "messages": [{"sessionId": i} for i in ids], "hasMore": True, "nextCursor": nxt}),
    "plivo": ({"auth_id": "MA", "auth_token": "t"}, 20, lambda ids, nxt, page: {
        "objects": [{"recording_id": i} for i in ids], "meta": {"next": "/next"}}),
    "retell": ({"api_key": "k"}, 1000, lambda ids, nxt, page: {
        "items": [{"call_id": i} for i in ids], "has_more": True, "pagination_key": nxt}),
    "telnyx": ({"api_key": "k"}, 250, lambda ids, nxt, page: {
        "data": [{"id": i} for i in ids], "meta": {"page_number": page,
                                                  "total_pages": 10 ** 6}}),
    "twilio": ({"account_sid": "AC", "auth_token": "t"}, 1000, lambda ids, nxt, page: {
        "recordings": [{"sid": i} for i in ids], "next_page_uri": f"/x?PageToken={nxt}"}),
    "ultravox": ({"api_key": "k"}, 100, lambda ids, nxt, page: {
        "results": [{"callId": i} for i in ids], "next": f"https://x.example/?cursor={nxt}"}),
    "vocode": ({"api_key": "k"}, 100, lambda ids, nxt, page: {
        "items": [{"id": i} for i in ids], "has_more": True}),
}
SIZE = ("MaxResults", "pageSize", "page_size", "size", "limit", "page[size]", "PageSize")
PAGE = ("pageNumber", "page", "page[number]")
CURSOR = ("NextToken", "pageToken", "cursor", "pagination_key", "PageToken", "offset")


def _serve(monkeypatch, stack, *, arrives=False, short=False):
    """An account with endless calls r0, r1, ... With ``arrives`` a new call comes in
    after the first page; with ``short`` a page holds one row where that is allowed."""
    creds, most, answer = PLATFORMS[stack]
    requests = []

    def urlopen(req, timeout=None):
        if "oauth/token" in req.full_url:
            return h.Resp(b'{"access_token": "AT"}')
        q = json.loads(req.data) if req.data else dict(parse_qsl(urlsplit(req.full_url).query))
        q = {**q, **q.get("paging", {})}
        requests.append(q)
        asked = min(int(next(q[k] for k in SIZE if k in q)), most)
        page = int(next((q[k] for k in PAGE if k in q), 1))
        start = int(next((q[k] for k in CURSOR if k in q), (page - 1) * asked))
        if "starting_after" in q:  # a call id, which a new call does not move
            start = int(q["starting_after"][1:]) + 1
        elif arrives and len(requests) > 1:
            start -= 1
        rows = 1 if short and stack not in ("genesys", "plivo") else asked
        ids = [f"r{i}" for i in range(start, start + rows)]
        return h.Resp(json.dumps(answer(ids, str(start + rows + (arrives and len(requests) > 1)),
                                        page)).encode())

    h.install(monkeypatch, {})
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    return creds, most, requests


@pytest.mark.parametrize("stack", sorted(PLATFORMS))
@pytest.mark.parametrize("arrives", [False, True])
def test_no_call_is_listed_twice_or_left_out(monkeypatch, stack, arrives):
    creds, most, requests = _serve(monkeypatch, stack, arrives=arrives)
    limit = most + most // 5
    items = cap.list_calls(stack, creds, limit=limit)
    assert [i["id"] for i in items] == [f"r{i}" for i in range(limit)]
    assert len(requests) > 1


@pytest.mark.parametrize("stack", sorted(PLATFORMS))
def test_a_list_cut_off_at_the_page_limit_says_so(monkeypatch, capsys, stack):
    creds, _most, requests = _serve(monkeypatch, stack, short=True)
    if stack in ("twilio", "dialogflow-cx"):
        with pytest.raises(ValueError, match="100 pages"):
            cap.list_calls(stack, creds, limit=10 ** 6)
    else:  # the calls already read are kept: an error would end `hotato monitor run`
        assert len(cap.list_calls(stack, creds, limit=10 ** 6)) >= 100
        assert "Calls may be missing" in capsys.readouterr().err
    assert len(requests) == (500 if stack == "plivo" else 100)


def test_plivo_gets_on_while_a_recording_arrives_at_every_request(monkeypatch):
    creds, _most, _answer = PLATFORMS["plivo"]
    count = [0]

    def urlopen(req, timeout=None):
        q = dict(parse_qsl(urlsplit(req.full_url).query))
        start = int(q["offset"]) - count[0]
        count[0] += 1
        ids = [f"r{i}" for i in range(start, start + int(q["limit"]))]
        return h.Resp(json.dumps(PLATFORMS["plivo"][2](ids, "x", 1)).encode())

    h.install(monkeypatch, {})
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    items = cap.list_calls("plivo", creds, limit=50)
    assert [i["id"] for i in items] == [f"r{i}" for i in range(50)] and count[0] < 5


def test_amazon_connect_finds_the_voice_calls_among_many_chats(monkeypatch):
    creds, _most, _answer = PLATFORMS["amazon-connect"]

    def urlopen(req, timeout=None):
        body = json.loads(req.data)
        start = int(body.get("NextToken") or 0)
        end = min(start + body["MaxResults"], 8000)
        rows = [{"Id": f"r{i}", "Channel": "VOICE" if i % 200 == 0 else "CHAT"}
                for i in range(start, end)]
        return h.Resp(json.dumps({"Contacts": rows, "NextToken":
                                  str(end) if end < 8000 else None}).encode())

    h.install(monkeypatch, {})
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    assert len(cap.list_calls("amazon-connect", creds, limit=50)) == 40
