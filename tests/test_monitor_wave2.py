"""``hotato monitor`` for a team moving from an incumbent: every platform with a
pull module is pollable, ``--all`` polls every saved connection into one store,
the first pull takes a chosen history window (``--since``, ``--assistant``) and
is resumable and idempotent, four default rules are on without a rules file,
rules can be P95- and rate-based, and ``test-alert --preview`` replays stored
calls through the rules.

Offline: vendors are fakes at the lister / fetcher seam, or canned HTTP routed
by tests/_platform_http.py; alerts go to a local receiver on 127.0.0.1."""

from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_monitor import (  # noqa: E402
    BARGE,
    DEAD,
    MONO,
    FakeVendor,
    Receiver,
    _clean_wav,
)

from hotato import capture as cap  # noqa: E402
from hotato import cli  # noqa: E402
from hotato import connections as conns  # noqa: E402
from hotato import monitor as mon  # noqa: E402
from hotato.commands import monitor as mc  # noqa: E402
from tests import _platform_http as h  # noqa: E402

T0 = 1_999_990_000.0


@pytest.fixture
def rx():
    r = Receiver()
    yield r
    r.close()


@pytest.fixture(scope="module")
def clean_wav(tmp_path_factory):
    p = tmp_path_factory.mktemp("clean") / "clean.wav"
    _clean_wav(str(p))
    return str(p)


def _key(*parts: str) -> str:
    """A credential-shaped test value, built at runtime."""
    return "-".join(parts)


def _rules_file(tmp_path, rules, name="rules.json"):
    p = tmp_path / name
    p.write_text(json.dumps(rules))
    return str(p)


