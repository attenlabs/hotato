"""Shared fixtures for the console tests (fake vendor, receiver, recordings)."""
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

import pytest

from hotato.turn_checks import check_recording

from .monitor_fixtures import Receiver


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









# --- end to end: a session trips a rule and the alert fires ----------------------







# --- CLI -------------------------------------------------------------------------



