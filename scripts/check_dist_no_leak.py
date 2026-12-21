#!/usr/bin/env python3
"""Fail-closed pre-publish leak scan of the built distribution artifacts.

``.gitignore`` keeps a file out of git, NOT out of a built sdist or wheel:
setuptools assembles the sdist from ``MANIFEST.in`` directives against the
WORKING TREE, independent of git, so a gitignored internal / crown-jewel /
secret file sitting on disk can still ship to PyPI. This gate is the third
independent layer (after the committed ``.gitignore`` and the ``MANIFEST.in``
excludes): it inspects the ALREADY-BUILT artifacts in ``dist/`` and refuses,
fail-closed, if anything that should not ship is inside them.

Two checks:

  1. TRACKED-ONLY (sdist): every member must be a git-tracked repository file
     or an allowlisted build-generated file (``PKG-INFO``, egg-info metadata,
     ``setup.cfg``). Any other member is an untracked leak. This is the
     root-cause check: it catches any future untracked leak,
     because a gitignored file is by definition not tracked.
  1b. TRACKED-ONLY (wheel): every package member must be tracked at
     ``src/<member>``; only ``*.dist-info/`` metadata is exempt.
  2. NO FORBIDDEN PATTERNS (sdist AND wheel): no member path may match an
     internal / secret path pattern, and no member path or text body may name
     an entry of the maintainers' private ban list (scripts/private_banlist.py).
     Refuse key material, nested archives and unexpected binaries. Only the
     declared media and models may be opaque. An unreadable, oversized
     or ambiguous entry is a failure, not an exemption.

Usage:
    python3 scripts/check_dist_no_leak.py            # scan every archive in dist/
    python3 scripts/check_dist_no_leak.py dist/*.tar.gz dist/*.whl
    # a package built from a subdirectory: its sdist mirrors that directory
    python3 scripts/check_dist_no_leak.py --root packages/hotato-mcp dist-mcp/*
    # pre-publish (release runbook): the internal-name check may not be skipped
    HOTATO_REQUIRE_PRIVATE_BANLIST=1 python3 scripts/check_dist_no_leak.py dist/*.tar.gz dist/*.whl

Exit 0 = clean; exit 1 = leak or unscannable archive; exit 2 = usage/env
error, including a required private ban list that is absent, empty or malformed.
Stdlib-only, no network, reads members in memory (never unpacks or executes them).
"""

from __future__ import annotations

import fnmatch
import glob
import importlib.util
import os
import re
import stat
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

EXIT_OK = 0
EXIT_LEAK = 1
EXIT_ENV = 2

# Only setuptools outputs, not arbitrary files under a metadata directory.
_EGG_METADATA = {"PKG-INFO", "SOURCES.txt", "dependency_links.txt",
                 "entry_points.txt", "requires.txt", "top_level.txt"}
_WHEEL_METADATA = {"METADATA", "RECORD", "WHEEL", "entry_points.txt", "top_level.txt",
                   "licenses/LICENSE", "licenses/NOTICE", "licenses/THIRD-PARTY-NOTICES.md"}


def _is_allowlisted_generated(rel: str) -> bool:
    if rel in ("PKG-INFO", "setup.cfg"):
        return True
    directory, _, name = rel.rpartition("/")
    return (name in _EGG_METADATA
            and re.fullmatch(r"(?:src/)?[^/]+\.egg-info", directory) is not None)


