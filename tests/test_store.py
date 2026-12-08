"""hotato.store: the one local SQLite results store."""

from __future__ import annotations

import sqlite3

import pytest

from hotato import store


def test_open_creates_and_migrates(tmp_path):
    path = tmp_path / "s" / "hotato.db"
    with store.open_store(str(path)) as db:
        assert db.versions() == {"core": store.schema_version()}
        tables = {r[0] for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"calls", "runs", "results", "verdicts", "judgments", "alerts",
                "schema_versions"} <= tables
    with store.open_store(str(path)) as db:  # reopening re-applies nothing
        assert db.versions() == {"core": store.schema_version()}


def test_default_path_follows_env(tmp_path, monkeypatch):
    monkeypatch.delenv(store.STORE_ENV, raising=False)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    assert store.default_path() == str(tmp_path / "hotato.db")
    monkeypatch.setenv(store.STORE_ENV, str(tmp_path / "x.db"))
    assert store.default_path() == str(tmp_path / "x.db")


def test_a_check_run_round_trips(tmp_path):
    with store.open_store(str(tmp_path / "h.db")) as db:
        call = db.add_call(platform="vapi", external_id="c1", audio_path="a.wav", tags=["prod"])
        assert db.add_call(platform="vapi", external_id="c1", agent="bot",
                           meta={"k": 1}) == call
        got = db.get_call(call)
        assert got["audio_path"] == "a.wav" and got["agent"] == "bot" and got["meta"] == {"k": 1}
        db.tag_call(call, "regression")
        assert db.calls(tag="regression")[0]["id"] == call
        assert db.calls(platform="retell") == []
        run = db.start_run("check", label="nightly")
        res = db.add_result(run, call, {"tool": "hotato", "ok": False}, kind="check", ok=False)
        db.add_verdict(res, "talk_over", passed=False, value=1.4, threshold=0.6, unit="s", at_s=12.0)
        db.finish_run(run, meta={"calls": 1})
        r = db.runs(kind="check")[0]
        assert r["status"] == "done" and r["meta"] == {"calls": 1} and r["finished_at"]
        out = db.results(call_id=call)
        assert out[0]["payload"] == {"tool": "hotato", "ok": False} and out[0]["ok"] is False
        v = db.verdicts(res)[0]
        assert (v["check_name"], v["passed"], v["value"]) == ("talk_over", False, 1.4)


def test_judgments_record_their_model(tmp_path):
    with store.open_store(str(tmp_path / "h.db")) as db:
        call = db.add_call()
        with pytest.raises(ValueError):
            db.add_judgment(rubric="task", model="", call_id=call)
        db.add_judgment(rubric="task", criterion="booked", model="qwen2.5:7b", call_id=call,
                        score=0.8, passed=True, reasoning="booked a slot")
        j = db.judgments(call_id=call)[0]
        assert j["model"] == "qwen2.5:7b" and j["passed"] is True


def test_alerts_open_and_ack(tmp_path):
    with store.open_store(str(tmp_path / "h.db")) as db:
        a = db.add_alert("talk_over_rate", "talk-over on 12% of calls", severity="critical")
        assert [x["id"] for x in db.alerts(open_only=True)] == [a]
        db.ack_alert(a)
        assert db.alerts(open_only=True) == []
        assert db.last_alert("talk_over_rate")["acked_at"]


def test_deleting_a_call_cascades(tmp_path):
    with store.open_store(str(tmp_path / "h.db")) as db:
        call = db.add_call()
        res = db.add_result(None, call, {})
        db.add_verdict(res, "dead_air", passed=True)
        db.conn.execute("DELETE FROM calls WHERE id = ?", (call,))
        assert db.results() == [] and db.verdicts(res) == []


def test_package_migrations(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_EXTRA", {})
    store.register_migrations("sim", ["CREATE TABLE sim_personas (id INTEGER PRIMARY KEY, name TEXT);"])
    path = str(tmp_path / "h.db")
    with store.open_store(path) as db:
        assert db.versions()["sim"] == 1
        db.conn.execute("INSERT INTO sim_personas(name) VALUES ('ana')")
    store.register_migrations("sim", ["CREATE TABLE sim_personas (id INTEGER PRIMARY KEY, name TEXT);",
                                      "ALTER TABLE sim_personas ADD COLUMN accent TEXT;"])
    with store.open_store(path) as db:
        assert db.versions()["sim"] == 2
        assert tuple(db.conn.execute("SELECT name, accent FROM sim_personas").fetchone()) == ("ana", None)
    with pytest.raises(ValueError):
        store.register_migrations("sim", ["CREATE TABLE other (x);"])
    with pytest.raises(ValueError):
        store.register_migrations("core", ["SELECT 1;"])


def test_a_newer_schema_is_refused(tmp_path):
    path = str(tmp_path / "h.db")
    store.open_store(path).close()
    c = sqlite3.connect(path)
    c.execute("UPDATE schema_versions SET version = 99 WHERE namespace = 'core'")
    c.commit(); c.close()
    with pytest.raises(RuntimeError, match="upgrade hotato"):
        store.open_store(path)


def test_memory_store():
    with store.open_store(":memory:") as db:
        assert db.add_call() == 1
