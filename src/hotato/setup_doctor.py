"""``hotato doctor`` and ``hotato models``: is this machine ready for the commands you want?

``doctor`` reads, never writes: the Python version, the results store path, the local
model server (the same lookup :mod:`hotato.llm` uses), the extras each registered
command needs, the external tools some commands start, and the model weights already
in the local cache. ``doctor --for judge`` makes the checks that command needs
binding: exit 1 if one is missing, with the line that fixes it.

``models pull`` fetches weights on your command only: a model into your local Ollama,
the Kokoro voices, or a Whisper size. Nothing here runs on its own.
Standard library only; the libraries a pull needs are imported inside it.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = "hotato.doctor.v1"

#: Commands that need a local model server (they call hotato.llm).
LLM_COMMANDS = frozenset({"judge", "generate", "scenario", "redteam", "improve"})

#: External programs a command starts as a separate process: name -> (commands, how to get it).
TOOLS = {
    "piper": (("simulate",), "Piper voices for --tts piper: https://github.com/rhasspy/piper"),
    "sipp": (("load",), "SIPp for SIP load tests: your package manager (apt install sip-tester)"),
    "ffmpeg": (("simulate", "judge"), "ffmpeg: your package manager"),
}

KOKORO_REPO = "hexgrad/Kokoro-82M"
WHISPER_REPO = "Systran/faster-whisper-{size}"
WHISPER_SIZES = ("tiny", "base", "small", "medium", "large-v3")
OFFLINE_HINT = "set HF_HUB_OFFLINE=1 to run without the network once the weights are cached"


def _check(name: str, status: str, detail: str, fix: str = "") -> Dict[str, str]:
    return {"name": name, "status": status, "detail": detail, "fix": fix}


def hf_cache() -> str:
    """The Hugging Face hub cache Kokoro and faster-whisper download into."""
    if os.environ.get("HF_HUB_CACHE"):
        return os.path.expanduser(os.environ["HF_HUB_CACHE"])
    home = os.environ.get("HF_HOME") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache"),
        "huggingface")
    return os.path.join(os.path.expanduser(home), "hub")


def cached(repo: str) -> Optional[str]:
    """The cache folder of a downloaded repo with at least one snapshot, else None."""
    path = os.path.join(hf_cache(), "models--" + repo.replace("/", "--"))
    snaps = os.path.join(path, "snapshots")
    return path if os.path.isdir(snaps) and os.listdir(snaps) else None


ALLOW_DOWNLOAD_ENV = "HOTATO_ALLOW_MODEL_DOWNLOAD"


def require_weights(repo: str, how: str) -> None:
    """Refuse a first-use weight download that nobody asked for.

    Weights already in the Hugging Face cache load offline. When they are not,
    the run stops and names how to fetch them (``how``, e.g. ``hotato models
    pull kokoro``) instead of reaching the network on its own.
    ``HOTATO_ALLOW_MODEL_DOWNLOAD=1`` allows the download on first use.
    A local checkpoint (an existing file or folder) loads without a download."""
    if os.environ.get(ALLOW_DOWNLOAD_ENV) == "1" or cached(repo):
        return
    if os.path.exists(os.path.expanduser(repo)):
        return
    raise ValueError(
        f"the weights {repo} are not downloaded, and hotato does not fetch weights "
        f"on its own. Fetch them with: {how} (or set {ALLOW_DOWNLOAD_ENV}=1 to "
        "allow the download on first use)")


def _writable_dir(path: str) -> bool:
    d = os.path.dirname(os.path.abspath(path))
    while d and not os.path.exists(d):
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return os.path.isdir(d) and os.access(d, os.W_OK)


LLM_CHECK_TIMEOUT = 2.0  # seconds; a local server answers its model list at once


def _llm_check(required: bool) -> Dict[str, str]:
    from . import llm

    try:
        c = llm.client()
        url = c.endpoint()
        model = c.model()
        if c.cfg.model:
            # a configured model name is taken as given, so model() never asked
            # the server: check it answers, or `--for judge` would promise a
            # judge that cannot run
            c.models(timeout=LLM_CHECK_TIMEOUT)
    except (llm.LLMUnavailable, llm.LLMError, ValueError) as exc:
        return _check("local model", "missing" if required else "off", str(exc), llm.HOW_TO_START)
    return _check("local model", "ok", f"{model} at {url}")


def run_checks(for_commands: Iterable[str] = (), commands=None) -> Dict[str, Any]:
    """-> the doctor envelope. ``for_commands`` makes those commands' needs binding."""
    from . import store

    wanted = set(for_commands)
    if commands is None:
        from . import commands as _commands
        commands = _commands.discover()
    by_name = {c.name: c for c in commands}
    unknown = sorted(wanted - set(by_name) - {"check", "scan", "pin", "prove", "init"})
    if unknown:
        raise ValueError("doctor --for: no command named %s" % ", ".join(unknown))

    checks: List[Dict[str, str]] = []
    v = sys.version_info
    checks.append(_check("python", "ok", "%d.%d.%d" % v[:3],
                         "" if v >= (3, 10) else "Kokoro voices and the Pipecat caller need Python 3.10+"))
    path = store.default_path()
    checks.append(_check("results store", "ok" if _writable_dir(path) else "missing", path,
                         "" if _writable_dir(path) else "set HOTATO_STORE to a writable file path"))
    checks.append(_llm_check(bool(wanted & LLM_COMMANDS)))

    for c in sorted(by_name.values(), key=lambda c: c.name):
        if not c.requires:
            continue
        gone = c.missing()
        how = "pip install 'hotato[%s]'" % c.extra if c.extra else "pip install " + " ".join(gone)
        if gone:
            checks.append(_check("hotato " + c.name, "missing" if c.name in wanted else "off",
                                 "needs " + ", ".join(gone), how))
        else:
            checks.append(_check("hotato " + c.name, "ok", "extra installed"))

    for tool, (users, how) in sorted(TOOLS.items()):
        where = shutil.which(tool)
        # optional per run (--tts piper, a SIP load test), so never binding
        checks.append(_check(tool, "ok" if where else "off",
                             where or "not on PATH (some %s runs use it)" % ", ".join(users),
                             "" if where else how))

    kok = cached(KOKORO_REPO)
    checks.append(_check("kokoro voices", "ok" if kok else "off", kok or "not downloaded",
                         "" if kok else "hotato models pull kokoro"))
    sizes = [s for s in WHISPER_SIZES if cached(WHISPER_REPO.format(size=s))]
    checks.append(_check("whisper models", "ok" if sizes else "off",
                         ", ".join(sizes) if sizes else "not downloaded",
                         "" if sizes else "hotato models pull whisper:small"))

    ok = not any(c["status"] == "missing" for c in checks)
    return {"schema": SCHEMA, "ok": ok, "for": sorted(wanted), "checks": checks}


