"""The open models the local service profile runs, fetched once into a cache.

Every file is pinned by URL and sha256, so a run on a laptop and a run in the
cloud job load the same bytes. The cache directory is ``$BENCH_MODELS_DIR``
(default ``~/.cache/hotato-bench/models``). Stdlib only.
"""
from __future__ import annotations

import hashlib
import os
import urllib.request

_KOKORO_BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
FILES = {
    # Kokoro-82M v1.0 (Apache-2.0), ONNX export
    "kokoro-v1.0.onnx": (_KOKORO_BASE + "kokoro-v1.0.onnx",
                         "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5"),
    "voices-v1.0.bin": (_KOKORO_BASE + "voices-v1.0.bin",
                        "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"),
}


def cache_dir() -> str:
    return os.environ.get("BENCH_MODELS_DIR") or os.path.join(
        os.path.expanduser("~"), ".cache", "hotato-bench", "models")


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(name: str) -> str:
    """Path to the pinned file ``name``, downloading and verifying it if needed."""
    url, want = FILES[name]
    d = cache_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name)
    if os.path.exists(path) and _sha256(path) == want:
        return path
    tmp = path + ".part"
    with urllib.request.urlopen(url, timeout=300) as resp, open(tmp, "wb") as out:  # noqa: S310
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
    got = _sha256(tmp)
    if got != want:
        os.remove(tmp)
        raise RuntimeError(f"{name}: sha256 {got} does not match the pinned {want}")
    os.replace(tmp, path)
    return path


def kokoro_files() -> tuple:
    return fetch("kokoro-v1.0.onnx"), fetch("voices-v1.0.bin")
