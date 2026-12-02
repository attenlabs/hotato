#!/usr/bin/env python3
"""Local speech services behind an OpenAI-compatible API, for the ``local`` profile.

Both stacks reach these through their own stock OpenAI plugins (``base_url``),
so every stack hears the same STT and speaks with the same TTS:

* ``POST /v1/audio/transcriptions`` -- faster-whisper (``$BENCH_STT_MODEL``,
  default ``base.en``, CPU int8, beam 1, temperature 0): ``{"text": ...}``;
* ``POST /v1/audio/speech`` -- Kokoro-82M (voice ``$BENCH_TTS_VOICE``, default
  ``af_heart``): raw 24 kHz mono s16le PCM, whatever ``response_format`` asks;
* ``GET /health``.

The LLM is not served here: stacks talk to Ollama's own OpenAI endpoint.
Binds 127.0.0.1 only.

    python bench/rig/shim.py --port 18765
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import threading
import wave
from email.parser import BytesParser
from email.policy import HTTP as HTTP_POLICY
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import models  # noqa: E402

STT_MODEL = os.environ.get("BENCH_STT_MODEL", "base.en")
TTS_VOICE = os.environ.get("BENCH_TTS_VOICE", "af_heart")
TTS_RATE = 24000

_stt_lock = threading.Lock()  # one inference per model at a time
_tts_lock = threading.Lock()
_state = {}
_SENTENCE = re.compile(r"(?<=[.!?;:])\s+")


def stt():
    if "stt" not in _state:
        from faster_whisper import WhisperModel

        _state["stt"] = WhisperModel(STT_MODEL, device="cpu", compute_type="int8",
                                     cpu_threads=int(os.environ.get("BENCH_STT_THREADS", "4")))
    return _state["stt"]


def tts():
    if "tts" not in _state:
        import kokoro_onnx
        import onnxruntime as ort

        model_path, voices_path = models.kokoro_files()
        opts = ort.SessionOptions()
        # an explicit thread count: the onnxruntime default (every core) is slower on a busy host
        opts.intra_op_num_threads = int(os.environ.get("BENCH_TTS_THREADS", "12"))
        opts.inter_op_num_threads = 1
        sess = ort.InferenceSession(model_path, opts, providers=["CPUExecutionProvider"])
        _state["tts"] = kokoro_onnx.Kokoro.from_session(sess, voices_path)
    return _state["tts"]


def transcribe(wav_bytes: bytes) -> str:
    import numpy as np

    with wave.open(io.BytesIO(wav_bytes), "rb") as w:
        sr, ch = w.getframerate(), w.getnchannels()
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1)
    if sr != 16000 and pcm.size:
        n = int(round(pcm.size * 16000 / sr))
        pcm = np.interp(np.linspace(0, pcm.size - 1, n), np.arange(pcm.size), pcm).astype(np.float32)
    with _stt_lock:
        segments, _ = stt().transcribe(pcm, language="en", beam_size=1, temperature=0.0,
                                       vad_filter=False, condition_on_previous_text=False)
        return " ".join(s.text.strip() for s in segments).strip()


def speak(text: str):
    """Yield 24 kHz s16le PCM, one sentence at a time (streamed to the client)."""
    for sentence in [x for x in _SENTENCE.split(text.strip()) if x.strip()] or [" "]:
        yield _speak_one(sentence)


def _speak_one(text: str) -> bytes:
    import numpy as np

    with _tts_lock:
        samples, sr = tts().create(text, voice=TTS_VOICE, speed=1.0, lang="en-us")
    pcm = np.clip(np.asarray(samples, dtype=np.float32), -1, 1)
    if sr != TTS_RATE:
        n = int(round(pcm.size * TTS_RATE / sr))
        pcm = np.interp(np.linspace(0, pcm.size - 1, n), np.arange(pcm.size), pcm)
    return (pcm * 32767).astype("<i2").tobytes()


def _multipart_file(content_type: str, body: bytes) -> bytes:
    msg = BytesParser(policy=HTTP_POLICY).parsebytes(
        b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body)
    for part in msg.iter_parts():
        if part.get_param("name", header="content-disposition") == "file":
            return part.get_payload(decode=True)
    raise ValueError("no 'file' part in the upload")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet
        return

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/") == "/health":
            self._send(200, b'{"ok": true}', "application/json")
        else:
            self._send(404, b"{}", "application/json")

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.split("?")[0].rstrip("/")
        try:
            if path.endswith("/audio/transcriptions"):
                text = transcribe(_multipart_file(self.headers["Content-Type"], body))
                self._send(200, json.dumps({"text": text}).encode(), "application/json")
            elif path.endswith("/audio/speech"):
                req = json.loads(body or b"{}")
                self.send_response(200)
                self.send_header("Content-Type", "audio/pcm")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for chunk in speak(str(req.get("input", ""))):
                    if chunk:
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                        self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
            else:
                self._send(404, b"{}", "application/json")
        except Exception as exc:  # report, never crash the server
            self._send(500, json.dumps({"error": {"message": f"{type(exc).__name__}: {exc}"}}).encode(),
                       "application/json")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Local OpenAI-compatible STT/TTS for the bench.")
    ap.add_argument("--port", type=int, default=18765)
    args = ap.parse_args(argv)
    stt(), tts()  # load before serving, so the first call is not slower
    list(speak("Warm up."))
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"shim listening on 127.0.0.1:{args.port}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
