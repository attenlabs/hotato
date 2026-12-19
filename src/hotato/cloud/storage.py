"""Where recordings and other run artifacts are kept.

Every module works with files under the artifact root
(``HOTATO_CLOUD_ARTIFACT_DIR``, :func:`hotato.cloud.simrun.artifact_root`) and
names them by their path relative to it. On a self-hosted install that
directory is the store: nothing here does anything.

With ``HOTATO_CLOUD_ARTIFACT_BUCKET`` set (the hosted app on Cloud Run, whose
local disk is per instance and in memory), the root is only a local cache and
the bucket is the store:

- :func:`publish` uploads a file (or every file under a directory) right after
  it is written;
- :func:`fetch` / :func:`fetch_dir` download what a reader needs when the
  instance does not hold it (a new instance, another instance, a worker job);
- :func:`remove` / :func:`remove_dir` delete objects (retention, test-set and
  sample removal), whether or not this instance holds a copy.

The object name is ``HOTATO_CLOUD_ARTIFACT_PREFIX`` plus the relative path,
with forward slashes. Files this process uploaded or downloaded may be evicted
from the cache (oldest first) once it passes ``HOTATO_CLOUD_ARTIFACT_CACHE_MB``;
a file not yet uploaded, or used in the last two minutes, is never evicted.

The bucket is reached through the Cloud Storage JSON API with ``httpx`` (in
the cloud extra), authenticated by the instance's service account through the
metadata server; ``HOTATO_CLOUD_GCS_TOKEN`` (a static access token) and
``HOTATO_CLOUD_GCS_ENDPOINT`` (an emulator) serve local runs. Tests install a
:class:`MemoryStore` with :func:`install`.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable, Dict, Iterable, List, Optional
from urllib.parse import quote

log = logging.getLogger(__name__)

GCS_ENDPOINT = "https://storage.googleapis.com"
METADATA_TOKEN_URL = ("http://metadata.google.internal/computeMetadata/v1/instance/"
                      "service-accounts/default/token")
RETRY_STATUS = (408, 429, 500, 502, 503, 504)
ATTEMPTS = 3
EVICT_AFTER_S = 120    # a cached file used this recently is never evicted


class StoreError(RuntimeError):
    pass


class ArtifactStore:
    """An object store addressed by key (``a/b/c.wav``)."""

    def upload(self, key: str, path: str) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def download(self, key: str, path: str) -> bool:  # pragma: no cover - interface
        """Write the object to ``path``; False when there is no such object."""
        raise NotImplementedError

    def delete(self, key: str) -> bool:  # pragma: no cover - interface
        """Delete the object; False when there was none."""
        raise NotImplementedError

    def list(self, prefix: str) -> List[str]:  # pragma: no cover - interface
        raise NotImplementedError


class MemoryStore(ArtifactStore):
    """An in-process store (tests, and a stand-in for the bucket)."""

    def __init__(self):
        self.objects: Dict[str, bytes] = {}
        self.lock = threading.Lock()

    def upload(self, key: str, path: str) -> None:
        # open-ok: a file the app wrote under its own artifact dir
        with open(path, "rb") as fh:
            data = fh.read()
        with self.lock:
            self.objects[key] = data

    def download(self, key: str, path: str) -> bool:
        with self.lock:
            data = self.objects.get(key)
        if data is None:
            return False
        _write_atomic(path, [data])
        return True

    def delete(self, key: str) -> bool:
        with self.lock:
            return self.objects.pop(key, None) is not None

    def list(self, prefix: str) -> List[str]:
        with self.lock:
            return sorted(k for k in self.objects if k.startswith(prefix))


class GcsStore(ArtifactStore):
    """A Cloud Storage bucket through the JSON API."""

    def __init__(self, bucket: str, *, endpoint: str = "", token: str = "",
                 transport=None, timeout: float = 60.0):
        import httpx

        self.bucket = bucket
        self.endpoint = (endpoint or os.environ.get("HOTATO_CLOUD_GCS_ENDPOINT", "")
                         or GCS_ENDPOINT).rstrip("/")
        self._static_token = token or os.environ.get("HOTATO_CLOUD_GCS_TOKEN", "")
        self._token, self._expires = "", 0.0
        self._lock = threading.Lock()
        self.client = httpx.Client(timeout=timeout, transport=transport)

    # -- auth
    def _bearer(self) -> str:
        if self._static_token:
            return self._static_token
        with self._lock:
            if self._token and time.time() < self._expires - 60:
                return self._token
            r = self.client.get(METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"},
                                timeout=10.0)
            if r.status_code != 200:
                raise StoreError(f"no access token from the metadata server ({r.status_code})")
            body = r.json()
            self._token = body["access_token"]
            self._expires = time.time() + float(body.get("expires_in", 300))
            return self._token

    def _request(self, method: str, url: str, **kw):
        last = None
        for attempt in range(ATTEMPTS):
            headers = dict(kw.pop("headers", {}) or {})
            headers["Authorization"] = "Bearer " + self._bearer()
            try:
                r = self.client.request(method, url, headers=headers, **kw)
            except Exception as exc:  # noqa: BLE001 - network errors are retried
                last = exc
            else:
                if r.status_code == 401 and not self._static_token and attempt + 1 < ATTEMPTS:
                    with self._lock:
                        self._token, self._expires = "", 0.0   # refetch on the next attempt
                    kw["headers"] = headers
                    continue
                if r.status_code not in RETRY_STATUS:
                    return r
                last = StoreError(f"{method} {self._safe(url)}: HTTP {r.status_code}")
            kw["headers"] = headers
            if attempt + 1 < ATTEMPTS:
                time.sleep(0.5 * 2 ** attempt)
        raise StoreError(str(last))

    @staticmethod
    def _safe(url: str) -> str:
        return url.split("?", 1)[0]

    def _object_url(self, key: str) -> str:
        return (f"{self.endpoint}/storage/v1/b/{quote(self.bucket, safe='')}/o/"
                f"{quote(key, safe='')}")

    # -- operations
    def upload(self, key: str, path: str) -> None:
        url = (f"{self.endpoint}/upload/storage/v1/b/{quote(self.bucket, safe='')}/o"
               f"?uploadType=media&name={quote(key, safe='')}")
        # open-ok: a file the app wrote under its own artifact dir
        with open(path, "rb") as fh:
            data = fh.read()   # recordings are small; a sized body, not a chunked stream
        r = self._request("POST", url, content=data,
                          headers={"Content-Type": "application/octet-stream"})
        if r.status_code >= 300:
            raise StoreError(f"upload of {key}: HTTP {r.status_code}")

    def download(self, key: str, path: str) -> bool:
        r = self._request("GET", self._object_url(key) + "?alt=media")
        if r.status_code == 404:
            return False
        if r.status_code >= 300:
            raise StoreError(f"download of {key}: HTTP {r.status_code}")
        _write_atomic(path, [r.content])
        return True

    def delete(self, key: str) -> bool:
        r = self._request("DELETE", self._object_url(key))
        if r.status_code == 404:
            return False
        if r.status_code >= 300:
            raise StoreError(f"delete of {key}: HTTP {r.status_code}")
        return True

    def list(self, prefix: str) -> List[str]:
        out: List[str] = []
        token = ""
        base = f"{self.endpoint}/storage/v1/b/{quote(self.bucket, safe='')}/o"
        while True:
            params = {"prefix": prefix, "fields": "items(name),nextPageToken"}
            if token:
                params["pageToken"] = token
            r = self._request("GET", base, params=params)
            if r.status_code >= 300:
                raise StoreError(f"list of {prefix}: HTTP {r.status_code}")
            body = r.json()
            out.extend(i["name"] for i in body.get("items", []))
            token = body.get("nextPageToken", "")
            if not token:
                return out


def _write_atomic(path: str, chunks: Iterable[bytes]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.part-{os.getpid()}-{threading.get_ident()}"
    with open(tmp, "wb") as fh:
        for c in chunks:
            fh.write(c)
    os.replace(tmp, path)


# ------------------------------------------------------------- per settings

_STORES: Dict[str, ArtifactStore] = {}
_STORES_LOCK = threading.Lock()
_SYNCED: Dict[str, float] = {}      # cache path -> last use, for files the store holds
_SYNCED_LOCK = threading.Lock()


def install(bucket: str, store: Optional[ArtifactStore]) -> None:
    """Use ``store`` for ``bucket`` (tests); None forgets it."""
    with _STORES_LOCK:
        if store is None:
            _STORES.pop(bucket, None)
        else:
            _STORES[bucket] = store


def for_settings(settings) -> Optional[ArtifactStore]:
    """The store behind the artifact root, or None (the root is the store)."""
    bucket = getattr(settings, "artifact_bucket", "") or ""
    if not bucket:
        return None
    with _STORES_LOCK:
        store = _STORES.get(bucket)
        if store is None:
            store = _STORES[bucket] = GcsStore(bucket)
        return store


def _root(settings) -> str:
    return os.path.realpath(settings.artifact_dir)


def local_path(root: str, rel: str) -> Optional[str]:
    """Only canonical relative names, with no symlink even *within* the store.

    References and bucket keys are compared literally. Resolving aliases before
    a read or delete would bypass those comparisons and change the owner.
    """
    if (not rel or os.path.isabs(rel) or "\x00" in rel or "\\" in rel
            or any(part in ("", ".", "..") for part in rel.split(os.sep))):
        return None
    path = os.path.join(root, rel)
    return path if os.path.realpath(path) == path else None


def _rel(settings, path: str) -> Optional[str]:
    root = _root(settings)
    if path.startswith(root + os.sep):
        path = path[len(root) + 1:]
    return path if local_path(root, path) else None


def key(settings, rel: str) -> str:
    prefix = (getattr(settings, "artifact_prefix", "") or "").strip("/")
    k = rel.replace(os.sep, "/")
    return f"{prefix}/{k}" if prefix else k


def _rel_of_key(settings, k: str) -> str:
    prefix = (getattr(settings, "artifact_prefix", "") or "").strip("/")
    if prefix:
        k = k[len(prefix) + 1:]
    return k.replace("/", os.sep)


def _touch(path: str) -> None:
    with _SYNCED_LOCK:
        _SYNCED[path] = time.time()


def publish(settings, path: str) -> int:
    """Upload a file, or every file under a directory, inside the artifact root.
    Returns how many were uploaded; a failure is logged and the local copy kept
    (the caller's work is not undone by an unreachable bucket)."""
    store = for_settings(settings)
    if store is None or not path:
        return 0
    root = _root(settings)
    rel = _rel(settings, path)
    if rel is None:
        return 0
    full = os.path.join(root, rel)
    files = [full] if os.path.isfile(full) else [
        os.path.join(d, n) for d, _, names in os.walk(full) for n in names]
    n = 0
    for f in sorted(files):
        if os.path.islink(f) or not os.path.isfile(f):
            continue
        rel = os.path.relpath(f, root)
        try:
            store.upload(key(settings, rel), f)
        except Exception:  # noqa: BLE001 - logged for error reporting; the file stays local
            log.exception("artifact upload failed: %s", rel)
            with _SYNCED_LOCK:
                _SYNCED.pop(f, None)   # never evict what the bucket may not hold
            continue
        _touch(f)
        n += 1
    prune(settings)
    return n


def fetch(settings, rel: Optional[str]) -> bool:
    """Make sure the file ``rel`` is in the local root, downloading it from the
    store when needed. True when it is there afterwards."""
    if not rel:
        return False
    clean = _rel(settings, rel)
    if clean is None:
        return False
    full = os.path.join(_root(settings), clean)
    if os.path.isfile(full):
        if full in _SYNCED:
            _touch(full)
        return True
    store = for_settings(settings)
    if store is None:
        return False
    try:
        got = store.download(key(settings, clean), full)
    except Exception:  # noqa: BLE001 - a missing recording reads as "not kept"
        log.exception("artifact download failed: %s", clean)
        return False
    if got:
        _touch(full)
        prune(settings)
    return got and os.path.isfile(full)


def fetch_dir(settings, rel_dir: str, match: Optional[Callable[[str], bool]] = None) -> int:
    """Download every object under ``rel_dir`` (whose file name ``match``
    accepts) that the local root lacks. Returns how many were downloaded."""
    store = for_settings(settings)
    clean = _rel(settings, rel_dir)
    if store is None or clean is None:
        return 0
    try:
        keys = store.list(key(settings, clean).rstrip("/") + "/")
    except Exception:  # noqa: BLE001
        log.exception("artifact listing failed: %s", clean)
        return 0
    n = 0
    for k in keys:
        rel = _rel_of_key(settings, k)
        if match is not None and not match(os.path.basename(rel)):
            continue
        if _rel(settings, rel) is None:
            continue
        full = os.path.join(_root(settings), rel)
        if not os.path.isfile(full) and fetch(settings, rel):
            n += 1
    return n


def remove(settings, rel: Optional[str], *, strict: bool = False) -> bool:
    """Delete the object for ``rel`` from the store (the caller removes any
    local copy). True when an object was deleted. A store failure is logged
    and answers False, or raises StoreError when ``strict``."""
    store = for_settings(settings)
    clean = _rel(settings, rel) if rel else None
    if store is None or clean is None:
        return False
    with _SYNCED_LOCK:
        _SYNCED.pop(os.path.join(_root(settings), clean), None)
    try:
        return store.delete(key(settings, clean))
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise StoreError(f"artifact delete failed: {clean}") from exc
        log.exception("artifact delete failed: %s", clean)
        return False


def remove_dir(settings, rel_dir: str, *, strict: bool = False) -> int:
    """Delete every object under ``rel_dir``; returns how many. ``strict``:
    a listing or delete failure raises StoreError instead of being logged."""
    store = for_settings(settings)
    clean = _rel(settings, rel_dir) if rel_dir else None
    if store is None or clean is None:
        return 0
    try:
        keys = store.list(key(settings, clean).rstrip("/") + "/")
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise StoreError(f"artifact listing failed: {clean}") from exc
        log.exception("artifact listing failed: %s", clean)
        return 0
    return sum(1 for k in keys if remove(settings, _rel_of_key(settings, k), strict=strict))


def prune(settings) -> int:
    """Evict the least recently used files the store already holds until the
    local cache is under ``artifact_cache_mb``. Returns how many were evicted."""
    cap_mb = int(getattr(settings, "artifact_cache_mb", 0) or 0)
    if cap_mb <= 0 or for_settings(settings) is None:
        return 0
    root = _root(settings)
    with _SYNCED_LOCK:
        entries = [(t, p) for p, t in _SYNCED.items() if p.startswith(root + os.sep)]
    sized = []
    for t, p in entries:
        try:
            sized.append((t, p, os.path.getsize(p)))
        except OSError:
            with _SYNCED_LOCK:
                _SYNCED.pop(p, None)
    total, cap, n = sum(s for _, _, s in sized), cap_mb * 1024 * 1024, 0
    recent = time.time() - EVICT_AFTER_S
    for t, p, s in sorted(sized):
        if total <= cap:
            break
        if t > recent:   # handed to a reader a moment ago (a response may not have opened it)
            continue
        try:
            os.remove(p)
        except OSError:
            pass
        with _SYNCED_LOCK:
            _SYNCED.pop(p, None)
        total -= s
        n += 1
    return n