# Structural (non-name) secret / internal path patterns that must NEVER ship in
# a public artifact. Matched case-insensitively against the full member path
# before stripping any sdist wrapper.
_FORBIDDEN = [
    # A handoff NOTE (HANDOFF.md, HANDOFF-notes/...); the public handoff.py module is code, not a note.
    (re.compile(r"(^|/)HANDOFF(?![^/]*\.py$)", re.I), "internal handoff note"),
    # A real env secret (.env, .env.local, .env.production) but NOT a public
    # template (.env.example / .sample / .template / .dist / .schema).
    (re.compile(r"(^|/)\.env(\.(?!(example|sample|template|dist|schema)$)|/|$)", re.I),
     "environment/secret file"),
    (re.compile(r"credential", re.I), "credentials"),
    (re.compile(r"(^|/)secrets?(\.|/|$)", re.I), "secrets file"),
    (re.compile(r"\.pem(\.|/|$)", re.I), "private key/cert (.pem)"),
    (re.compile(r"(^|/)id_(rsa|dsa|ecdsa|ed25519)", re.I), "ssh private key"),
    (re.compile(r"(^|/)\.claude(/|$)", re.I), "agent-harness config"),
    (re.compile(r"(^|/)__editable__|\.(pth|egg-link)$", re.I), "editable install"),
    (re.compile(r"(^|/)(build|dist|\.eggs|\.venv|__pycache__)(/|$)", re.I), "local build"),
    (re.compile(r"\.(zip|whl|egg|tar|tgz|gz|bz2|xz|7z|rar)$", re.I), "nested archive"),
]

# Internal names and operator identifiers are not in this repository in any
# form. They live as sha256 digests in the maintainers' private ban list (see
# scripts/private_banlist.py: $HOTATO_PRIVATE_BANLIST, default
# ~/.config/hotato/private-banlist.sha256). A member path or text body is split
# into ``[a-z0-9]+`` tokens (so ``a-b``, ``a_b`` and ``a/b`` all read as the
# pair ``a b``) and refused when a token or a run of 2-3 tokens hashes to an
# ``internal`` entry. Absent file: that check is skipped with a notice;
# HOTATO_REQUIRE_PRIVATE_BANLIST=1 turns an absent or empty file into exit 2.
def _load_banlist_module():
    name = "hotato_private_banlist"
    mod = sys.modules.get(name)
    if mod is None:
        path = Path(__file__).resolve().with_name("private_banlist.py")
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules[name] = mod
    return mod


_BANLIST = _load_banlist_module()

# Long base64 runs (embedded audio/images) are opaque data; their random
# letter groups are not names.
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{64,}")
_MAX_TEXT_BYTES = 8 * 1024 * 1024

# Match high-confidence literal values, not variable names, short test keys or
# documentation placeholders. Check before discarding long base64-like runs.
_KEY_MATERIAL = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    rb"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    rb"|\b(?:sk-(?:proj-)?|sk_live_|ghp_)(?:[A-Za-z0-9]{20,}|[A-Za-z0-9_-]{28,})"
    rb"""|(?i:api[_-]?key)["']?\s*[:=]\s*["']?[A-Za-z0-9_-]{20,}"""
)

# Even a broad "graft" must not exempt binary content disguised as source/text.
_BINARY_SUFFIX = re.compile(
    r"\.(onnx|pt|ckpt|safetensors|gguf|bin|pkl|wav|flac|mp3|ogg|m4a|pcm|"
    r"png|jpe?g|gif|webp|ico|mp4|webm|woff2?|ttf|pdf)$", re.I
)
_BINARY_CONTROL = re.compile(rb"[\x00-\x08\x0b\x0e-\x1f\x7f]")


def _matches_path(path: str, pattern: str, *, include_hidden: bool) -> bool:
    """Match the whole POSIX path. Only ** may span directory boundaries."""
    parts = path.split("/")
    globs = [part for part in pattern.split("/") if part != "."]

    def match(i: int, j: int) -> bool:
        if j == len(globs):
            return i == len(parts)
        if globs[j] == "**":
            for k in range(i, len(parts)):
                if match(k, j + 1):
                    return True
                if not include_hidden and parts[k].startswith("."):
                    return False
            return match(len(parts), j + 1)
        if i == len(parts):
            return False
        if not include_hidden and parts[i].startswith(".") and not globs[j].startswith("."):
            return False
        return fnmatch.fnmatchcase(parts[i], globs[j]) and match(i + 1, j + 1)

    return match(0, 0)