def render_text(env: Dict[str, Any]) -> str:
    mark = {"ok": "ok", "missing": "MISSING", "off": "-"}
    width = max(len(c["name"]) for c in env["checks"])
    lines = []
    for c in env["checks"]:
        line = "%-7s %-*s  %s" % (mark[c["status"]], width, c["name"], c["detail"])
        if c["fix"] and c["status"] != "ok":
            line += "\n%s %s  -> %s" % (" " * 7, " " * width, c["fix"])
        lines.append(line)
    if env["for"]:
        lines.append("ready for %s" % ", ".join(env["for"]) if env["ok"]
                     else "not ready for %s: fix the MISSING lines" % ", ".join(env["for"]))
    elif not env["ok"]:
        lines.append("not ready: fix the MISSING lines")
    return "\n".join(lines)


# --------------------------------------------------------------------------- models


def _ollama_base(url: str) -> str:
    return url[:-3] if url.endswith("/v1") else url


def _http_json(url: str, body: Optional[dict], timeout: float, opener=None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json"})
    with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace").strip()
    # a non-streamed Ollama reply is one JSON object; tolerate a streamed tail
    return json.loads(raw.splitlines()[-1]) if raw else {}


def pull_llm(name: str, *, opener=None, timeout: float = 3600.0) -> Dict[str, Any]:
    """Pull ``name`` into the local Ollama server. llama.cpp has no pull: refuse."""
    from . import llm

    c = llm.client()  # refuses a non-local URL unless HOTATO_LLM_ALLOW_REMOTE=1
    url = c.endpoint()
    base = _ollama_base(url)
    # the client's own opener: no proxy, no redirects to another host
    opener = opener or c._open
    try:
        _http_json(base + "/api/version", None, 5.0, opener)
    except (urllib.error.URLError, OSError, ValueError):
        raise ValueError(
            f"models pull: {url} is not an Ollama server, so hotato cannot pull into it. "
            "llama.cpp loads the one GGUF file you start it with (llama-server -m FILE.gguf)")
    reply = _http_json(base + "/api/pull", {"model": name, "stream": False}, timeout, opener)
    if reply.get("error"):
        raise ValueError(f"models pull: Ollama refused {name}: {reply['error']}")
    return {"model": name, "where": url, "status": reply.get("status", "success")}


def pull_hf(repo: str) -> Dict[str, Any]:
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        raise ValueError("models pull: needs huggingface_hub: pip install 'hotato[sim]'")
    path = snapshot_download(repo)
    return {"model": repo, "where": path, "status": "success", "offline": OFFLINE_HINT}


def pull(name: str, *, opener=None) -> Dict[str, Any]:
    """``kokoro``, ``whisper[:SIZE]`` or a model name for the local Ollama server."""
    if name == "kokoro":
        return pull_hf(KOKORO_REPO)
    if name == "whisper" or name.startswith("whisper:"):
        size = name.partition(":")[2] or "small"
        if size not in WHISPER_SIZES:
            raise ValueError("models pull: whisper size must be one of %s" % ", ".join(WHISPER_SIZES))
        return pull_hf(WHISPER_REPO.format(size=size))
    return pull_llm(name, opener=opener)


def list_models() -> Dict[str, Any]:
    from . import llm

    out: Dict[str, Any] = {"schema": "hotato.models.v1", "server": None, "server_models": [],
                           "cached": []}
    c = llm.client()
    try:
        found = c.models()
        out["server"], out["server_models"] = c.endpoint(), found
    except (llm.LLMUnavailable, llm.LLMError, ValueError) as exc:
        out["server_error"] = str(exc)
    for repo in [KOKORO_REPO] + [WHISPER_REPO.format(size=s) for s in WHISPER_SIZES]:
        path = cached(repo)
        if path:
            out["cached"].append({"model": repo, "where": path})
    return out
