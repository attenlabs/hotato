"""CAS deletion + store-boundary regression coverage (P0 shared-blob data loss).

Ported/adapted from the hardening bundle's ``test_security_boundaries_round6.py``
(CAS/store/symlink/digest parts + the serve /evidence read-authz confirmation).
The redaction / query-secret parts of that bundle file belong to other strands
and are intentionally not duplicated here.
"""
from __future__ import annotations

import hashlib
import os
import threading
import urllib.error
import urllib.request

import pytest

from hotato.fleet.store import ArtifactStore

from ._hang import local_response


@pytest.mark.parametrize(
    "bad",
    [
        "../secret.json",
        "..\\secret.json",
        "/tmp/secret",
        "a" * 63,
        "a" * 65,
        "A" * 64,
        "g" * 64,
        "",
        None,
    ],
)
def test_artifact_store_rejects_every_noncanonical_digest(tmp_path, bad):
    store = ArtifactStore(str(tmp_path / "store"))
    for operation in (
        store.has,
        store.get_bytes,
        store.get_json,
        store.verify,
        store.path_for,
        store.remove,
        store.referencing_workspaces,
    ):
        with pytest.raises(ValueError, match="64 lowercase hexadecimal"):
            operation(bad)


def test_artifact_store_refuses_symlinked_fanout_escape(tmp_path):
    store = ArtifactStore(str(tmp_path / "store"))
    outside = tmp_path / "outside"
    outside.mkdir()
    fanout = tmp_path / "store" / "blobs" / "ab"
    try:
        fanout.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks unavailable")
    with pytest.raises(ValueError, match="outside the content store"):
        store.path_for("ab" + "0" * 62)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _request(base, path, token):
    req = urllib.request.Request(base + path)
    req.add_header("Authorization", "Bearer " + token)
    try:
        with local_response(req) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


# --- CAS write-path integrity ------------------------------------------------
# P0.4 (single-stream publish -- put_file must content-address the bytes it
# actually stores, never a first stream's digest over a second stream's bytes)
# and P0.5 (write containment -- put_bytes/put_file must not escape a symlinked
# fan-out even though the existing test above only checks path_for()).


def _content_hashing_to_prefix(prefix: str, tag: bytes = b"hotato-cas") -> bytes:
    """Smallest deterministic byte string (over ``tag``) whose sha256 hexdigest
    starts with ``prefix``, for planting content into a chosen fan-out bucket.
    ``tag`` varies the search so two distinct bodies can share one prefix."""
    i = 0
    while i < (1 << 22):
        body = b"%s-%d" % (tag, i)
        if hashlib.sha256(body).hexdigest().startswith(prefix):
            return body
        i += 1
    raise AssertionError("no content found for prefix %r" % (prefix,))


def _plant_fanout_symlink(store_root, outside, two: str = "ab") -> None:
    fanout = store_root / "blobs" / two
    try:
        fanout.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks unavailable on this platform")


def test_put_file_digest_matches_stored_bytes_under_source_substitution(
        tmp_path, monkeypatch):
    """P0.4 path-substitution: the OLD put_file() hashed one descriptor, closed
    it, then REOPENED the path via shutil.copyfile -- so a source swapped in that
    gap was published under the FIRST stream's digest (returned digest !=
    stored-content digest, verify() false). The fixed single-stream put_file()
    has no such gap. We fire the swap at the exact seam the old code used
    (shutil.copyfile); the fixed code never calls it and reads the source once,
    so whatever digest is returned always addresses the bytes actually stored."""
    import hotato.fleet.store as store_mod

    store = ArtifactStore(str(tmp_path / "store"))
    src = tmp_path / "capture.bin"
    original = b"ORIGINAL-CAPTURE-" * 4096
    replacement = b"SWAPPED-EVIDENCE-" * 4096
    src.write_bytes(original)

    real_copyfile = getattr(getattr(store_mod, "shutil", None), "copyfile", None)
    if real_copyfile is not None:  # exercises the old hash/copy gap only
        def _swap_then_copy(s, d, *a, **k):
            src.write_bytes(replacement)
            return real_copyfile(s, d, *a, **k)
        monkeypatch.setattr(store_mod.shutil, "copyfile", _swap_then_copy)

    digest = store.put_file(str(src))
    # Whatever digest was returned, the stored bytes MUST hash to it.
    assert store.verify(digest)
    assert hashlib.sha256(store.get_bytes(digest)).hexdigest() == digest


