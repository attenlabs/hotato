"""``hotato monitor`` on LiveKit and Pipecat sessions.

A session folder here is laid out exactly as the integrations write it
(``HotatoReporter`` for LiveKit: ``livekit-<sha>.wav``; ``HotatoObserver`` for
Pipecat: ``session.wav``; both with ``turn-taking.json`` from the real
``check_recording`` and ``summary.txt`` last). Alerts go to a local HTTP
receiver standing in for Slack, PagerDuty and a webhook.
"""

import hashlib
import json
import os
import shutil
import time

import pytest

from hotato import cli
from hotato import monitor as mon
from hotato import monitor_sessions as ms
from hotato.turn_checks import check_recording

from .test_monitor import BARGE, DEAD, Receiver, _clean_wav


@pytest.fixture
def rx():
    r = Receiver()
    yield r
    r.close()


def _session(root, stack, name, wav_src, *, label=None, finished=None):
    """Write one finished session folder as the LiveKit reporter or the
    Pipecat observer leaves it."""
    folder = os.path.join(str(root), name)
    os.makedirs(folder, exist_ok=True)
    if stack == "livekit":
        with open(wav_src, "rb") as fh:
            wav_name = f"livekit-{hashlib.sha256(fh.read()).hexdigest()[:12]}.wav"
    else:
        wav_name = "session.wav"
    wav = os.path.join(folder, wav_name)
    shutil.copyfile(wav_src, wav)
    with open(os.path.join(folder, "events.jsonl"), "w") as fh:
        fh.write(json.dumps({"event": "agent_state_changed", "t_sec": 0.1}) + "\n")
    report = check_recording(wav, label=label)
    with open(os.path.join(folder, "turn-taking.json"), "w") as fh:
        json.dump(report.to_dict(), fh)
    summary = os.path.join(folder, "summary.txt")
    with open(summary, "w") as fh:
        fh.write(report.summary() + "\n")
    if finished is not None:
        os.utime(summary, (finished, finished))
    return folder, report


def _rules(tmp_path, rules):
    p = tmp_path / "rules.json"
    p.write_text(json.dumps(rules))
    return str(p)


def _events(store_dir):
    d = os.path.join(store_dir, "events")
    out = {}
    for f in sorted(os.listdir(d)):
        with open(os.path.join(d, f)) as fh:
            ev = json.load(fh)
        out[ev["call_id"]] = ev
    return out


# --- the adapter ---------------------------------------------------------------

def test_find_sessions_reads_finished_folders_per_stack(tmp_path):
    now = time.time()
    lk, lk_rep = _session(tmp_path, "livekit", "livekit-20261202T100000Z", DEAD,
                          finished=now - 60)
    pc, pc_rep = _session(tmp_path, "pipecat", "pipecat-20261202T100100Z", BARGE,
                          label="support-bot", finished=now - 30)
    os.makedirs(tmp_path / "running")
    shutil.copyfile(DEAD, tmp_path / "running" / "session.wav")  # no summary yet
    (tmp_path / "stray.txt").write_text("not a session")

    (lk_item,) = ms.find_sessions(str(tmp_path), "livekit")
    (pc_item,) = ms.find_sessions(str(tmp_path), "pipecat")
    wav_sha = lk_item["_wav"].rsplit("livekit-", 1)[1][:12]
    assert lk_item["id"] == f"livekit-20261202T100000Z-{wav_sha}"
    assert lk_item["agent_id"] is None
    assert lk_item["created"] == pytest.approx(now - 60, abs=1)
    assert lk_item["started"] == pytest.approx(now - 60 - lk_rep.duration_sec, abs=1)
    with open(os.path.join(pc, "session.wav"), "rb") as fh:
        sha = hashlib.sha256(fh.read()).hexdigest()[:12]
    assert pc_item["id"] == f"pipecat-20261202T100100Z-{sha}"
    assert pc_item["agent_id"] == "support-bot"
    # the cursor window
    assert ms.find_sessions(str(tmp_path), "livekit", since=now - 10) == []
    with pytest.raises(ValueError):
        ms.find_sessions(str(tmp_path), "vapi")


def test_reused_label_folder_is_a_new_session_each_time(tmp_path):
    folder, _ = _session(tmp_path, "pipecat", "my-agent", DEAD, label="my-agent",
                         finished=time.time() - 100)
    (first,) = ms.find_sessions(str(tmp_path), "pipecat")
    _session(tmp_path, "pipecat", "my-agent", BARGE, label="my-agent")
    (second,) = ms.find_sessions(str(tmp_path), "pipecat")
    assert first["id"] != second["id"] and second["created"] > first["created"]


def test_livekit_folder_with_older_recordings_uses_the_one_the_report_scored(tmp_path):
    folder, _ = _session(tmp_path, "livekit", "lk", DEAD, finished=time.time() - 100)
    old = [f for f in os.listdir(folder) if f.endswith(".wav")]
    _session(tmp_path, "livekit", "lk", BARGE)
    (item,) = ms.find_sessions(str(tmp_path), "livekit")
    assert os.path.basename(item["_wav"]) not in old
    assert len([f for f in os.listdir(folder) if f.endswith(".wav")]) == 2


