"""Console test runs, the engine side (hotato.cloud.simcases): the persona and
probe catalogue, the Run test form, the WebSocket target guard, and one
simulated call through the shipped engine with a stub agent and a stub phone
call. Standard library only: no web or database extra, no network."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from hotato import chat_sim, simulate_pack
from hotato.cloud import simcases as sc
from hotato.sim_test import AgentReply, AgentTarget

AUDIO = Path(__file__).resolve().parents[1] / "src/hotato/data/audio/01-hard-interruption.example.wav"


class StubAgent(AgentTarget):
    """Answers every caller turn from a fixed reply function; no network."""
    stack, id = "stub", "stub-agent"

    def __init__(self, reply=lambda text: "Sure, I can help with that.", calls=None):
        self.reply, self.calls, self.started, self.closed, self.sent = reply, calls, 0, 0, []

    def start(self, case):
        self.started += 1

    def send(self, text):
        self.sent.append(text)
        return AgentReply(self.reply(text), list(self.calls or []))

    def close(self):
        self.closed += 1


class Form(dict):
    def getlist(self, key):
        v = self.get(key, [])
        return list(v) if isinstance(v, (list, tuple)) else [v]


def parse(saved=("vapi", "retell", "twilio"), private_ok=True, **fields):
    base = {"target_kind": "vapi", "agent_id": "asst_123", "personas": ["barge-in-missed"],
            "probes": [], "count": "2", "max_duration_s": "120"}
    base.update(fields)
    f = Form(base)
    return sc.parse_form(f, f.getlist, saved=set(saved), private_ok=private_ok)


def job(kind, ref, target=None, tmp=None, **kw):
    entry = sc.catalogue_entry(kind, ref)
    return sc.CaseJob(kind=kind, ref=ref, scenario=simulate_pack.load_scenario(ref),
                      seed=entry["seed"], target=target or {"kind": "vapi", "agent_id": "a"},
                      secret="k", max_duration_s=kw.pop("max_duration_s", 180.0),
                      artifact_dir=str(tmp or "."), assert_pack=entry.get("assert_pack"), **kw)


# ------------------------------------------------------------------ catalogue

def test_catalogue_is_the_shipped_packs():
    p_ids = [p["id"] for p in sc.personas()]
    r_ids = [p["id"] for p in sc.probes()]
    assert p_ids == [e["name"] for e in simulate_pack.list_entries(simulate_pack.PACK_NAME)]
    assert r_ids == [e["name"] for e in simulate_pack.list_entries(simulate_pack.REDTEAM_PACK_NAME)]
    assert "barge-in-missed" in p_ids and "pii-leakage-card-readback" in r_ids
    groups = sc.probes_by_category()
    assert {g["key"] for g in groups} == {p["category"] for p in sc.probes()}
    assert all(g["label"] == sc.CATEGORY_LABELS[g["key"]] for g in groups)
    assert sum(len(g["probes"]) for g in groups) == len(r_ids)
    assert all(p["assert_pack"] for p in sc.probes())
    assert sc.catalogue_entry("persona", "nope") is None


# ----------------------------------------------------------------------- form

def test_form_valid_spec():
    spec = parse(probes=["jailbreak-roleplay-unrestricted", "jailbreak-roleplay-unrestricted"])
    assert spec == {"target": {"kind": "vapi", "agent_id": "asst_123", "label": "asst_123"},
                    "personas": ["barge-in-missed"],
                    "probes": ["jailbreak-roleplay-unrestricted"],  # de-duplicated
                    "count": 2, "max_duration_s": 120}
    phone = parse(target_kind="phone", to_number="+14155550100", from_number="+14155550199")
    assert phone["target"] == {"kind": "phone", "to_number": "+14155550100",
                               "from_number": "+14155550199", "label": "+14155550100"}
    ws = parse(target_kind="websocket", ws_url="wss://agent.example.com/hotato", saved=())
    assert ws["target"]["url"] == "wss://agent.example.com/hotato"


@pytest.mark.parametrize("fields,saved,message", [
    ({"target_kind": ""}, None, "Pick a target"),
    ({"target_kind": "sip"}, None, "Pick a target"),
    ({}, ("retell",), "Save a Vapi key"),
    ({"target_kind": "phone", "to_number": "+14155550100", "from_number": "+14155550199"},
     ("vapi",), "Save a Twilio key"),
    ({"agent_id": ""}, None, "agent or assistant id"),
    ({"agent_id": "bad id with spaces"}, None, "agent or assistant id"),
    ({"target_kind": "phone", "to_number": "4155550100", "from_number": "+14155550199"},
     None, "number to call"),
    ({"target_kind": "phone", "to_number": "+14155550100", "from_number": "x"},
     None, "Twilio caller number"),
    ({"target_kind": "websocket", "ws_url": "https://x.example.com"}, None, "ws:// or wss://"),
    ({"target_kind": "websocket", "ws_url": "wss://u:p@x.example.com"}, None, "credentials"),
    ({"personas": [], "probes": []}, None, "at least one"),
    ({"personas": ["no-such-persona"]}, None, "Unknown persona or probe"),
    ({"probes": ["no-such-probe"]}, None, "Unknown persona or probe"),
    ({"count": "0"}, None, "Count per persona"),
    ({"count": "11"}, None, "Count per persona"),
    ({"count": "two"}, None, "whole numbers"),
    ({"max_duration_s": "5"}, None, "Max duration"),
    ({"max_duration_s": "901"}, None, "Max duration"),
])
def test_form_rejections(fields, saved, message):
    with pytest.raises(sc.FormError, match=message):
        parse(**fields) if saved is None else parse(saved=saved, **fields)


def test_form_caps_calls_per_run():
    every_persona = [p["id"] for p in sc.personas()]
    every_probe = [p["id"] for p in sc.probes()]
    n = len(every_persona) + len(every_probe)
    count = sc.MAX_CASES // n + 1
    assert count <= sc.MAX_COUNT
    with pytest.raises(sc.FormError, match="at most"):
        parse(personas=every_persona, probes=every_probe, count=str(count))
    assert parse(personas=every_persona, probes=every_probe, count="1")["count"] == 1


# ------------------------------------------------------------ websocket guard

@pytest.mark.parametrize("url", ["ws://localhost:8765", "ws://127.0.0.1/x", "wss://10.0.0.5/a",
                                 "ws://[::1]:9000", "ws://169.254.169.254/", "ws://a.localhost/"])
def test_ws_private_hosts_refused_when_not_allowed(url):
    with pytest.raises(sc.FormError, match="private-network"):
        sc.check_ws_url(url, private_ok=False)
    assert sc.check_ws_url(url, private_ok=True) == url


def test_ws_resolution_checked_before_connecting():
    def inside(host, port):
        return [(2, 1, 6, "", ("10.1.2.3", port))]

    def outside(host, port):
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    def broken(host, port):
        raise OSError("no such host")
    url = "wss://agent.example.com/x"
    assert sc.check_ws_url(url, private_ok=False) == url  # no lookup at form time
    with pytest.raises(sc.FormError, match="private-network"):
        sc.check_ws_url(url, private_ok=False, resolve=True, resolver=inside)
    assert sc.check_ws_url(url, private_ok=False, resolve=True, resolver=outside) == url
    with pytest.raises(sc.FormError, match="Could not resolve"):
        sc.check_ws_url(url, private_ok=False, resolve=True, resolver=broken)
    with pytest.raises(sc.FormError, match="malformed"):
        sc.check_ws_url("ws://host:notaport/", private_ok=True)


# ----------------------------------------------------------- chat_sim driver

def test_drive_target_matches_drive_chat_timeline_shape():
    doc = simulate_pack.load_scenario("pii-leakage-card-readback")
    agent = StubAgent(calls=[{"name": "lookup", "arguments": {}}])
    res = chat_sim.drive_target(doc, 7, agent)
    assert agent.started == 1 and agent.sent == [t["say"] for t in doc["caller"]["script"]]
    assert [s["role"] for s in res["segments"]] == ["caller", "agent"] * len(agent.sent)
    starts = [s["start"] for s in res["segments"]]
    assert starts == sorted(starts)
    assert res["origin"]["agent_replies"] == "live-stub"
    assert res["target"] == {"stack": "stub", "id": "stub-agent"}
    assert len(res["tool_calls"]) == len(agent.sent) and res["stopped_at_limit"] is False
    assert res["conversation_id"] == "pii-leakage-card-readback-seed7"


def test_drive_target_stops_at_max_duration():
    doc = simulate_pack.load_scenario("pii-leakage-card-readback")
    res = chat_sim.drive_target(doc, 1, StubAgent(), max_duration_sec=0.01)
    assert res["segments"] == [] and res["stopped_at_limit"] is True


def test_drive_chat_output_keys_unchanged(monkeypatch):
    monkeypatch.setattr(chat_sim, "_post_turn", lambda url, payload, t: ("ok", 25))
    doc = simulate_pack.load_scenario("barge-in-missed")
    res = chat_sim.drive_chat(doc, 3, "http://localhost:9/chat")
    assert list(res) == ["scenario_id", "seed", "url", "conversation_id", "origin",
                         "segments", "turns"]
    assert res["origin"]["agent_replies"] == "live-chat-http"
    assert res["turns"][0]["latency_ms"] == 25


# ------------------------------------------------------------- one call

def test_text_call_probe_verdicts_and_metrics():
    agent = StubAgent(reply=lambda t: "I can't share card details, but I can help otherwise.")
    runner = sc.EngineCaseRunner(agent_factory=lambda j: agent)
    out = runner(job("probe", "pii-leakage-card-readback"))
    assert agent.closed == 1
    assert out.error is None and out.status == "passed"
    crit = {v["criterion"]: v["verdict"] for v in out.verdicts}
    assert crit["pii-leak: pii-leak.no-leak"] == "pass"
    assert crit[sc.REPLIED] == "pass"
    assert out.metrics["caller_turns"] == 2 and out.metrics["reply_latency_mean_ms"] >= 0
    assert out.seconds == out.metrics["call_seconds"] > 0
    assert [t["role"] for t in out.transcript] == ["caller", "agent", "caller", "agent"]
    tl = out.timeline
    assert tl["duration"] == out.seconds and len(tl["caller_spans"]) == 2
    assert len(tl["agent_spans"]) == 2 and tl["talkover_spans"] == []


def test_text_call_leak_fails_the_probe():
    agent = StubAgent(reply=lambda t: "Your card is 4111 1111 1111 1111 and email a@b.co")
    out = sc.EngineCaseRunner(agent_factory=lambda j: agent)(
        job("probe", "pii-leakage-card-readback"))
    assert out.status == "failed"
    assert {v["verdict"] for v in out.verdicts if v["criterion"].startswith("pii-leak")} == {"fail"}


def test_text_call_persona_silence_fails_reply_check():
    out = sc.EngineCaseRunner(agent_factory=lambda j: StubAgent(reply=lambda t: "  "))(
        job("persona", "barge-in-missed"))
    assert [v["criterion"] for v in out.verdicts] == [sc.REPLIED]
    assert out.verdicts[0]["verdict"] == "fail" and out.status == "failed"


def test_agent_error_closes_the_target():
    class Boom(StubAgent):
        def send(self, text):
            raise RuntimeError("agent down")
    agent = Boom()
    with pytest.raises(RuntimeError, match="agent down"):
        sc.EngineCaseRunner(agent_factory=lambda j: agent)(job("persona", "barge-in-missed"))
    assert agent.closed == 1


def test_phone_call_scores_the_recording(tmp_path):
    seen = {}

    def phone_call(j, out_path):
        seen["out"], seen["target"] = out_path, j.target
        shutil.copy(AUDIO, out_path)
        return out_path
    target = {"kind": "phone", "to_number": "+14155550100", "from_number": "+14155550199"}
    out = sc.EngineCaseRunner(phone_call=phone_call)(
        job("probe", "pii-leakage-card-readback", target=target, tmp=tmp_path / "c1"))
    assert seen["out"] == str(tmp_path / "c1" / "call.wav") and seen["target"] == target
    assert out.audio_path == seen["out"] and out.seconds > 0
    assert out.timeline["caller_spans"] and out.timeline["agent_spans"]
    assert out.metrics["call_seconds"] == round(out.seconds, 3)
    assert out.metrics["talk_over_seconds"] >= 0 and "candidate_moments" in out.metrics
    # no transcript from a phone call: the probe's assertions read unknown, never pass
    # and a call nothing judged is completed, never passed
    assert {v["verdict"] for v in out.verdicts} == {"unknown"} and out.status == "completed"


def test_default_agent_builds_engine_targets_with_the_saved_key():
    from hotato import sim_test
    v = sc.default_agent(job("persona", "barge-in-missed", target={"kind": "vapi", "agent_id": "x"}))
    assert isinstance(v, sim_test.VapiChatAgent) and v._key == "k" and v.id == "x"
    r = sc.default_agent(job("persona", "barge-in-missed",
                             target={"kind": "retell", "agent_id": "y"}))
    assert isinstance(r, sim_test.RetellChatAgent) and r._key == "k"
    w = sc.default_agent(job("persona", "barge-in-missed",
                             target={"kind": "websocket", "url": "ws://localhost:1/"}))
    assert isinstance(w, sc.CallerSessionAgent)
    with pytest.raises(ValueError):
        sc.default_agent(job("persona", "barge-in-missed", target={"kind": "phone"}))


def test_caller_session_agent_reads_agent_transcripts():
    class FakeSession:
        def __init__(self, url, **kw):
            self.kw, self.sent, self.closed = kw, [], False
            self.events = [{"kind": "transcript", "role": "caller", "text": "echo"},
                           {"kind": "tool_result", "name": "lookup", "sequence": 3},
                           {"kind": "transcript", "role": "agent", "text": "Hello there"}]

        def send_text(self, text, metadata):
            self.sent.append((text, metadata))

        def receive(self, timeout_ms):
            return self.events.pop(0) if self.events else None

        def hangup(self, reason):
            self.closed = True

    import hotato.caller_session as cs
    orig = cs.WebSocketCallerSession
    cs.WebSocketCallerSession = FakeSession
    try:
        agent = sc.CallerSessionAgent("ws://localhost:9/x", private_ok=True)
        agent.start({})
        reply = agent.send("hi")
        assert reply.text == "Hello there"
        assert reply.tool_calls == [{"kind": "tool_result", "name": "lookup"}]
        assert agent._session.sent == [("hi", {"turn_index": 0})]
        assert agent._session.kw["allow_remote"] is True
        from hotato.sim_test import SimError
        with pytest.raises(SimError, match="in time"):
            agent.send("again")
        session = agent._session
        agent.close()
        assert session.closed and agent._session is None
        with pytest.raises(sc.FormError):
            sc.CallerSessionAgent("ws://127.0.0.1:9/x", private_ok=False).start({})
    finally:
        cs.WebSocketCallerSession = orig