def test_put_file_opens_the_source_exactly_once(tmp_path, monkeypatch):
    """P0.4 no-reopen: the fixed put_file() opens the source path exactly once
    (a single validated descriptor) and streams it -- it never reopens the path.
    The old code opened it twice (hash pass + shutil.copyfile), the TOCTOU this
    closes."""
    import hotato.fleet.store as store_mod

    store = ArtifactStore(str(tmp_path / "store"))
    src = tmp_path / "capture.bin"
    src.write_bytes(b"z" * (3 << 20))
    src_str = str(src)

    real_open = os.open
    source_opens = []

    def counting_open(path, *args, **kwargs):
        if path == src_str and "dir_fd" not in kwargs:
            source_opens.append(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(store_mod.os, "open", counting_open)
    digest = store.put_file(src_str)
    monkeypatch.undo()

    assert source_opens == [src_str]  # opened once, never reopened
    assert store.verify(digest)


def test_put_file_refuses_symlink_source(tmp_path):
    """P0.4: a symlinked source is refused (O_NOFOLLOW + fstat) rather than
    silently dereferenced and stored under a name the caller cannot re-derive."""
    store = ArtifactStore(str(tmp_path / "store"))
    real = tmp_path / "real.bin"
    real.write_bytes(b"payload")
    link = tmp_path / "link.bin"
    try:
        os.symlink(str(real), str(link))
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform")
    with pytest.raises((ValueError, OSError)):
        store.put_file(str(link))


def test_put_file_concurrent_writers_agree_on_digest(tmp_path):
    """P0.4 concurrent-writer regression: several threads store the SAME source
    concurrently. Each gets its own private staging temp, the publish is
    idempotent, and every writer returns the one true content digest with no
    error and a blob that verifies."""
    store = ArtifactStore(str(tmp_path / "store"))
    data = os.urandom(1 << 20)
    src = tmp_path / "capture.bin"
    src.write_bytes(data)
    expected = hashlib.sha256(data).hexdigest()

    results = []
    errors = []

    def run():
        try:
            results.append(store.put_file(str(src)))
        except Exception as exc:  # pragma: no cover - failure path under test
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert set(results) == {expected}
    assert store.verify(expected)


@pytest.mark.parametrize("prefix", ["\\\\?\\", "\\\\?\\UNC\\"])
def test_a_windows_extended_path_is_still_inside_the_store(tmp_path, monkeypatch, prefix):
    """While another writer publishes the same blob, Windows can return its real
    path with the extended-length prefix and the folder's without it."""
    store = ArtifactStore(str(tmp_path / "store"))
    digest = "ab" * 32
    real = os.path.realpath
    unc = "UNC" in prefix
    where = {"leaf": real(store._blob_path(digest))}

    def realpath(path, **kw):
        if str(path) == store._blob_path(digest):
            return prefix + where["leaf"]
        return ("\\\\" if unc else "") + real(path, **kw)

    monkeypatch.setattr(os.path, "realpath", realpath)
    assert store._resolved_blob_path(digest) == store._blob_path(digest)
    # The prefix does not hide a path that really leaves the store.
    where["leaf"] = str(tmp_path / "elsewhere" / digest)
    with pytest.raises(ValueError, match="outside the content store"):
        store._resolved_blob_path(digest)


def test_put_bytes_refuses_symlinked_fanout_escape(tmp_path):
    """P0.5, put_bytes() arm: content whose digest lands in a symlinked fan-out
    bucket must NOT be written through the symlink to an out-of-store target. The
    old writer used unchecked _blob_path()+makedirs and produced
    ``outside/<digest>``; the fixed writer resolves the fan-out no-follow and
    fails closed."""
    store_root = tmp_path / "store"
    store = ArtifactStore(str(store_root))
    outside = tmp_path / "outside"
    outside.mkdir()
    _plant_fanout_symlink(store_root, outside, "ab")
    content = _content_hashing_to_prefix("ab")
    before = set(os.listdir(outside))

    with pytest.raises((OSError, ValueError)):
        store.put_bytes(content)
    assert set(os.listdir(outside)) == before  # nothing written outside


def test_put_file_refuses_symlinked_fanout_escape(tmp_path):
    """P0.5, put_file() arm of the same fan-out escape."""
    store_root = tmp_path / "store"
    store = ArtifactStore(str(store_root))
    outside = tmp_path / "outside"
    outside.mkdir()
    _plant_fanout_symlink(store_root, outside, "ab")
    content = _content_hashing_to_prefix("ab")
    src = tmp_path / "capture.bin"
    src.write_bytes(content)
    before = set(os.listdir(outside))

    with pytest.raises((OSError, ValueError)):
        store.put_file(str(src))
    assert set(os.listdir(outside)) == before


@pytest.mark.skipif(
    not ({os.open, os.mkdir, os.stat, os.rename, os.unlink}
         <= os.supports_dir_fd),
    reason="the defense under test is the openat-style unlink (os.unlink with "
           "dir_fd relative to a no-follow directory descriptor); without "
           "dir_fd support (Windows) the path-based remove() cannot hold a "
           "trusted descriptor across the check-to-unlink window",
)
def test_remove_fanout_swapped_to_symlink_between_check_and_unlink_never_escapes(
        tmp_path, monkeypatch):
    """P0 CAS-delete TOCTOU: the OLD ``remove()`` did a check-time
    ``os.path.realpath`` containment check and then, at USE time, called
    ``os.remove(path)`` over a SEPARATE, un-resolved path lookup. ``os.remove``
    follows intermediate DIRECTORY symlinks, so swapping the fan-out dir for a
    symlink to an out-of-store directory AFTER the realpath check but BEFORE the
    unlink made the delete escape the store and destroy an out-of-store victim.

    We fire the swap at the exact unlink/remove seam. The fixed ``remove()``
    resolves the fan-out through a no-follow directory descriptor and unlinks
    ``os.unlink(digest, dir_fd=fanout_fd)`` relative to that trusted fd, so the
    swap has no effect and the out-of-store victim survives. Reverting to the old
    ``realpath``-then-``os.remove(path)`` implementation makes this fail (the
    victim is deleted)."""
    import hotato.fleet.store as store_mod

    store_root = tmp_path / "store"
    store = ArtifactStore(str(store_root))
    # A legitimately stored blob whose digest lands in the ``ab`` fan-out bucket.
    content = _content_hashing_to_prefix("ab")
    digest = store.put_bytes(content)
    assert store.verify(digest)

    fanout_real = store_root / "blobs" / "ab"
    fanout_aside = store_root / "blobs" / "ab__real"
    outside = tmp_path / "outside"
    outside.mkdir()
    # The out-of-store victim shares the digest's BASENAME, so an escaped
    # ``os.remove(blobs/ab/<digest>)`` that follows a swapped fan-out symlink
    # resolves to ``outside/<digest>`` and deletes it.
    victim = outside / digest
    victim.write_bytes(b"OUT-OF-STORE-VICTIM")

    swapped: list = []

    def _swap_fanout_to_symlink():
        if swapped:
            return
        swapped.append(True)
        os.rename(str(fanout_real), str(fanout_aside))
        try:
            fanout_real.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("directory symlinks unavailable on this platform")

    def _make_seam(real_fn):
        def wrapper(*args, **kwargs):
            _swap_fanout_to_symlink()
            return real_fn(*args, **kwargs)
        return wrapper

    # Cover both the old seam (os.remove over a plain path) and the fixed seam
    # (os.unlink relative to a dir fd); whichever the implementation reaches,
    # the fan-out is swapped to a symlink the instant before it runs.
    monkeypatch.setattr(store_mod.os, "remove", _make_seam(os.remove))
    monkeypatch.setattr(store_mod.os, "unlink", _make_seam(os.unlink))

    store.remove(digest)
    monkeypatch.undo()

    assert swapped == [True]  # the swap seam was actually exercised
    assert victim.exists()  # fixed remove() unlinks relative to a trusted fd
    assert victim.read_bytes() == b"OUT-OF-STORE-VICTIM"


def test_fanout_replaced_by_symlink_between_writes_never_escapes(tmp_path):
    """P0.5 fan-out replacement race: a fan-out dir created legitimately by one
    write is then swapped for a symlink to an out-of-store dir before the next
    write to the SAME bucket. Because every write re-resolves the fan-out
    no-follow, the second write fails closed instead of escaping."""
    import shutil as _shutil

    store_root = tmp_path / "store"
    store = ArtifactStore(str(store_root))
    first = _content_hashing_to_prefix("ab", tag=b"first")
    digest1 = store.put_bytes(first)
    assert store.verify(digest1)

    outside = tmp_path / "outside"
    outside.mkdir()
    fanout = store_root / "blobs" / "ab"
    _shutil.rmtree(fanout)
    try:
        fanout.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks unavailable on this platform")

    second = _content_hashing_to_prefix("ab", tag=b"second")
    assert second != first
    before = set(os.listdir(outside))
    with pytest.raises((OSError, ValueError)):
        store.put_bytes(second)
    assert set(os.listdir(outside)) == before
