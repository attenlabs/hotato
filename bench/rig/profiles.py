"""Service profiles: which STT, LLM and TTS every stack is given in a run.

Every stack in a run gets the SAME services, reached through the stack's own
stock plugins, so what differs between stacks is the stack itself: its VAD,
endpointing, turn detection, interruption handling and audio pipeline, all at
the stack's defaults.

* ``google`` (the daily cloud run): Google Cloud Speech-to-Text and
  Text-to-Speech through each stack's Google plugin, and Gemini on Vertex AI
  through each stack's OpenAI-compatible LLM plugin (Vertex's OpenAI endpoint).
  All three are first-party Google Cloud services the project's credits cover.
* ``local`` (laptops, CI, the dry run): faster-whisper and Kokoro behind
  ``shim.py``, an Ollama model for the LLM. No network service at all.

Stdlib only. Values can be overridden by the environment variables named below,
and whatever was used is written into every call's sidecar and the results.
"""
from __future__ import annotations

import json
import os
import urllib.request
from typing import Any, Dict

PROFILES = ("google", "local")


def _env(name: str, default: str) -> str:
    return os.environ.get(name) or default


def describe(profile: str) -> Dict[str, Any]:
    """The public description of a profile (no credentials)."""
    if profile == "local":
        shim = _env("BENCH_SHIM_URL", "http://127.0.0.1:18765/v1")
        return {
            "profile": "local",
            "stt": {"provider": "faster-whisper", "model": _env("BENCH_STT_MODEL", "base.en"),
                    "via": "openai-compatible", "base_url": shim},
            "llm": {"provider": "ollama", "model": _env("BENCH_LLM_MODEL", "qwen2.5:3b"),
                    "via": "openai-compatible",
                    "base_url": _env("BENCH_OLLAMA_URL", "http://127.0.0.1:11434/v1")},
            "tts": {"provider": "kokoro-82m", "voice": _env("BENCH_TTS_VOICE", "af_heart"),
                    "via": "openai-compatible", "base_url": shim, "sample_rate": 24000},
        }
    if profile == "google":
        project = _env("GCP_PROJECT", "")
        region = _env("BENCH_VERTEX_REGION", "global")
        host = "aiplatform.googleapis.com" if region == "global" else f"{region}-aiplatform.googleapis.com"
        return {
            "profile": "google",
            "stt": {"provider": "google-cloud-speech", "model": _env("BENCH_GOOGLE_STT_MODEL", "latest_long"),
                    "language": "en-US", "location": _env("BENCH_GOOGLE_STT_LOCATION", "global")},
            "llm": {"provider": "vertex-ai", "model": _env("BENCH_LLM_MODEL", "google/gemini-2.5-flash-lite"),
                    "via": "openai-compatible",
                    "base_url": f"https://{host}/v1/projects/{project}/locations/{region}/endpoints/openapi"},
            "tts": {"provider": "google-cloud-tts",
                    "voice": _env("BENCH_GOOGLE_TTS_VOICE", "en-US-Chirp3-HD-Aoede"), "language": "en-US"},
        }
    raise ValueError(f"unknown profile {profile!r}; one of {PROFILES}")


def llm_api_key(profile: str) -> str:
    """Credential for the LLM endpoint. Never written anywhere."""
    if profile == "local":
        return "ollama"
    tok = os.environ.get("BENCH_VERTEX_TOKEN")
    if tok:
        return tok
    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 (metadata server)
        return json.loads(resp.read())["access_token"]
