"""Shared fixtures for the console tests (fake vendor, receiver, recordings)."""
"""``hotato monitor``: score-on-arrival, rules, alert channels, pin.

Fully offline: the vendor side is a fake lister/fetcher (the capture adapters'
own seams) copying bundled example recordings, and every alert goes to a local
HTTP receiver on 127.0.0.1 that stands in for Slack, PagerDuty and a webhook.
"""

import json
import math
import os
import random
import shutil
import struct
import threading
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hotato import monitor as mon

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUDIO = os.path.join(ROOT, "examples", "autopsy", "audio")
BARGE = os.path.join(AUDIO, "autopsy-01-barge-in-say-do.example.wav")
DEAD = os.path.join(AUDIO, "autopsy-02-latency-dead-air.example.wav")
MONO = os.path.join(AUDIO, "autopsy-02-latency-dead-air.caller.wav")

EVENT_KEYS = ["schema", "call_id", "stack", "agent_id", "started_at",
              "duration_s", "score", "incidents", "alerts_fired",
              "report_path", "scored_at"]


def _clean_wav(path):
    sr, rng = 16000, random.Random(3)
    frames = []
    for i in range(sr * 10):
        t = i / sr

        def tone(f, on):
            if on:
                return int((0.4 * math.sin(2 * math.pi * f * t)
                            + 0.1 * rng.uniform(-1, 1)) * 32767)
            return int(rng.uniform(-1, 1) * 20)
        frames += [tone(220, 0.5 < t < 3.0 or 6.5 < t < 8.5),
                   tone(330, 3.5 < t < 6.0 or 8.9 < t < 9.8)]
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(struct.pack("<%dh" % len(frames), *frames))


class Receiver:
    """A local HTTP server recording every POST body; ``status`` is settable."""

    def __init__(self):
        self.posts = []
        self.status = 200
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.posts.append((self.path, json.loads(self.rfile.read(n))))
                self.send_response(outer.status)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def bodies(self, path):
        return [b for p, b in self.posts if p == path]

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def rx():
    r = Receiver()
    yield r
    r.close()


class FakeVendor:
    """Stands in for capture.list_calls / capture.fetch_one."""

    def __init__(self, tmp_path):
        self.calls = {}      # id -> (created, agent, wav path or Exception)
        self.fetches = []
        self.tmp = tmp_path

    def add(self, cid, created, agent, wav):
        self.calls[cid] = (created, agent, wav)

    def lister(self, stack, creds, since=None, limit=50):
        out = [{"id": c, "created": v[0], "agent_id": v[1]}
               for c, v in self.calls.items()
               if since is None or v[0] >= since]
        return sorted(out, key=lambda i: -i["created"])[:limit]

    def fetcher(self, stack, ident, creds, dest, allow_mono=False):
        self.fetches.append(ident)
        wav = self.calls[ident][2]
        if isinstance(wav, Exception):
            raise wav
        shutil.copyfile(wav, dest)
        return dest


def _rules(tmp_path, rules):
    p = tmp_path / "rules.json"
    p.write_text(json.dumps(rules))
    return str(p)


def _monitor(tmp_path, vendor, rules, dest, **kw):
    store = mon.Store(str(tmp_path / "store"))
    return mon.Monitor("vapi", store, rules, dest, lister=vendor.lister,
                       fetcher=vendor.fetcher, backfill="30d",
                       clock=kw.pop("clock", None) or (lambda: 2_000_000_000.0),
                       **kw), store


def _event(store, cid):
    with open(store.event_path(cid)) as fh:
        return json.load(fh)


# --- rules -------------------------------------------------------------------













# --- scoring, events, cursor -------------------------------------------------









# --- channels ----------------------------------------------------------------





def _pd_rule(tmp_path, cooldown):
    return mon.load_rules(_rules(tmp_path, [
        {"id": "dead-air", "when": {"metric": "dead_air_s", "op": ">=", "value": 5},
         "channels": ["pagerduty"], "cooldown_min": cooldown}]))














def _clean_path(tmp_path):
    p = str(tmp_path / "clean.wav")
    if not os.path.exists(p):
        _clean_wav(p)
    return p










# --- pin ---------------------------------------------------------------------





# --- CLI ---------------------------------------------------------------------













# --- Microsoft Teams and email -------------------------------------------------

class FakeSMTP:
    """Stands in for smtplib.SMTP: records every step and message."""

    instances = []
    fail_on = None       # a step name that raises, e.g. "login"

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.steps, self.sent = host, port, [], []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def _step(self, name, *args):
        self.steps.append((name,) + args)
        if FakeSMTP.fail_on == name:
            import smtplib
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials SMTPSEKRET")

    def ehlo(self):
        self._step("ehlo")

    def starttls(self, context=None):
        assert context is not None   # a certificate-verifying context
        self._step("starttls")

    def login(self, user, password):
        self._step("login", user, password)

    def send_message(self, msg):
        self._step("send")
        self.sent.append(msg)


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.instances, FakeSMTP.fail_on = [], None
    monkeypatch.setattr(mon.smtplib, "SMTP", FakeSMTP)
    return mon.SmtpSettings(host="smtp.example", port=2525, user="alerts",
                            password="SMTPSEKRET", sender="hotato@example.com")






