def _manifest_rules(text: str) -> Iterator[tuple[str, bool]]:
    """Translate ordered MANIFEST.in directives to (path glob, include) rules."""
    for line in text.replace("\\\n", " ").splitlines():
        words = line.partition("#")[0].split()
        if not words:
            continue
        command, *args = words
        if command in ("graft", "prune") and len(args) == 1:
            yield args[0].rstrip("/") + "/**/*", command == "graft"
            continue
        prefix = ""
        if command.startswith("recursive-") and args:
            prefix = args.pop(0).rstrip("/") + "/**/"
            command = command.removeprefix("recursive-")
        elif command.startswith("global-"):
            prefix = "**/"
            command = command.removeprefix("global-")
        if command not in ("include", "exclude") or not args:
            raise ValueError("unsupported MANIFEST.in directive")
        for pattern in args:
            yield prefix + pattern, command == "include"


def _package_rules(text: str) -> Iterator[tuple[str, bool]]:
    """Setuptools package data applies to both artifacts, relative to src/."""
    keys = ("package-data", "exclude-package-data")
    try:
        import tomllib
    except ImportError:
        # Python 3.9/3.10: the two tables here use plain name = ["...", ...]
        # assignments. Parse only those literal arrays, never execute the file.
        import ast

        config = {}
        for key in keys:
            block = text.partition(f"[tool.setuptools.{key}]")[2].split("\n[", 1)[0]
            config[key] = {}
            for stmt in ast.parse(block).body:
                if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                        and isinstance(stmt.targets[0], ast.Name)):
                    raise ValueError("unsupported package data declaration")
                config[key][stmt.targets[0].id] = ast.literal_eval(stmt.value)
    else:
        config = tomllib.loads(text).get("tool", {}).get("setuptools", {})
    for key in keys:
        for package, patterns in config.get(key, {}).items():
            if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
                raise ValueError("invalid package data globs")
            directory = "**" if package == "*" else package.replace(".", "/")
            for pattern in patterns:
                yield f"src/{directory}/{pattern}", key == "package-data"


def _asset_rules(directory: Path, is_sdist: bool) -> list[tuple[str, bool]]:
    """Read build inputs from the checkout, never from the artifact being checked."""
    try:
        rules = list(_package_rules((directory / "pyproject.toml").read_text(encoding="utf-8")))
    except FileNotFoundError:
        rules = []
    if is_sdist:
        try:
            text = (directory / "MANIFEST.in").read_text(encoding="utf-8")
        except FileNotFoundError:
            # Minimal source trees omit MANIFEST.in but ship these synthetic fixtures.
            if directory == REPO_ROOT:
                rules.extend((f"tests/fixtures/dtmf/{name}.wav", True)
                             for name in ("conformant", "defect"))
        else:
            rules.extend(_manifest_rules(text))
    return rules


def _digest_hits(text: str) -> str | None:
    return _BANLIST.first_hit(text, _BANLIST.digests("internal"))


def _scan_text(data: bytes, source: str = "", asset_rules=()) -> str | None:
    if len(data) > _MAX_TEXT_BYTES:
        return "outside scan size limit"
    if _KEY_MATERIAL.search(data):
        return "possible private key or API key"
    # No nested archives ship. Refuse rather than recursively decompressing.
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06", b"\x1f\x8b")):
        return "nested archive"
    public_asset = False
    if _BINARY_SUFFIX.search(source):
        # Last match wins. Hidden assets require an explicit dot in an include;
        # a wildcard exclusion must still be able to remove them.
        for pattern, include in reversed(asset_rules):
            if _matches_path(source, pattern, include_hidden=not include):
                public_asset = include
                break
        if not public_asset:
            return "unexpected model, recording or binary"
    elif data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "unexpected model, recording or binary"
    if _BINARY_CONTROL.search(data):
        return None if public_asset else "unexpected binary data"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None if public_asset else "unexpected non-UTF-8 data"
    return _digest_hits(_BASE64_RUN.sub(" ", text))


