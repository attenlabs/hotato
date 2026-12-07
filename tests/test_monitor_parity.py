"""Monitor and stack parity: the list stacks in ``monitor run``, the drift
rule, the alert log, ``monitor trends`` / ``alerts`` / ``promote``, the
workspace ``/monitor`` and ``/alerts`` views, and ``<stack> health`` for
twilio, telnyx, elevenlabs and cartesia. Vendors are faked at the lister /
fetcher / ``capture.pull`` seam; nothing leaves the machine."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_monitor import BARGE, DEAD, MONO, FakeVendor, Receiver, _clean_wav  # noqa: E402

from hotato import capture as cap
from hotato import cli, healthcmd
from hotato import monitor as mon
from hotato import monitor_trends as trends

T0 = 1_999_990_000.0
DAY = time.strftime("%Y-%m-%d", time.gmtime(T0))


@pytest.fixture(scope="module")
def clean_wav(tmp_path_factory):
    p = tmp_path_factory.mktemp("clean") / "clean.wav"
    _clean_wav(str(p))
    return str(p)


def _rules(tmp_path, rules):
    p = tmp_path / "rules.json"
    p.write_text(json.dumps(rules))
    return mon.load_rules(str(p))


def _mk(tmp_path, vendor, rules, dest=None, stack="vapi", **kw):
    store = mon.Store(str(tmp_path / "store"))
    m = mon.Monitor(stack, store, rules, dest or mon.Destinations(),
                    lister=vendor.lister, fetcher=vendor.fetcher,
                    backfill="30d", clock=lambda: 2_000_000_000.0, **kw)
    return m, store


DRIFT_RULE = {"id": "drop", "channels": ["webhook"],
              "when": {"drift": {"metric": "score", "baseline_calls": 3,
                                 "recent_calls": 2, "delta": -20}}}


# --- drift rule ----------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    {"metric": "score", "baseline_calls": 3, "recent_calls": 2},
    {"metric": "score", "baseline_calls": 3, "recent_calls": 2, "delta": 5,
     "delta_pct": 5},
    {"metric": "score", "baseline_calls": 0, "recent_calls": 2, "delta": -5},
    {"metric": "nope", "baseline_calls": 3, "recent_calls": 2, "delta": -5},
    {"metric": "score", "baseline_calls": 3, "recent_calls": 2, "delta": 0},
    {"metric": "score", "baseline_calls": 3, "recent_calls": 2, "delta": -5,
     "extra": 1},
])
def test_bad_drift_rules_are_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        _rules(tmp_path, [{"id": "d", "channels": ["webhook"],
                           "when": {"drift": bad}}])


def test_drift_rule_refuses_a_window(tmp_path):
    with pytest.raises(ValueError):
        _rules(tmp_path, [dict(DRIFT_RULE, window={"calls": 3, "min_hits": 2})])


def test_drift_is_inconclusive_then_fires_then_resolves(tmp_path, clean_wav):
    v = FakeVendor(tmp_path)
    rx = Receiver()
    try:
        m, store = _mk(tmp_path, v, _rules(tmp_path, [dict(DRIFT_RULE, cooldown_min=0)]),
                       mon.Destinations(webhook_url=rx.url + "/h"))
        for i in range(3):
            v.add(f"ok{i}", T0 + i, "agent-a", clean_wav)
        m.run_cycle()
        st = store.load_state()["rules"]["drop|agent-a"]["drift"]
        assert st["status"] == "INCONCLUSIVE"
        assert (st["n_baseline"], st["n_recent"]) == (1, 2)
        assert rx.bodies("/h") == []

        v.add("bad0", T0 + 10, "agent-a", BARGE)
        v.add("bad1", T0 + 11, "agent-a", DEAD)
        m.run_cycle()
        st = store.load_state()["rules"]["drop|agent-a"]
        assert st["drift"]["status"] == "DRIFTING"
        assert st["drift"]["baseline_mean"] == 100.0
        assert st["drift"]["recent_mean"] == 0.0
        assert st["open"] is True
        assert len(rx.bodies("/h")) == 1

        v.add("ok9", T0 + 20, "agent-a", clean_wav)
        m.run_cycle()
        st = store.load_state()["rules"]["drop|agent-a"]
        assert st["drift"]["status"] == "STEADY" and st["open"] is False

        rows = trends.read_alert_log(store.root)
        assert [r["state"] for r in rows] == ["FIRING", "RESOLVED"]
        assert rows[0]["rule_id"] == "drop" and rows[0]["call_id"] == "bad1"
        assert rows[0]["delivered"] is True
        assert rows[1]["call_id"] == "ok9"
        raw = open(store.alerts_path, encoding="utf-8").read()
        assert rx.url not in raw  # destinations never land in the log

        # the event schema is unchanged by drift bookkeeping
        ev = json.load(open(store.event_path("bad1")))
        assert sorted(ev) == sorted([
            "schema", "call_id", "stack", "agent_id", "started_at",
            "duration_s", "score", "incidents", "alerts_fired",
            "report_path", "scored_at"])
    finally:
        rx.close()


# --- trends and alerts CLI ---------------------------------------------------

def _seed_store(tmp_path, clean_wav):
    v = FakeVendor(tmp_path)
    v.add("ok0", T0, "agent-a", clean_wav)
    v.add("b1", T0 + 1, "agent-a", BARGE)
    v.add("d1", T0 + 2, "agent-b", DEAD)
    v.add("m1", T0 + 3, "agent-a", MONO)
    rules = _rules(tmp_path, [
        {"id": "crit", "channels": ["webhook"],
         "when": {"metric": "critical_count", "op": ">=", "value": 1}}])
    rx = Receiver()
    try:
        m, store = _mk(tmp_path, v, rules,
                       mon.Destinations(webhook_url=rx.url), allow_mono=True)
        m.run_cycle()
    finally:
        rx.close()
    return store


def test_trends_and_alerts_cli(tmp_path, clean_wav, capsys):
    store = _seed_store(tmp_path, clean_wav)
    assert cli.main(["monitor", "trends", "--store", store.root, "--end", DAY,
                     "--days", "3", "--format", "json"]) == 0
    t = json.loads(capsys.readouterr().out)
    assert [d["has_data"] for d in t["days"]] == [False, False, True]
    assert t["days"][0]["calls"] is None  # no data, never 0
    today = t["days"][-1]
    assert today["calls"] == 4 and today["dual_scored"] == 3
    assert today["voice_stability_score"] == pytest.approx(33.3, abs=0.1)
    assert cli.main(["monitor", "trends", "--store", store.root, "--end", DAY,
                     "--days", "3"]) == 0
    assert "no data" in capsys.readouterr().out

    assert cli.main(["monitor", "alerts", "--store", store.root,
                     "--format", "json"]) == 0
    a = json.loads(capsys.readouterr().out)
    assert a["total"] >= 2 and a["transitions"][0]["state"] == "FIRING"
    assert {o["agent_id"] for o in a["open"]} >= {"agent-b"}
    assert cli.main(["monitor", "alerts", "--store", store.root,
                     "--state", "resolved", "--format", "json"]) == 0
    assert all(r["state"] == "RESOLVED"
               for r in json.loads(capsys.readouterr().out)["transitions"])


def test_trends_and_alerts_refuse_bad_input(tmp_path, clean_wav, capsys):
    assert cli.main(["monitor", "trends", "--store", str(tmp_path / "x")]) == 2
    store = _seed_store(tmp_path, clean_wav)
    assert cli.main(["monitor", "trends", "--store", store.root,
                     "--days", "0"]) == 2
    assert cli.main(["monitor", "trends", "--store", store.root,
                     "--end", "nope"]) == 2
    assert cli.main(["monitor", "alerts", "--store", store.root,
                     "--limit", "x"]) == 2


# --- promote -----------------------------------------------------------------

def test_promote_dry_run_then_pins_then_rerun_is_idempotent(
        tmp_path, clean_wav, monkeypatch, capsys):
    monkeypatch.setenv("HOTATO_ATTEST_KEY", "promote-test-key")
    store = _seed_store(tmp_path, clean_wav)
    out = tmp_path / "contracts"
    assert cli.main(["monitor", "promote", "--store", store.root, "--out",
                     str(out), "--dry-run", "--format", "json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["counts"]["would-pin"] == len(dry["clusters"]) == 1
    assert dry["clusters"][0]["cluster"] == "agent-a/barge-in"
    reasons = {s["call_id"]: s["reason"] for s in dry["skipped_calls"]}
    assert "mono" in reasons["m1"]
    assert "dead-air" in reasons["d1"] and "barge-in" in reasons["d1"]
    assert not out.exists()  # a dry run writes nothing

    assert cli.main(["monitor", "promote", "--store", store.root, "--out",
                     str(out), "--format", "json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["counts"]["pinned"] == len(first["clusters"])
    index = json.load(open(out / mon.PROMOTE_INDEX))
    assert set(index["clusters"]) == {c["cluster"] for c in first["clusters"]}

    before = sorted(os.listdir(out))
    assert cli.main(["monitor", "promote", "--store", store.root, "--out",
                     str(out)]) == 0
    text = capsys.readouterr().out
    assert "already pinned" in text and "hotato prove --contracts" in text
    assert sorted(os.listdir(out)) == before


def test_promote_refuses_a_non_store(tmp_path, capsys):
    assert cli.main(["monitor", "promote", "--store", str(tmp_path)]) == 2


# --- list stacks in monitor run ----------------------------------------------

def test_twilio_and_telnyx_monitor_score_dual_channel_calls(tmp_path):
    for stack in ("twilio", "telnyx"):
        v = FakeVendor(tmp_path / stack)
        v.add("CA1", T0, None, BARGE)
        m, store = _mk(tmp_path / stack, v, [], stack=stack)
        s = m.run_cycle()
        assert s["scored"] == 1
        ev = json.load(open(store.event_path("CA1")))
        assert ev["stack"] == stack and ev["score"] == 0.0


def test_cartesia_monitor_is_mono_best_effort(tmp_path):
    v = FakeVendor(tmp_path)
    v.add("c1", T0, "agent-x", MONO)
    m, store = _mk(tmp_path, v, [], stack="cartesia", allow_mono=True)
    assert m.run_cycle()["scored"] == 1
    ev = json.load(open(store.event_path("c1")))
    assert ev["stack"] == "cartesia" and ev["score"] is None


@pytest.mark.parametrize("stack", ["elevenlabs", "cartesia", "bland",
                                   "synthflow", "millis"])
def test_mono_stacks_need_allow_mono(tmp_path, stack, capsys):
    assert cli.main(["monitor", "run", "--stack", stack, "--once", "--store",
                     str(tmp_path / "s")]) == 2
    assert "--allow-mono" in capsys.readouterr().err


def test_list_stack_credentials_are_actionable(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    for env in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "CARTESIA_API_KEY",
                "CARTESIA_AGENT_ID"):
        monkeypatch.delenv(env, raising=False)
    assert cli.main(["monitor", "run", "--stack", "twilio", "--once",
                     "--store", str(tmp_path / "s")]) == 2
    err = capsys.readouterr().err
    assert "TWILIO_ACCOUNT_SID" in err and "--auth-token" in err
    assert cli.main(["monitor", "run", "--stack", "cartesia", "--once",
                     "--allow-mono", "--api-key", "k",
                     "--store", str(tmp_path / "s")]) == 2
    assert "--agent-id" in capsys.readouterr().err


def test_twilio_flags_reach_the_lister(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    seen = {}

    def fake_list(stack, creds, since=None, limit=50):
        seen.update(stack=stack, creds=dict(creds))
        return []

    monkeypatch.setattr(cap, "list_calls", fake_list)
    assert cli.main(["monitor", "run", "--stack", "twilio", "--once",
                     "--account-sid", "AC1", "--auth-token", "tok",
                     "--store", str(tmp_path / "s")]) == 0
    assert seen["stack"] == "twilio"
    assert seen["creds"]["account_sid"] == "AC1"
    assert seen["creds"]["auth_token"] == "tok"
    assert "tok" not in capsys.readouterr().out


# --- <stack> health for the four new stacks ----------------------------------

def _fake_pull(wav, seen):
    def pull(s, creds, *, out_dir, ids=None, since=None, limit=50,
             allow_mono=False, log=None):
        seen.update(stack=s, allow_mono=allow_mono, creds=dict(creds), ids=ids)
        os.makedirs(out_dir, exist_ok=True)
        p = os.path.join(out_dir, f"{s}__x1.wav")
        with open(wav, "rb") as src, open(p, "wb") as fh:
            fh.write(src.read())
        return {"stack": s, "out_dir": out_dir, "listed": 1,
                "pulled": [{"id": "x1", "path": p}], "skipped": []}
    return pull


def test_health_stacks_cover_nine():
    assert set(healthcmd.HEALTH_STACKS) == {
        "vapi", "retell", "bland", "synthflow", "millis", "twilio", "telnyx",
        "elevenlabs", "cartesia"}
    assert set(healthcmd.HEALTH_LABELS) == set(healthcmd.HEALTH_STACKS)


@pytest.mark.parametrize("stack,argv,mono", [
    ("twilio", ["--account-sid", "AC1", "--auth-token", "t"], False),
    ("telnyx", ["--api-key", "k"], False),
    ("elevenlabs", ["--api-key", "k"], True),
    ("cartesia", ["--api-key", "k", "--agent-id", "ag"], True),
])
def test_health_for_new_stacks(stack, argv, mono, monkeypatch, tmp_path,
                               capsys):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    seen = {}
    monkeypatch.setattr(cap, "pull", _fake_pull(MONO if mono else BARGE, seen))
    assert cli.main([stack, "health"] + argv) == 0
    out = capsys.readouterr().out
    assert seen["stack"] == stack and seen["allow_mono"] is mono
    assert f"hotato {stack} health: pulled 1 of 1 listed call" in out
    if mono:
        assert "Best-effort mono observations: 1 call" in out
        assert "Voice Stability Score" not in out
    else:
        assert "Voice Stability Score" in out
    if stack == "twilio":
        assert seen["creds"] == {"account_sid": "AC1", "auth_token": "t"}
    if stack == "cartesia":
        assert seen["creds"]["agent_id"] == "ag"


def test_cartesia_health_needs_an_agent_unless_call_ids(monkeypatch, tmp_path,
                                                        capsys):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CARTESIA_AGENT_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["cartesia", "health", "--api-key", "k"]) == 2
    assert "agent" in capsys.readouterr().err.lower()
    seen = {}
    monkeypatch.setattr(cap, "pull", _fake_pull(MONO, seen))
    assert cli.main(["cartesia", "health", "--api-key", "k",
                     "--call-id", "x1"]) == 0
    assert seen["ids"] == ["x1"]


def test_twilio_health_missing_credentials_is_actionable(monkeypatch, tmp_path,
                                                         capsys):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    assert cli.main(["twilio", "health"]) == 2
    err = capsys.readouterr().err
    assert "TWILIO_ACCOUNT_SID" in err and "hotato connect twilio" in err


# --- workspace views -----------------------------------------------------------

_TOKEN = "tok_monitor_TEST_0123456789"


def _req(base, path):
    req = urllib.request.Request(base + path)
    req.add_header("Authorization", "Bearer " + _TOKEN)
    try:
        resp = urllib.request.urlopen(req, timeout=10)
        return resp.getcode(), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


@pytest.fixture()
def served(tmp_path, clean_wav):
    from hotato.fleet.registry import Registry
    from hotato.serve import build_server
    from hotato.serve.app import ServeContext
    from hotato.serve.security import AuditLog, SessionStore

    store = _seed_store(tmp_path, clean_wav)
    home = str(tmp_path / "fleet")
    os.makedirs(home)
    Registry(home=home).close()
    state_dir = os.path.join(home, "serve", "default")
    os.makedirs(state_dir)
    ctx = ServeContext(
        home=home, workspace="default",
        store_root=os.path.join(home, "artifacts"), token=_TOKEN,
        state_dir=state_dir, audit=AuditLog(os.path.join(state_dir, "a.jsonl")),
        sessions=SessionStore(), bind_host="127.0.0.1",
        monitor_store=store.root)
    server = build_server(ctx, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield "http://127.0.0.1:%d" % server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def test_serve_monitor_and_alerts_views(served):
    code, body = _req(served, f"/monitor?format=json&end={DAY}&days=2")
    assert code == 200
    m = json.loads(body)
    assert m["configured"] is True and m["days"][-1]["calls"] == 4
    code, html = _req(served, f"/monitor?end={DAY}&days=2")
    assert code == 200 and "Monitor" in html

    code, body = _req(served, "/alerts?format=json")
    assert code == 200
    a = json.loads(body)
    assert a["production"] == {"configured": False}
    assert a["monitor"]["configured"] is True and a["monitor"]["total"] >= 2
    code, html = _req(served, "/alerts")
    assert code == 200 and "crit" in html

    assert _req(served, "/monitor?format=json&days=abc")[0] == 400
    assert _req(served, "/alerts?format=json&limit=0")[0] == 400
