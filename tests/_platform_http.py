"""Offline HTTP for the platform pull tests: route ``urllib.request.urlopen``
by URL substring to a canned payload (bytes, a JSON-able object, or an
exception to raise) and record every request. Nothing touches the network;
an unrouted URL fails the test."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request

from hotato import capture as cap
from hotato._engine.audio import write_wav


class Resp:
    def __init__(self, data: bytes, status: int = 200):
        self._data = data
        self.status = status

    def read(self, size=-1):
        return self._data if size is None or size < 0 else self._data[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def install(monkeypatch, routes, seen=None):
    """``routes``: ordered ``{substring: payload}``; the longest matching key
    wins. A list payload that is a list of ``("seq", [...])`` is served in turn."""
    keys = sorted(routes, key=len, reverse=True)
    counters = {}

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        if seen is not None:
            seen.append(req)
        for key in keys:
            if key in url:
                payload = routes[key]
                if isinstance(payload, tuple) and payload and payload[0] == "seq":
                    i = counters.get(key, 0)
                    counters[key] = i + 1
                    payload = payload[1][min(i, len(payload[1]) - 1)]
                if isinstance(payload, Exception):
                    raise payload
                if not isinstance(payload, (bytes, bytearray)):
                    payload = json.dumps(payload).encode()
                return Resp(bytes(payload))
        raise AssertionError(f"unexpected URL fetched offline: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    # Public test hosts resolve to nothing here; keep the SSRF guard's resolver offline.
    monkeypatch.setattr(cap, "_resolve_host_addresses", lambda host: ["93.184.216.34"])


def http_error(url, code, body=b"nope"):
    return urllib.error.HTTPError(url, code, "err", None, io.BytesIO(body))


def wav_bytes(tmp_path, channels=2, name="x.wav", seconds=0.1, rate=8000):
    path = tmp_path / name
    write_wav(str(path), rate, [[0.0] * int(rate * seconds) for _ in range(channels)])
    return path.read_bytes()


def header(req, name):
    for k, v in req.header_items():
        if k.lower() == name.lower():
            return v
    return None