class Clock:
    def __init__(self, t=2_000_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _engine(tmp_path, rules, dest=None, clock=None):
    store = mon.Store(str(tmp_path / "store"))
    return mon.Monitor("vapi", store, rules, dest or mon.Destinations(use_env=False),
                       lister=lambda *a, **k: [], fetcher=lambda *a, **k: None,
                       clock=clock or Clock()), store


def _ev(cid, agent="a", incidents=(), score=100.0):
    return {"schema": mon.EVENT_SCHEMA, "call_id": cid, "stack": "vapi", "agent_id": agent,
            "incidents": [dict(i) for i in incidents], "score": score, "duration_s": 30.0,
            "_analyzed": True}


def _metrics(**kw):
    base = {k: None for k in mon.METRICS}
    base.update(score=100.0, incident_count=0.0, critical_count=0.0, warning_count=0.0,
                duration_s=30.0, dead_air_s=0.0, latency_gap_s=0.0, talk_over_s=0.0)
    base.update(kw)
    return base


DEAD_INC = {"type": "dead-air", "severity": "critical", "at_s": 3.0, "detail": "silence"}


# --- 1. every platform with a pull module is pollable --------------------------

def test_every_pull_module_platform_is_a_monitor_stack():
    for stack in cap.PLATFORM_MODULES:
        assert stack in mon.API_STACKS and stack in mc.MONITOR_STACKS
    listable = set(cap.LIST_STACKS)
    assert listable <= set(mon.API_STACKS)


@pytest.mark.parametrize("stack", sorted(cap.PLATFORM_MODULES))
def test_each_platform_stack_needs_its_channel_choice_then_runs(stack, tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    v = FakeVendor(tmp_path)
    v.add("p1", T0, "agent-1", BARGE)
    kw = dict(once=True, store=str(tmp_path / "s"), since="30d", lister=v.lister,
              fetcher=v.fetcher, use_default_rules=False)
    if cap.STACK_CHANNELS[stack] == "mono":
        with pytest.raises(ValueError, match="--allow-mono"):
            mon.run_monitor(stack, **kw)
    assert mon.run_monitor(stack, allow_mono=True, **kw) == 0
    with open(os.path.join(tmp_path, "s", "events", "p1.json")) as fh:
        assert json.load(fh)["stack"] == stack


def test_a_platform_module_stack_lists_and_fetches_through_its_own_api(tmp_path, monkeypatch):
    """Ultravox end to end through hotato.capture and ultravox_pull, offline."""
    monkeypatch.setenv("ULTRAVOX_API_KEY", _key("uv", "test"))
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    page = {"results": [{"callId": "uv-1", "created": "2026-12-08T10:00:00Z",
                         "agentId": "ag-1"}], "next": None}
    with open(MONO, "rb") as fh:
        wav = fh.read()
    seen = []
    h.install(monkeypatch, {"api.ultravox.ai/api/calls?": page,
                            "/api/calls/uv-1/recording": wav}, seen)
    store = str(tmp_path / "s")
    assert mon.run_monitor("ultravox", once=True, allow_mono=True, store=store,
                           since="30d", use_default_rules=False) == 0
    with open(os.path.join(store, "events", "uv-1.json")) as fh:
        ev = json.load(fh)
    assert ev["stack"] == "ultravox" and ev["agent_id"] == "ag-1" and ev["score"] is None
    assert all(h.header(r, "X-API-Key") == _key("uv", "test") for r in seen)


# --- --all: every saved connection into one store ------------------------------

class MultiVendor:
    """One FakeVendor per stack behind one lister/fetcher pair."""

    def __init__(self, tmp_path):
        self.by = {}
        self.tmp = tmp_path
        self.lists = []

    def add(self, stack, cid, created, agent, wav):
        self.by.setdefault(stack, FakeVendor(self.tmp)).add(cid, created, agent, wav)

    def lister(self, stack, creds, since=None, limit=50):
        self.lists.append((stack, since, limit))
        return self.by[stack].lister(stack, creds, since=since, limit=limit)

    def fetcher(self, stack, ident, creds, dest, allow_mono=False):
        return self.by[stack].fetcher(stack, ident, creds, dest, allow_mono=allow_mono)


def test_all_polls_every_saved_connection_with_its_own_cursor(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    conns.save("vapi", {"api_key": _key("vk", "1")})
    conns.save("retell", {"api_key": _key("rk", "1")})
    conns.save("ultravox", {"api_key": _key("uv", "1")})   # mono: left out without --allow-mono
    v = MultiVendor(tmp_path)
    v.add("vapi", "v1", T0, "va", BARGE)
    v.add("retell", "r1", T0 + 50, "ra", DEAD)
    store = str(tmp_path / "s")
    kw = dict(once=True, store=store, since="30d", lister=v.lister, fetcher=v.fetcher,
              all_connections=True, use_default_rules=False)
    assert mon.run_monitor(None, **kw) == 0
    err = capsys.readouterr().err
    assert "ultravox: left out of --all" in err and "--allow-mono" in err
    assert {s for s, _since, _l in v.lists} == {"vapi", "retell"}
    state = json.load(open(os.path.join(store, "state.json")))
    assert state["stacks"]["vapi"]["cursor"] == T0
    assert state["stacks"]["retell"]["cursor"] == T0 + 50
    assert sorted(os.listdir(os.path.join(store, "events"))) == ["r1.json", "v1.json"]
    # a second run lists each stack from its own cursor and scores nothing twice
    v.lists.clear()
    v.add("vapi", "v2", T0 + 100, "va", DEAD)
    assert mon.run_monitor(None, **kw) == 0
    assert sorted((s, since) for s, since, _l in v.lists) == [("retell", T0 + 50 - 3600),
                                                              ("vapi", T0 - 3600)]
    assert sorted(os.listdir(os.path.join(store, "events"))) == ["r1.json", "v1.json",
                                                                 "v2.json"]
    assert v.by["vapi"].fetches == ["v1", "v2"] and v.by["retell"].fetches == ["r1"]


def test_all_needs_a_saved_connection_and_excludes_stack(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    with pytest.raises(ValueError, match="no saved connection"):
        mon.run_monitor(None, once=True, store=str(tmp_path / "s"), all_connections=True)
    with pytest.raises(ValueError, match="not both"):
        mon.run_monitor("vapi", once=True, store=str(tmp_path / "s"), all_connections=True)


# --- 2. history backfill -------------------------------------------------------

def test_history_start_forms(monkeypatch):
    import time

    now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    assert mon.history_start("7d") == now - 7 * 86400
    assert mon.history_start("90d") == now - 90 * 86400
    assert mon.history_start(None) == now - 7 * 86400   # the default
    assert mon.history_start("2026-11-01") == 1_793_491_200.0
    assert mon.history_start("skip") is None
    for bad in ("soon", "2026-13-01", "2999-01-01", "7x"):
        with pytest.raises(ValueError):
            mon.history_start(bad)


def test_first_pull_takes_the_history_limit_then_the_cycle_limit(tmp_path):
    v = MultiVendor(tmp_path)
    for i in range(4):
        v.add("vapi", f"c{i}", T0 + i, "a", BARGE)
    store = mon.Store(str(tmp_path / "s"))
    m = mon.Monitor("vapi", store, [], mon.Destinations(use_env=False), lister=v.lister,
                    fetcher=v.fetcher, backfill="30d", limit=2, history_limit=500,
                    clock=Clock())
    s = m.run_cycle()
    assert v.lists[0][2] == 500 and s["scored"] == 4
    assert s["history"]["listed"] == 4 and s["history"]["since"].endswith("Z")
    m.run_cycle()
    assert v.lists[1] == ("vapi", T0 + 3 - 3600, 2)


def test_an_empty_or_filtered_first_pull_does_not_repeat_the_history(tmp_path):
    # a quiet account, or one whose calls are all filtered out by --assistant,
    # lists the history window once; later ticks list only from the cursor
    lists = []

    def empty(stack, creds, since=None, limit=50):
        lists.append((stack, since, limit))
        return []

    store = mon.Store(str(tmp_path / "empty"))
    m = mon.Monitor("vapi", store, [], mon.Destinations(use_env=False), lister=empty,
                    fetcher=None, backfill="7d", limit=2, history_limit=500,
                    clock=Clock(T0 + 1000))
    m.run_cycle()
    m.run_cycle()
    assert lists[0][2] == 500 and lists[1] == ("vapi", T0 + 1000 - 3600, 2)
    v2 = MultiVendor(tmp_path)
    v2.add("vapi", "theirs", T0 + 5, "other", BARGE)
    store2 = mon.Store(str(tmp_path / "filtered"))
    m2 = mon.Monitor("vapi", store2, [], mon.Destinations(use_env=False), lister=v2.lister,
                     fetcher=v2.fetcher, backfill="7d", limit=2, history_limit=500,
                     clock=Clock(T0 + 1000), assistants=["mine"])
    assert m2.run_cycle()["scored"] == 0
    m2.run_cycle()
    assert v2.lists[1] == ("vapi", T0 + 5 - 3600, 2)


def test_since_skip_scores_no_history(tmp_path):
    v = MultiVendor(tmp_path)
    v.add("vapi", "old", T0, "a", BARGE)
    clock = Clock(T0 + 1000)
    store = mon.Store(str(tmp_path / "s"))
    m = mon.Monitor("vapi", store, [], mon.Destinations(use_env=False), lister=v.lister,
                    fetcher=v.fetcher, backfill="skip", clock=clock)
    s = m.run_cycle()
    assert v.lists == [] and s["history"]["skipped"] and store.load_state()["cursor"] == T0 + 1000
    v.add("vapi", "new", T0 + 2000, "a", DEAD)
    assert m.run_cycle()["scored"] == 1
    assert v.by["vapi"].fetches == ["new"]


def test_assistant_filter_keeps_only_those_agents(tmp_path, capsys):
    v = MultiVendor(tmp_path)
    v.add("vapi", "keep", T0, "asst-1", BARGE)
    v.add("vapi", "other", T0 + 1, "asst-2", BARGE)
    v.add("vapi", "unnamed", T0 + 2, None, BARGE)
    store = mon.Store(str(tmp_path / "s"))
    m = mon.Monitor("vapi", store, [], mon.Destinations(use_env=False), lister=v.lister,
                    fetcher=v.fetcher, backfill="30d", assistants=["asst-1"], clock=Clock())
    m.run_cycle()
    assert v.by["vapi"].fetches == ["keep"]
    assert "1 listed vapi call(s) name no assistant" in capsys.readouterr().err
    assert store.load_state()["history"]["assistants"] == ["asst-1"]


def test_one_assistant_scopes_a_platform_list_that_takes_an_agent_id(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ELEVENLABS_API_KEY", _key("xi", "1"))
    monkeypatch.delenv("ELEVENLABS_AGENT_ID", raising=False)
    seen = []

    def lister(stack, creds, since=None, limit=50):
        seen.append(dict(creds))
        return []

    monkeypatch.setattr(cap, "list_calls", lister)
    assert mon.run_monitor("elevenlabs", once=True, allow_mono=True, store=str(tmp_path / "s"),
                           assistants=["agent-7"], use_default_rules=False,
                           fetcher=lambda *a, **k: None) == 0
    # an injected fetcher alone still resolves credentials for the real lister
    assert seen and seen[0]["agent_id"] == "agent-7"


def test_one_assistant_scores_a_cartesia_list_scoped_to_that_agent(tmp_path, monkeypatch, capsys):
    """Cartesia lists one agent's calls (agent_id is a request parameter), so its
    rows carry that agent and --assistant keeps them."""
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CARTESIA_API_KEY", _key("sk_car", "1"))
    monkeypatch.delenv("CARTESIA_AGENT_ID", raising=False)
    page = {"data": [{"id": "c1", "start_time": "2026-12-08T10:00:00Z"},
                     {"id": "c2", "start_time": "2026-12-08T10:05:00Z"}],
            "has_more": False}
    seen = []
    h.install(monkeypatch, {"api.cartesia.ai/agents/calls?": page}, seen)
    v = FakeVendor(tmp_path)
    v.add("c1", T0, None, BARGE)
    v.add("c2", T0 + 1, None, DEAD)
    store = str(tmp_path / "s")
    assert mon.run_monitor("cartesia", once=True, allow_mono=True, store=store, since="30d",
                           assistants=["A1"], use_default_rules=False,
                           fetcher=v.fetcher) == 0
    assert "agent_id=A1" in seen[0].full_url
    assert sorted(v.fetches) == ["c1", "c2"]
    assert "name no assistant" not in capsys.readouterr().err
    for cid in ("c1", "c2"):
        with open(os.path.join(store, "events", f"{cid}.json")) as fh:
            assert json.load(fh)["agent_id"] == "A1"


def test_assistant_filter_keeps_untagged_rows_of_a_list_scoped_to_it(tmp_path, capsys):
    v = FakeVendor(tmp_path)
    v.add("u1", T0, None, BARGE)
    v.add("u2", T0 + 1, None, DEAD)
    store = mon.Store(str(tmp_path / "s"))
    m = mon.Monitor("cartesia", store, [], mon.Destinations(use_env=False),
                    creds={"agent_id": "A1"}, lister=v.lister, fetcher=v.fetcher,
                    backfill="30d", assistants=["A1"], allow_mono=True, clock=Clock())
    assert m.run_cycle()["scored"] == 2
    assert sorted(v.fetches) == ["u1", "u2"]
    assert "name no assistant" not in capsys.readouterr().err
    # a list scoped to another agent is not taken as this one's
    v2 = FakeVendor(tmp_path)
    v2.add("x1", T0, None, BARGE)
    m2 = mon.Monitor("cartesia", mon.Store(str(tmp_path / "s2")), [],
                     mon.Destinations(use_env=False), creds={"agent_id": "A2"},
                     lister=v2.lister, fetcher=v2.fetcher, backfill="30d",
                     assistants=["A1"], allow_mono=True, clock=Clock())
    m2.run_cycle()
    assert v2.fetches == []
    assert "1 listed cartesia call(s) name no assistant" in capsys.readouterr().err


def test_first_pull_is_resumable_and_idempotent(tmp_path):
    from hotato import store as rstore

    v = MultiVendor(tmp_path)
    for i in range(5):
        v.add("vapi", f"c{i}", T0 + i, "a", BARGE if i % 2 else DEAD)
    real = v.fetcher
    count = {"n": 0}

    def crashing(stack, ident, creds, dest, allow_mono=False):
        count["n"] += 1
        if count["n"] == 4:
            raise KeyboardInterrupt  # the operator stops the first pull midway
        return real(stack, ident, creds, dest, allow_mono=allow_mono)

    db = rstore.open_store(str(tmp_path / "results.db"))
    kw = dict(once=True, store=str(tmp_path / "s"), since="30d", lister=v.lister,
              use_default_rules=False, results=db)
    with pytest.raises(KeyboardInterrupt):
        mon.run_monitor("vapi", fetcher=crashing, **kw)
    assert v.by["vapi"].fetches == ["c0", "c1", "c2"]
    assert mon.run_monitor("vapi", fetcher=real, **kw) == 0
    # the rerun fetched only what was not scored yet
    assert v.by["vapi"].fetches == ["c0", "c1", "c2", "c3", "c4"]
    # and running the whole history again from a lost cursor adds nothing
    os.unlink(os.path.join(tmp_path, "s", "state.json"))
    assert mon.run_monitor("vapi", fetcher=real, **kw) == 0
    assert len(v.by["vapi"].fetches) == 5
    assert len(os.listdir(os.path.join(tmp_path, "s", "events"))) == 5
    assert len(db.calls()) == 5
    db.close()


# --- 3. rate, P95 and default rules --------------------------------------------

@pytest.mark.parametrize("bad", [
    {"when": {"metric": "reply_p50_s", "stat": "p95", "op": ">", "value": 2}},
    {"when": {"metric": "reply_p50_s", "stat": "p42", "op": ">", "value": 2},
     "window": {"calls": 5}},
    {"when": {"metric": "reply_p50_s", "stat": "p95", "op": ">", "value": 2},
     "window": {"calls": 5, "min_hits": 2}},
    {"when": {"incident_type": "dead-air"}, "window": {"calls": 5, "min_rate": 0}},
    {"when": {"incident_type": "dead-air"}, "window": {"calls": 5, "min_rate": 1.5}},
    {"when": {"incident_type": "dead-air"}, "window": {"calls": 5, "min_rate": 0.5,
                                                         "min_hits": 2}},
    {"when": {"incident_type": "dead-air"}, "window": {"calls": 5, "min_rate": 0.5,
                                                         "min_calls": 9}},
    {"when": {"incident_type": "dead-air"}, "window": {"calls": 5, "min_hits": 2,
                                                         "min_calls": 3}},
    {"when": {"incident_type": "dead-air"}, "window": {"calls": 5, "nope": 1}},
])
def test_bad_rate_and_stat_rules_are_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        mon.load_rules(_rules_file(tmp_path, [dict(bad, id="r", channels=["webhook"])]))


def test_rate_and_stat_rules_normalise(tmp_path):
    rules = mon.load_rules(_rules_file(tmp_path, [
        {"id": "rate", "when": {"incident_type": "dead-air"},
         "window": {"calls": 20, "min_rate": 0.25}, "channels": ["webhook"]},
        {"id": "p95", "when": {"metric": "reply_p50_s", "stat": "p95", "op": ">", "value": 2},
         "window": {"calls": 50, "min_calls": 5}, "channels": ["webhook"]},
        {"id": "hits", "when": {"incident_type": "any"},
         "window": {"calls": 3, "min_hits": 2}, "channels": ["webhook"]}]))
    assert rules[0]["window"] == {"calls": 20, "min_rate": 0.25, "min_calls": 10}
    assert rules[1]["when"]["stat"] == "p95"
    assert rules[1]["window"] == {"calls": 50, "min_calls": 5}
    assert rules[2]["window"] == {"calls": 3, "min_hits": 2}   # unchanged shape


def test_rate_rule_waits_for_min_calls_then_fires_and_auto_resolves(tmp_path, rx):
    rules = mon.load_rules(_rules_file(tmp_path, [
        {"id": "dead-rate", "when": {"incident_type": "dead-air"},
         "window": {"calls": 4, "min_rate": 0.5, "min_calls": 4},
         "channels": ["webhook"], "cooldown_min": 10}]))
    clock = Clock()
    m, store = _engine(tmp_path, rules, mon.Destinations(webhook_url=rx.url + "/h",
                                                         use_env=False), clock)
    st = store.load_state()
    fired = []
    for i, dead in enumerate([True, True, False, True]):
        clock.t += 60
        fired.append(m._evaluate(_ev(f"c{i}", incidents=[DEAD_INC] if dead else []),
                                 _metrics(), st))
    assert fired == [[], [], [], ["dead-rate"]]   # 3 of 4 once the window is full
    (body,) = rx.bodies("/h")
    assert "in at least 50% of the last 4 calls (now 3 of 4)" in body["text"]
    # clean calls past the cooldown resolve it, with no page of their own
    for i in range(4, 8):
        clock.t += 400
        m._evaluate(_ev(f"c{i}"), _metrics(), st)
    rows = [json.loads(line) for line in open(store.alerts_path)]
    assert [r["state"] for r in rows] == ["FIRING", "RESOLVED"]


def test_p95_rule_fires_on_the_window_statistic(tmp_path, rx):
    rules = mon.load_rules(_rules_file(tmp_path, [
        {"id": "slow", "when": {"metric": "reply_p50_s", "stat": "p95", "op": ">", "value": 2.0},
         "window": {"calls": 10, "min_calls": 5}, "channels": ["webhook"]}]))
    m, store = _engine(tmp_path, rules, mon.Destinations(webhook_url=rx.url + "/h",
                                                         use_env=False))
    st = store.load_state()
    out = [m._evaluate(_ev(f"c{i}"), _metrics(reply_p50_s=r), st)
           for i, r in enumerate([0.8, 0.9, 3.5, 1.0, 1.1])]
    assert out[:4] == [[], [], [], []] and out[4] == ["slow"]
    assert "P95 of reply_p50_s over the last 10 calls > 2 (now 3.5 over 5 calls)" in \
        rx.bodies("/h")[0]["text"]
    # a call without a reply time leaves the window as it was
    assert m._evaluate(_ev("c9"), _metrics(reply_p50_s=None), st) == []
    assert len(st["rules"]["slow|a"]["values"]) == 5


def test_window_stat():
    assert mon.window_stat("p95", [1.0, 2.0, 3.0]) == 3.0
    assert mon.window_stat("p50", [1.0, 2.0, 3.0, 4.0]) == 2.0
    assert mon.window_stat("mean", [1.0, 3.0]) == 2.0
    assert mon.window_stat("max", []) is None


def test_default_rules_send_to_the_destinations_set(rx):
    none = mon.default_rules(mon.Destinations(use_env=False))
    assert [r["id"] for r in none] == ["talk-over-rate", "dead-air", "slow-reply-p95",
                                       "failed-call-rate"]
    assert all(r["channels"] == [] and r["cooldown_min"] == 60 for r in none)
    assert none[2]["when"] == {"metric": "reply_p50_s", "op": ">", "value": 2.0,
                               "stat": "p95"}
    hooked = mon.default_rules(mon.Destinations(webhook_url=rx.url, use_env=False))
    assert all(r["channels"] == ["webhook"] for r in hooked)


def test_default_rule_with_no_destination_is_recorded_once_per_cooldown(tmp_path):
    clock = Clock()
    m, store = _engine(tmp_path, mon.default_rules(mon.Destinations(use_env=False)),
                       clock=clock)
    st = store.load_state()
    fired = []
    for i in range(14):
        clock.t += 60
        fired.append(m._evaluate(_ev(f"c{i}", incidents=[DEAD_INC], score=0.0),
                                 _metrics(score=0.0, critical_count=1.0, incident_count=1.0,
                                          dead_air_s=6.0), st))
    assert all(f == [] for f in fired[:9])   # nothing before 10 calls
    assert sorted(fired[9]) == ["dead-air", "failed-call-rate"]
    assert all(f == [] for f in fired[10:])  # open, inside the hour's cooldown
    rows = [json.loads(line) for line in open(store.alerts_path)]
    assert [(r["state"], r["rule_id"]) for r in rows] == [("FIRING", "dead-air"),
                                                          ("FIRING", "failed-call-rate")]
    assert all("delivered" not in r for r in rows)


def test_run_without_rules_turns_the_defaults_on_and_off(tmp_path, monkeypatch, rx):
    seen = []
    real = mon.Monitor.__init__

    def spy(self, stack, store, rules, *a, **k):
        seen.append([r["id"] for r in rules])
        real(self, stack, store, rules, *a, **k)

    monkeypatch.setattr(mon.Monitor, "__init__", spy)
    v = FakeVendor(tmp_path)
    v.add("c", T0, "a", BARGE)
    dest = mon.Destinations(webhook_url=rx.url + "/h", use_env=False)
    kw = dict(once=True, store=str(tmp_path / "s"), since="30d", lister=v.lister,
              fetcher=v.fetcher, dest=dest)
    assert mon.run_monitor("vapi", **kw) == 0
    assert mon.run_monitor("vapi", use_default_rules=False, **kw) == 0
    assert seen == [["talk-over-rate", "dead-air", "slow-reply-p95", "failed-call-rate"], []]
    assert rx.posts == []   # one call is under every default rule's 10-call floor


def test_reply_metrics_come_from_the_autopsy_scorecard():
    result = {"incidents": [], "scorecard": {"reply_time": {"typical_sec": 0.9,
                                                            "slowest_sec": 2.4}}}
    _inc, extra = mon._event_incidents(result)
    assert extra["reply_p50_s"] == 0.9 and extra["reply_max_s"] == 2.4
    _inc, extra = mon._event_incidents({"incidents": []})
    assert extra["reply_p50_s"] is None


# --- test-alert --preview ----------------------------------------------------

def _filled_store(tmp_path, clean_wav):
    v = FakeVendor(tmp_path)
    for i, wav in enumerate([DEAD, clean_wav, DEAD, DEAD]):
        v.add(f"c{i}", T0 + 600 * i, "agent-1", wav)
    store = str(tmp_path / "s")
    assert mon.run_monitor("vapi", once=True, store=store, since="30d", lister=v.lister,
                           fetcher=v.fetcher, use_default_rules=False) == 0
    return store


def _snapshot(store):
    out = {}
    for root, _dirs, files in os.walk(store):
        for f in files:
            p = os.path.join(root, f)
            out[p] = open(p, "rb").read()
    return out


def test_preview_replays_stored_calls_and_changes_nothing(tmp_path, clean_wav, rx):
    store = _filled_store(tmp_path, clean_wav)
    before = _snapshot(store)
    rules = mon.load_rules(_rules_file(tmp_path, [
        {"id": "dead", "when": {"incident_type": "dead-air"}, "channels": ["webhook"],
         "cooldown_min": 5},
        {"id": "long-dead", "when": {"metric": "dead_air_s", "op": ">=", "value": 60},
         "channels": ["webhook"]}]))
    model = mon.preview_rules(rules, store)
    assert model["calls"] == 4
    dead, long_dead = model["rules"]
    # fires on c0, resolves on the clean c1 (10 min later, past the 5 min cooldown),
    # fires on c2, and pages again on c3 (still open, its cooldown passed)
    assert dead["calls"] == ["c0", "c2", "c3"] and dead["would_resolve"] == 1
    assert long_dead["would_fire"] == 0
    assert rx.posts == [] and _snapshot(store) == before


def test_preview_cli_with_default_rules_and_usage_errors(tmp_path, clean_wav, capsys):
    store = _filled_store(tmp_path, clean_wav)
    capsys.readouterr()
    assert cli.main(["monitor", "test-alert", "--preview", "--store", store,
                     "--format", "json"]) == 0
    model = json.loads(capsys.readouterr().out)
    assert model["kind"] == "monitor-alert-preview" and model["calls"] == 4
    assert [r["rule"] for r in model["rules"]] == ["talk-over-rate", "dead-air",
                                                   "slow-reply-p95", "failed-call-rate"]
    assert cli.main(["monitor", "test-alert", "--preview", "--store", store]) == 0
    assert "nothing sent" in capsys.readouterr().out
    assert cli.main(["monitor", "test-alert"]) == 2
    assert cli.main(["monitor", "test-alert", "--preview", "--store",
                     str(tmp_path / "none")]) == 2


# --- CLI flags (contract) ------------------------------------------------------

@pytest.mark.parametrize("flag", ["--all", "--since", "--history-limit", "--assistant",
                                  "--no-default-rules"])
def test_run_flags_are_in_help(flag, capsys):
    with pytest.raises(SystemExit):
        cli.main(["monitor", "run", "--help"])
    assert flag in capsys.readouterr().out


def test_test_alert_preview_flags_are_in_help(capsys):
    with pytest.raises(SystemExit):
        cli.main(["monitor", "test-alert", "--help"])
    out = capsys.readouterr().out
    assert "--preview" in out and "--store" in out


def test_run_needs_stack_or_all_not_both(tmp_path):
    assert cli.main(["monitor", "run", "--once", "--store", str(tmp_path / "s")]) == 2
    with pytest.raises(SystemExit) as stop:
        cli.main(["monitor", "run", "--stack", "vapi", "--all"])
    assert stop.value.code == 2


def test_cli_run_passes_history_and_assistant_flags(tmp_path, monkeypatch):
    got = {}

    def fake(stack, **kw):
        got.update(kw, stack=stack)
        return 0

    monkeypatch.setattr(mon, "run_monitor", fake)
    monkeypatch.setenv("HOTATO_STORE", str(tmp_path / "r.db"))
    assert cli.main(["monitor", "run", "--all", "--once", "--since", "2026-11-01",
                     "--history-limit", "200", "--assistant", "a1", "--assistant", "a2",
                     "--no-default-rules", "--store", str(tmp_path / "s")]) == 0
    assert got["all_connections"] is True and got["stack"] is None
    assert got["since"] == "2026-11-01" and got["history_limit"] == 200
    assert got["assistants"] == ["a1", "a2"] and got["use_default_rules"] is False


def test_bad_since_is_a_usage_error(tmp_path):
    assert cli.main(["monitor", "run", "--stack", "vapi", "--once", "--api-key", "k",
                     "--since", "last-tuesday", "--store", str(tmp_path / "s")]) == 2