def test_source_refuses_a_missing_folder(tmp_path):
    with pytest.raises(ValueError, match="not a folder"):
        ms.SessionSource(str(tmp_path / "nope"))


# --- end to end: a session trips a rule and the alert fires ----------------------

@pytest.mark.parametrize("stack, wav", [("livekit", DEAD), ("pipecat", DEAD)])
def test_session_trips_rule_and_every_channel_fires(tmp_path, rx, stack, wav):
    sessions = tmp_path / "hotato-output"
    _session(sessions, stack, f"{stack}-20261202T100000Z", wav, label="agent-7")
    rp = _rules(tmp_path, [
        {"id": "dead-air", "when": {"metric": "dead_air_s", "op": ">=", "value": 5},
         "channels": ["slack", "pagerduty", "webhook"]},
        {"id": "low-score", "when": {"metric": "score", "op": "<", "value": 60},
         "channels": ["webhook"]},
    ])
    store = str(tmp_path / "store")
    dest = mon.Destinations(slack_url=rx.url + "/slack", webhook_url=rx.url + "/hook",
                            pagerduty_key="KEY", pagerduty_url=rx.url + "/pd")
    rc = mon.run_monitor(stack, once=True, rules_path=rp, store=store, since="1h",
                         dest=dest, sessions=str(sessions))
    assert rc == 0
    (ev,) = _events(store).values()
    assert ev["stack"] == stack and ev["agent_id"] == "agent-7"
    assert ev["score"] == 0.0 and any(i["type"] == "dead-air" for i in ev["incidents"])
    assert sorted(ev["alerts_fired"]) == ["dead-air", "low-score"]
    assert ev["started_at"] and ev["report_path"].endswith(".html")
    (slack,) = rx.bodies("/slack")
    assert ev["call_id"] in slack["text"]
    (pd,) = rx.bodies("/pd")
    assert pd["event_action"] == "trigger" and pd["dedup_key"] == "hotato-dead-air-agent-7"
    hooks = rx.bodies("/hook")
    assert len(hooks) == 2 and {h["stack"] for h in hooks} == {stack}
    # the recording was kept, so the call can be pinned like a Vapi call
    assert os.listdir(os.path.join(store, "audio")) == [
        f"{stack}__{ev['call_id']}.wav"]

    # a second cycle scores nothing again and sends nothing again
    rx.posts.clear()
    assert mon.run_monitor(stack, once=True, rules_path=rp, store=store, dest=dest,
                           sessions=str(sessions)) == 0
    assert rx.posts == [] and len(_events(store)) == 1


def test_clean_session_sends_nothing_and_resolves(tmp_path, rx):
    sessions = tmp_path / "out"
    _session(sessions, "pipecat", "a", DEAD, label="bot", finished=time.time() - 30)
    clean = str(tmp_path / "clean.wav")
    _clean_wav(clean)
    _session(sessions, "pipecat", "b", clean, label="bot")
    rp = _rules(tmp_path, [{"id": "dead-air",
                            "when": {"incident_type": "dead-air",
                                     "severity_at_least": "critical"},
                            "channels": ["pagerduty"], "cooldown_min": 0}])
    dest = mon.Destinations(pagerduty_key="KEY", pagerduty_url=rx.url + "/pd")
    assert mon.run_monitor("pipecat", once=True, rules_path=rp, store=str(tmp_path / "s"),
                           dest=dest, sessions=str(sessions)) == 0
    trig, res = rx.bodies("/pd")
    assert trig["event_action"] == "trigger" and res["event_action"] == "resolve"


def test_pin_a_monitored_session(tmp_path, capsys):
    sessions = tmp_path / "out"
    _session(sessions, "livekit", "lk", BARGE)
    store = str(tmp_path / "store")
    assert mon.run_monitor("livekit", once=True, store=store, sessions=str(sessions)) == 0
    (cid,) = _events(store)
    rc = cli.main(["monitor", "pin", cid, "--store", store, "--out", str(tmp_path / "c")])
    assert rc == 0 and os.listdir(tmp_path / "c")


# --- CLI -------------------------------------------------------------------------

def test_cli_run_livekit_sessions(tmp_path, rx, capsys):
    sessions = tmp_path / "hotato-output"
    _session(sessions, "livekit", "lk", DEAD)
    rp = _rules(tmp_path, [{"id": "r", "when": {"metric": "score", "op": "<", "value": 90},
                            "channels": ["webhook"]}])
    rc = cli.main(["monitor", "run", "--stack", "livekit", "--sessions", str(sessions),
                   "--once", "--rules", rp, "--store", str(tmp_path / "s"),
                   "--webhook-url", rx.url + "/h"])
    assert rc == 0 and len(rx.bodies("/h")) == 1
    assert "1 scored" in capsys.readouterr().out


def test_cli_session_stack_needs_sessions_and_vendor_stack_refuses_it(tmp_path, capsys):
    assert cli.main(["monitor", "run", "--stack", "pipecat", "--once",
                     "--store", str(tmp_path / "s")]) == 2
    assert "--sessions" in capsys.readouterr().err
    assert cli.main(["monitor", "run", "--stack", "vapi", "--once", "--api-key", "k",
                     "--sessions", str(tmp_path), "--store", str(tmp_path / "s")]) == 2
    assert "--sessions is for" in capsys.readouterr().err