def _git_tracked() -> set[str]:
    res = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files"], capture_output=True
    )
    if res.returncode != 0:
        print("error: `git ls-files` failed; run the scan inside the repo checkout",
              file=sys.stderr)
        raise SystemExit(EXIT_ENV)
    return {
        line for line in res.stdout.decode("utf-8", "replace").splitlines() if line
    }


class _InvalidArchive(Exception):
    """A reason safe to report without printing member contents."""


def _read_member(name, size, fh) -> bytes:
    if fh is None:
        raise _InvalidArchive(f"missing body: {name}")
    with fh:
        if not 0 <= size <= _MAX_TEXT_BYTES:
            raise _InvalidArchive(f"outside scan size limit: {name}")
        data = fh.read(size + 1)
        if len(data) != size:
            raise _InvalidArchive(f"wrong body length: {name}")
        return data


def _sdist_members(path: str) -> Iterator[tuple[str, bytes | None]]:
    with tarfile.open(path, "r:gz") as tf:
        for m in tf:
            if m.isdir() and not m.size:
                yield m.name, None
            elif m.isfile():
                yield m.name, _read_member(m.name, m.size, tf.extractfile(m))
            else:
                raise _InvalidArchive(f"link or special entry: {m.name}")
        # tarfile can stop at a bad header or before gzip checks its trailer.
        # Require two end blocks, then only zero padding through gzip EOF.
        tf.fileobj.seek(tf.offset)
        if tf.fileobj.read(1024) != bytes(1024):
            raise _InvalidArchive("missing tar end blocks")
        while padding := tf.fileobj.read(tarfile.RECORDSIZE):
            if padding.strip(b"\0"):
                raise _InvalidArchive("unexpected data after tar end")


def _wheel_members(path: str) -> Iterator[tuple[str, bytes | None]]:
    with zipfile.ZipFile(path) as zf:
        for m in zf.infolist():
            name = m.orig_filename
            kind = stat.S_IFMT(m.external_attr >> 16)
            expected = stat.S_IFDIR if m.is_dir() else stat.S_IFREG
            if name != m.filename or kind not in (0, expected):
                raise _InvalidArchive(f"invalid name, link or special entry: {name!r}")
            # Open by ZipInfo, not name (which selects the last duplicate).
            data = _read_member(name, m.file_size, zf.open(m))
            if m.is_dir() and data:
                raise _InvalidArchive(f"directory with data: {name}")
            yield name, None if m.is_dir() else data


def _scan_forbidden(rel: str) -> str | None:
    if ("\\" in rel or ":" in rel or not rel.isprintable()
            or any(part in ("", ".", "..") for part in rel.split("/"))):
        return "unsafe member path"
    hit = _digest_hits(rel)
    if hit is not None:
        return hit
    for pat, why in _FORBIDDEN:
        if pat.search(rel):
            return why
    return None


