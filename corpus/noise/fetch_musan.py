#!/usr/bin/env python3
"""Fetch the MUSAN noise subset for ``hotato simulate --audio --noise-dir``.

MUSAN (Snyder, Chen and Povey, 2015; https://www.openslr.org/17/) is released
under CC BY 4.0. hotato never vendors it: this script streams the openslr
archive and extracts ONLY ``musan/noise/**`` (about 1 GB of the ~11 GB archive;
music and speech are skipped as they stream past) into a cache directory you
choose, outside the repository, and writes an ATTRIBUTION file next to it.

    python3 corpus/noise/fetch_musan.py --out ~/.cache/hotato/noise
    hotato simulate noisy-line-caller --out run/ --audio \
        --noise-dir ~/.cache/hotato/noise

A persona then asks for it with ``"noise": {"kind": "file",
"category": "musan/noise", "snr_db": 10}``; every run that uses a file records
its path, sha256 and the CC BY 4.0 notice in caller_audio.json.

Stdlib only. Never run by the test suite (no network in tests).
"""

from __future__ import annotations

import argparse
import os
import posixpath
import shutil
import sys
import tarfile
import urllib.request

DEFAULT_URL = "https://www.openslr.org/resources/17/musan.tar.gz"
MIRRORS = {
    "openslr": DEFAULT_URL,
    "us": "https://us.openslr.org/resources/17/musan.tar.gz",
    "eu": "https://openslr.elda.org/resources/17/musan.tar.gz",
    "cn": "https://openslr.magicdatatech.com/resources/17/musan.tar.gz",
}
PREFIX = "musan/noise/"
ATTRIBUTION = """MUSAN noise subset (musan/noise/**)
Source: https://www.openslr.org/17/
Authors: David Snyder, Guoguo Chen, Daniel Povey
Citation: "MUSAN: A Music, Speech, and Noise Corpus", arXiv:1510.08484, 2015.
License: Creative Commons Attribution 4.0 International (CC BY 4.0),
https://creativecommons.org/licenses/by/4.0/
Fetched by hotato corpus/noise/fetch_musan.py; extracted unmodified.
Individual files keep the per-file licenses listed in musan/noise/*/LICENSE.
"""


def _safe_member(name: str) -> str | None:
    """Return the normalized path if it is a plain relative path under PREFIX."""
    norm = posixpath.normpath(name)
    if norm.startswith("/") or norm.startswith("..") or "/../" in f"/{norm}/":
        return None
    if not (norm + "/").startswith(PREFIX) or norm + "/" == PREFIX:
        return None
    return norm


def extract_noise(stream, out_dir: str, *, verbose: bool = True) -> int:
    """Extract regular files under musan/noise/ from a streamed tar.gz.

    Links, devices and anything escaping ``out_dir`` are skipped. Returns the
    number of files written. Exposed for callers that already hold a stream.
    """
    count = 0
    out_root = os.path.realpath(out_dir)
    with tarfile.open(fileobj=stream, mode="r|gz") as tf:
        for member in tf:
            rel = _safe_member(member.name)
            if rel is None or not member.isfile():
                continue
            dest = os.path.realpath(os.path.join(out_root, *rel.split("/")))
            if not dest.startswith(out_root + os.sep):
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            tmp = dest + ".part"
            with open(tmp, "wb") as fh:
                shutil.copyfileobj(src, fh, 1 << 20)
            os.replace(tmp, dest)
            count += 1
            if verbose and count % 100 == 0:
                print(f"  {count} files ...", file=sys.stderr)
    return count


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True,
                    help="cache directory (outside the repo); musan/noise/ lands under it")
    ap.add_argument("--mirror", choices=sorted(MIRRORS), default="openslr")
    ap.add_argument("--url", help="override the archive URL")
    ap.add_argument("--from-file", help="read a local musan.tar.gz instead of downloading")
    args = ap.parse_args(argv)

    out = os.path.abspath(os.path.expanduser(args.out))
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if out == here or out.startswith(here + os.sep):
        print("error: --out must be outside the repository (MUSAN is never vendored)",
              file=sys.stderr)
        return 2
    os.makedirs(out, exist_ok=True)

    if args.from_file:
        with open(args.from_file, "rb") as fh:
            n = extract_noise(fh, out)
    else:
        url = args.url or MIRRORS[args.mirror]
        print(f"streaming {url} (only {PREFIX} is kept)", file=sys.stderr)
        req = urllib.request.Request(url, headers={"User-Agent": "hotato-fetch-musan"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            n = extract_noise(resp, out)
    if n == 0:
        print("error: no musan/noise files found in the archive", file=sys.stderr)
        return 1
    with open(os.path.join(out, "ATTRIBUTION-MUSAN.txt"), "w", encoding="utf-8") as fh:
        fh.write(ATTRIBUTION)
    print(f"{n} noise files under {os.path.join(out, 'musan', 'noise')}")
    print(f"use: hotato simulate <scenario> --out DIR --audio --noise-dir {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