def _check_archive(path: str, tracked: set[str], root: str = "") -> list[str]:
    """Return a list of human-readable leak findings for one archive. ``root``
    is the repository directory the package was built from (``""`` for the
    repository root); sdist members are checked against git under it."""
    prefix = root.strip("/") + "/" if root.strip("/") else ""
    is_sdist = path.endswith((".tar.gz", ".tgz"))
    try:
        asset_rules = _asset_rules(REPO_ROOT / prefix, is_sdist)
    except (OSError, ValueError, SyntaxError, AttributeError) as exc:
        return [f"UNREADABLE build rules: {type(exc).__name__}"]
    members = _sdist_members(path) if is_sdist else _wheel_members(path)
    findings: list[str] = []
    seen: set[str] = set()
    while True:
        try:
            member, data = next(members)
        except StopIteration:
            break
        except _InvalidArchive as exc:
            return findings + [f"INVALID archive: {exc}"]
        except Exception as exc:
            # Limit this handler to archive I/O (including decompressor errors).
            return findings + [f"UNREADABLE archive or entry: {type(exc).__name__}"]
        if data is None:
            why = _scan_forbidden(member.removesuffix("/"))
            if why:
                findings.append(f"FORBIDDEN [{why}]: {member}")
            continue
        if member in seen:
            findings.append(f"DUPLICATE: {member}")
            continue
        seen.add(member)
        rel = member.split("/", 1)[-1] if is_sdist else member
        source = rel if is_sdist else "src/" + member
        why = _scan_forbidden(member) or _scan_text(data, source, asset_rules)
        if why is not None:
            findings.append(f"FORBIDDEN [{why}]: {member}")
            continue
        # (1) tracked-only check. The sdist is a repo-tree mirror. A wheel is
        # not, but every package file in it comes from the src/ layout, so a
        # wheel member must be tracked at src/<member> (or <member>); only the
        # generated *.dist-info/ metadata is exempt. A wheel-only scan once
        # missed an untracked module (9 Dec 2026 mutation test).
        if is_sdist:
            if (prefix + rel not in tracked
                    and not _is_allowlisted_generated(rel)):
                findings.append(
                    f"UNTRACKED (not in git, not build-generated): {member}")
        elif not _wheel_member_tracked(member, tracked, prefix):
            findings.append(f"UNTRACKED (not in git, not build-generated): {member}")
    return findings if seen or findings else ["EMPTY archive: no files"]


def _wheel_member_tracked(member: str, tracked: set[str], prefix: str) -> bool:
    top, _, name = member.partition("/")
    # Only the generated *.dist-info/ metadata is exempt. Neither wheel the
    # build produces has a *.data/ member (no scripts, shared-data or
    # data-files), so a *.data/ member must be tracked like any other.
    if top.endswith(".dist-info"):
        return (name in _WHEEL_METADATA
                or re.fullmatch(r"licenses/LICENSES/[^/]+\.txt", name) is not None)
    return (prefix + "src/" + member in tracked) or (prefix + member in tracked)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = ""
    if args[:1] == ["--root"]:
        if len(args) < 2:
            print("error: --root needs a repository-relative directory", file=sys.stderr)
            return EXIT_ENV
        root = args[1]
        if not (REPO_ROOT / root).is_dir():
            print(f"error: --root {root} is not a directory of the repository",
                  file=sys.stderr)
            return EXIT_ENV
        args = args[2:]
    if args:
        archives = args
    else:
        archives = sorted(
            glob.glob(str(REPO_ROOT / "dist" / "*.tar.gz"))
            + glob.glob(str(REPO_ROOT / "dist" / "*.tgz"))
            + glob.glob(str(REPO_ROOT / "dist" / "*.whl"))
        )
    if not archives:
        print("error: no dist archives found (build the sdist/wheel first, e.g. "
              "`python -m build`)", file=sys.stderr)
        return EXIT_ENV

    try:
        names_on = _BANLIST.digests("internal") is not None
    except _BANLIST.BanlistUnavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ENV

    tracked = _git_tracked()
    total_leaks = 0
    for path in archives:
        if not os.path.exists(path):
            print(f"error: {path} does not exist", file=sys.stderr)
            return EXIT_ENV
        findings = _check_archive(path, tracked, root)
        name = os.path.basename(path)
        if findings:
            total_leaks += len(findings)
            print(f"LEAK in {name}:")
            for f in findings:
                print(f"  {f}")
        else:
            print(f"clean: {name}")

    if total_leaks:
        print(f"\nREFUSE: {total_leaks} distribution scan finding(s). "
              "Check the build and MANIFEST exclusions before publishing.",
              file=sys.stderr)
        return EXIT_LEAK
    print(f"\nOK: {len(archives)} archive(s) scanned, no leaked files "
          f"(internal-name check: {'on' if names_on else 'SKIPPED'}).")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
