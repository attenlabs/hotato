"""The crown-jewel packaging guard (2026-07-22 law).

``.gitignore`` does not keep a file out of a built sdist (setuptools assembles
it from ``MANIFEST.in`` against the working tree, independent of git), so a
gitignored internal / crown-jewel / secret file on disk can still ship to PyPI.
Three independent layers defend against that; this module pins all three:

  1. the ``MANIFEST.in`` excludes for the internal learned-layer artifacts;
  2. ``scripts/check_dist_no_leak.py`` flags an untracked or forbidden member
     and passes a clean, tracked one (the fail-closed scanner's logic);
  3. the scanner is actually WIRED into CI (sdist-guard) and the publish
     workflow, before any upload.
"""

import hashlib
import importlib.util
import io
import os
import stat
import sys
import tarfile
import zipfile

import pytest

from tests import _banned

# A synthetic name stands in for the real internal names, which live only in
# the maintainers' private ban list (scripts/private_banlist.py). Each test
# that needs a name check writes the canary's digest into a temp ban list.
_CANARY = "zzcanaryleak"                    # one-token name
_CANARY_PAIR = ("zzcanary", "pairleak")     # two-token name


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def canary_banlist(tmp_path, monkeypatch):
    path = tmp_path / "private-banlist.sha256"
    path.write_text(
        "# test ban list\n"
        f"{_sha(_CANARY)}  # canary name\n"
        f"{_sha(' '.join(_CANARY_PAIR))} internal  # canary pair\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOTATO_PRIVATE_BANLIST", str(path))
    monkeypatch.delenv("HOTATO_REQUIRE_PRIVATE_BANLIST", raising=False)
    return path


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCANNER_PATH = os.path.join(ROOT, "scripts", "check_dist_no_leak.py")
MANIFEST = os.path.join(ROOT, "MANIFEST.in")
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")


def _load_scanner():
    if not os.path.exists(SCANNER_PATH):
        pytest.skip("scripts/check_dist_no_leak.py not present (minimal sdist?)")
    spec = importlib.util.spec_from_file_location("hotato_check_dist_no_leak", SCANNER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- (2) the scanner's forbidden-pattern logic ------------------------------

@pytest.mark.parametrize("path", [
    "HANDOFF-lane-notes.md",
    "deploy/.env",
    "deploy/.env.production",
    "config/credentials.json",
    "keys/id_rsa",
    "certs/server.pem",
    ".claude/settings.json",
])
def test_forbidden_paths_are_flagged(path):
    scanner = _load_scanner()
    assert scanner._scan_forbidden(path) is not None, (
        f"{path!r} is an internal/secret path but the scanner did not flag it")


@pytest.mark.parametrize("path", [
    f"docs/{_CANARY.upper()}-BEHAVIOR-CARD.md",
    f"docs/{_CANARY.upper()}-FIX-POINTER.md",
    f"docs/{_CANARY}_behavior_card.py",
    f"tests/test_{_CANARY}_card.py",
    f"src/{_CANARY}/x.py",
    "notes/{}-{}.txt".format(*_CANARY_PAIR),
    "knowledge/{}/{}/CANON.md".format(*_CANARY_PAIR),
])
def test_banlisted_name_paths_are_flagged(path, canary_banlist):
    scanner = _load_scanner()
    assert scanner._scan_forbidden(path) is not None, (
        f"{path!r} names a ban-listed term but the scanner did not flag it")


@pytest.mark.parametrize("path", [
    "src/hotato/cli.py",
    "src/hotato/handoff.py",   # the public share-file module, not a note
    "hotato/handoff.py",
    "tests/test_scan.py",
    "docs/OBSERVE.md",
    "corpus/classes/build_classes.py",
    "examples/interrupted-tool-call/double-fire/voice_trace.jsonl",
    "deploy/control-plane/.env.example",   # a PUBLIC template, must pass
    "README.md",
    "PKG-INFO",
])
def test_clean_paths_pass(path):
    scanner = _load_scanner()
    assert scanner._scan_forbidden(path) is None, (
        f"{path!r} is a legitimate public file but the scanner flagged it")


def test_check_archive_flags_untracked_and_forbidden(tmp_path, canary_banlist):
    # An sdist member that is neither git-tracked nor build-generated is a leak,
    # and an internal-name path is a forbidden leak, independent of tracking.
    scanner = _load_scanner()
    tracked = {"src/hotato/cli.py", "README.md"}
    # Build a tiny tar.gz that looks like an sdist.
    p = tmp_path / "pkg-1.0.0.tar.gz"
    with tarfile.open(p, "w:gz") as tf:
        for member in [
            "pkg-1.0.0/src/hotato/cli.py",          # tracked -> ok
            "pkg-1.0.0/README.md",                   # tracked -> ok
            "pkg-1.0.0/PKG-INFO",                    # generated -> ok
            "pkg-1.0.0/scratch/notes.txt",           # UNTRACKED -> leak
            f"pkg-1.0.0/docs/{_CANARY.upper()}-FIX-POINTER.md",  # FORBIDDEN -> leak
        ]:
            data = b"x"
            if member.endswith("cli.py"):
                data = b"ok\n"
            info = tarfile.TarInfo(name=member)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    findings = scanner._check_archive(str(p), tracked)
    joined = "\n".join(findings)
    assert "scratch/notes.txt" in joined, "untracked member not caught"
    assert "-FIX-POINTER.md" in joined, "forbidden internal member not caught"
    assert "cli.py" not in joined and "README.md" not in joined and "PKG-INFO" not in joined


def test_check_archive_resolves_a_subdirectory_package_under_its_root(tmp_path):
    # packages/hotato-mcp builds its own sdist: its members are tracked under that
    # directory, not at the repository root.
    scanner = _load_scanner()
    tracked = {"packages/hotato-mcp/src/hotato_mcp/__init__.py",
               "packages/hotato-mcp/pyproject.toml"}
    p = tmp_path / "hotato_mcp-1.0.0.tar.gz"
    with tarfile.open(p, "w:gz") as tf:
        for member in ["hotato_mcp-1.0.0/src/hotato_mcp/__init__.py",
                       "hotato_mcp-1.0.0/pyproject.toml",
                       "hotato_mcp-1.0.0/PKG-INFO",
                       "hotato_mcp-1.0.0/src/hotato_mcp/scratch.py"]:
            info = tarfile.TarInfo(name=member)
            info.size = 1
            tf.addfile(info, io.BytesIO(b"x"))
    joined = "\n".join(scanner._check_archive(str(p), tracked, "packages/hotato-mcp"))
    assert "scratch.py" in joined
    assert "__init__.py" not in joined and "pyproject.toml" not in joined
    at_root = "\n".join(scanner._check_archive(str(p), tracked))
    assert "__init__.py" in at_root


# --- (1) the MANIFEST excludes ----------------------------------------------

def test_text_body_is_scanned_and_base64_ignored(canary_banlist):
    scanner = _load_scanner()
    assert scanner._scan_text(f"see the {_CANARY.upper()} card".encode()) is not None
    assert scanner._scan_text("/home/{}/{}/x".format(*_CANARY_PAIR).encode()) is not None
    blob = "A" * 40 + "/" + _CANARY.upper() + "+" + "B" * 40
    assert scanner._scan_text(blob.encode()) is None
    assert scanner._scan_text(b"plain public text") is None


def test_public_entries_are_not_refused_in_artifacts(tmp_path, monkeypatch):
    # A ``public`` entry (a name that legitimately ships, e.g. in LICENSE) is
    # refused in verdict text but never by the artifact scan.
    scanner = _load_scanner()
    path = tmp_path / "banlist"
    path.write_text(f"{_sha(_CANARY)} public\n", encoding="utf-8")
    monkeypatch.setenv("HOTATO_PRIVATE_BANLIST", str(path))
    assert scanner._scan_text(f"Copyright {_CANARY}".encode()) is None
    assert _banned.leaks(f"Copyright {_CANARY}")
    assert not _banned.leaks(f"Copyright {_CANARY}", internal_only=True)


def test_absent_banlist_skips_the_name_check_with_a_notice(tmp_path, monkeypatch, capsys):
    scanner = _load_scanner()
    monkeypatch.setenv("HOTATO_PRIVATE_BANLIST", str(tmp_path / "absent"))
    monkeypatch.delenv("HOTATO_REQUIRE_PRIVATE_BANLIST", raising=False)
    assert scanner._scan_forbidden(f"docs/{_CANARY}_behavior_card.py") is None
    assert scanner._scan_forbidden("deploy/.env") is not None   # structural still on
    err = capsys.readouterr().err
    assert err.count("notice: private ban list not found") == 1


@pytest.mark.parametrize("content", [None, "# only a comment\n\n"])
def test_required_banlist_absent_or_empty_exits_nonzero(tmp_path, monkeypatch, content):
    scanner = _load_scanner()
    path = tmp_path / "banlist"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setenv("HOTATO_PRIVATE_BANLIST", str(path))
    monkeypatch.setenv("HOTATO_REQUIRE_PRIVATE_BANLIST", "1")
    assert scanner.main([str(tmp_path / "pkg-1.0.0.tar.gz")]) == scanner.EXIT_ENV


def test_malformed_banlist_exits_nonzero(tmp_path, monkeypatch):
    scanner = _load_scanner()
    path = tmp_path / "banlist"
    path.write_text("not-a-digest\n", encoding="utf-8")
    monkeypatch.setenv("HOTATO_PRIVATE_BANLIST", str(path))
    monkeypatch.delenv("HOTATO_REQUIRE_PRIVATE_BANLIST", raising=False)
    assert scanner.main([str(tmp_path / "pkg-1.0.0.tar.gz")]) == scanner.EXIT_ENV


def test_manifest_and_gitignore_exclude_internal_artifacts_by_pattern():
    if not os.path.exists(MANIFEST):
        pytest.skip("MANIFEST.in not present (minimal sdist?)")
    with open(MANIFEST, encoding="utf-8") as fh:
        text = fh.read()
    for pat in ("*-BEHAVIOR-CARD.md", "*-FIX-POINTER.md", "*_behavior_card.py",
                "test_*_card.py"):
        assert pat in text, f"MANIFEST.in does not exclude {pat}"
    assert not _banned.leaks(text, internal_only=True), "MANIFEST.in spells an internal name"


# --- (3) the scanner is wired into CI and the publish workflow ---------------

def _all_workflow_text():
    if not os.path.isdir(WORKFLOWS):
        return ""
    parts = []
    for f in sorted(os.listdir(WORKFLOWS)):
        if f.endswith((".yml", ".yaml")):
            with open(os.path.join(WORKFLOWS, f), encoding="utf-8") as fh:
                parts.append(fh.read())
    return "\n".join(parts)


def test_scanner_is_wired_into_ci_and_publish():
    text = _all_workflow_text()
    if not text:
        pytest.skip("no workflow files present (minimal sdist?)")
    assert "scripts/check_dist_no_leak.py" in text, (
        "check_dist_no_leak.py is not invoked by any workflow; the fail-closed "
        "leak gate must run in CI (sdist-guard) and before the PyPI upload")
    # It must guard the publish path specifically, not only CI.
    pub = os.path.join(WORKFLOWS, "publish-pypi-oidc.yml")
    if os.path.exists(pub):
        with open(pub, encoding="utf-8") as fh:
            assert "check_dist_no_leak.py" in fh.read(), (
                "the publish workflow does not run the leak scan before upload")


def test_check_archive_flags_an_untracked_module_in_a_wheel(tmp_path):
    # A wheel-only scan once passed an untracked src/hotato/internal_scratch.py
    # (9 Dec 2026 mutation test): wheel members must be tracked under src/.
    scanner = _load_scanner()
    tracked = {"src/hotato/cli.py", "packages/hotato-mcp/src/hotato_mcp/__init__.py"}
    p = tmp_path / "hotato-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(p, "w") as zf:
        for member in ["hotato/cli.py",
                       "hotato-1.0.0.dist-info/METADATA",
                       "hotato-1.0.0.dist-info/RECORD",
                       "hotato/internal_scratch.py"]:
            zf.writestr(member, "x")
    joined = "\n".join(scanner._check_archive(str(p), tracked))
    assert "internal_scratch.py" in joined
    assert "cli.py" not in joined and "dist-info" not in joined
    m = tmp_path / "hotato_mcp-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(m, "w") as zf:
        zf.writestr("hotato_mcp/__init__.py", "x")
        zf.writestr("hotato_mcp-1.0.0.dist-info/METADATA", "x")
    assert scanner._check_archive(str(m), tracked, "packages/hotato-mcp") == []


def test_check_archive_flags_an_untracked_file_under_data_in_a_wheel(tmp_path):
    # *.data/ used to be exempt wholesale; the build produces none, so an
    # untracked member there must be reported.
    scanner = _load_scanner()
    tracked = {"src/hotato/cli.py"}
    p = tmp_path / "hotato-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(p, "w") as zf:
        for member in ["hotato/cli.py",
                       "hotato-1.0.0.dist-info/METADATA",
                       "hotato-1.0.0.data/data/share/hotato/scratch.txt"]:
            zf.writestr(member, "x")
    joined = "\n".join(scanner._check_archive(str(p), tracked))
    assert "scratch.txt" in joined
    assert "cli.py" not in joined and "dist-info" not in joined


def _archive(tmp_path, suffix, entries):
    """Use raw names (including the sdist wrapper) to exercise path checks."""
    path = tmp_path / ("pkg-1" + suffix)
    if suffix == ".whl":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in entries:
                zf.writestr(name, data)
    else:
        with tarfile.open(path, "w:gz") as tf:
            for name, data in entries:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return str(path)


@pytest.mark.parametrize("suffix,name", [
    (".tar.gz", "pkg-1/docs/sub/.env"),
    (".whl", "pkg/sub/SeCrEtS.YaML"),
    (".whl", ".claude/settings.json"),
    (".tgz", "HANDOFF-notes/README.md"),
    (".whl", "pkg-1.dist-info/../METADATA"),
    (".whl", "/pkg/ok.py"),
    (".whl", r"pkg\..\ok.py"),
    (".tar.gz", "../README.md"),
    (".tar.gz", "/README.md"),
    (".tar.gz", "pkg-1/a/../setup.cfg"),
    (".tar.gz", "C:/README.md"),
])
def test_bad_paths_even_when_tracked(tmp_path, suffix, name):
    scanner = _load_scanner()
    path = _archive(tmp_path, suffix, [(name, b"public")])
    tracked = {name, name.partition("/")[2]}
    hits = scanner._check_archive(path, tracked)
    # zipfile turns the running system's own separator into "/" (Windows: a backslash).
    shown = name.replace(os.sep, "/")
    assert hits and shown in hits[0] and "UNTRACKED" not in hits[0]


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_non_file_tar_entries_are_refused(tmp_path, kind):
    path = tmp_path / "pkg-1.tar.gz"
    with tarfile.open(path, "w:gz") as tf:
        tf.addfile(tarfile.TarInfo("pkg-1/PKG-INFO"))
        info = tarfile.TarInfo("pkg-1/alias")
        info.type, info.linkname = kind, "pkg-1/PKG-INFO"
        tf.addfile(info)
    assert "alias" in "\n".join(_load_scanner()._check_archive(str(path), {"alias"}))


def test_zip_symlink_refused(tmp_path):
    info = zipfile.ZipInfo("pkg/link")
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    path = _archive(tmp_path, ".whl", [(info, b"target")])
    assert "pkg/link" in "\n".join(_load_scanner()._check_archive(path, {"src/pkg/link"}))


@pytest.mark.parametrize("name,data", [("pkg/", b""), ("pkg/", b"body"), ("../", b"")])
def test_wheel_directory_must_be_safe_and_empty(tmp_path, name, data):
    path = _archive(tmp_path, ".whl", [(name, data), ("pkg/ok.py", b"")])
    hits = _load_scanner()._check_archive(path, {"src/pkg/ok.py"})
    assert bool(hits) == bool(data or name == "../")


def test_default_scan_also_checks_tgz(tmp_path, monkeypatch):
    scanner = _load_scanner()
    monkeypatch.setattr(scanner, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(scanner, "_git_tracked", lambda: {"src/pkg/ok.py"})
    dist = tmp_path / "dist"
    dist.mkdir()
    _archive(dist, ".whl", [("pkg/ok.py", b"ok")])
    _archive(dist, ".tgz", [("pkg-1/.env", b"private")])
    assert scanner.main([]) == scanner.EXIT_LEAK


@pytest.mark.parametrize("suffix", [".whl", ".tar.gz"])
@pytest.mark.parametrize("damage", ["empty", "zero-byte", "truncated"])
def test_unreadable_or_empty_archive_refuses_release(tmp_path, monkeypatch, capsys, suffix, damage):
    scanner = _load_scanner()
    monkeypatch.setattr(scanner, "_git_tracked", lambda: {"pkg/ok.py", "ok.py"})
    path = _archive(tmp_path, suffix, [] if damage == "empty" else [("pkg/ok.py", b"ok")])
    if damage != "empty":
        # Losing only the gzip trailer must not pass just because tar sees EOF.
        os.truncate(path, 0 if damage == "zero-byte" else os.path.getsize(path) - 8)
    assert scanner.main([path]) == scanner.EXIT_LEAK
    out = capsys.readouterr()
    assert "REFUSE" in out.err and "clean:" not in out.out


def test_unreadable_zip_entry_refused(tmp_path):
    path = tmp_path / "pkg.whl"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("pkg/ok.py", b"original")
    path.write_bytes(path.read_bytes().replace(b"original", b"tampered"))
    assert _load_scanner()._check_archive(str(path), {"src/pkg/ok.py"})


def test_missing_tar_entry_body_refused(tmp_path, monkeypatch):
    path = _archive(tmp_path, ".tar.gz", [("pkg-1/README.md", b"ok")])
    monkeypatch.setattr(tarfile.TarFile, "extractfile", lambda *_: None)
    assert _load_scanner()._check_archive(path, {"README.md"})


@pytest.mark.parametrize("suffix", [".tar.gz", ".whl"])
def test_duplicate_name_cannot_hide_first_body(tmp_path, canary_banlist, suffix):
    entries = [("pkg/ok.py", _CANARY.encode()), ("pkg/ok.py", b"ok")]
    if suffix == ".whl":
        with pytest.warns(UserWarning, match="Duplicate name"):
            path = _archive(tmp_path, suffix, entries)
    else:
        path = _archive(tmp_path, suffix, entries)
    assert _load_scanner()._check_archive(path, {"src/pkg/ok.py", "ok.py"})


@pytest.mark.parametrize("name", [
    "config/secret.toml", "SeCrEtS.csv", "cert.pem.bak", ".env.example.local",
    "__editable__.pkg-1.pth", "__editable___pkg_finder.py", "pkg.egg-link",
    "build/lib/pkg/local.py", "dist/local.txt", "weights.safetensors", "calls/private.wav",
])
def test_tracked_but_not_release_files(tmp_path, name):
    path = _archive(tmp_path, ".whl", [(name, b"plain")])
    hits = _load_scanner()._check_archive(path, {"src/" + name})
    assert hits and "FORBIDDEN" in hits[0] and name in hits[0]


@pytest.mark.parametrize("name", ["bundle.zip", "report.txt"])
def test_nested_zip_not_treated_as_opaque_data(tmp_path, name):
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("config/.env", b"private")
    path = _archive(tmp_path, ".tar.gz", [("pkg-1/" + name, inner.getvalue())])
    hits = _load_scanner()._check_archive(path, {name})
    assert hits and name in hits[0]


@pytest.mark.parametrize("secret", [
    b"-----BEGIN " + b"PRIVATE KEY-----",
    b"-----BEGIN OPENSSH " + b"PRIVATE KEY-----",
    b"sk-" + b"aB39" * 16,  # long enough to otherwise disappear as base64
    b"AKIA" + b"9" * 16,
    b"API_KEY=" + b"f01" * 10,
])
def test_secret_in_allowed_text_without_echoing_value(tmp_path, secret):
    path = _archive(tmp_path, ".whl", [("pkg/config.py", b"# config\n" + secret)])
    hits = _load_scanner()._check_archive(path, {"src/pkg/config.py"})
    assert hits and "pkg/config.py" in hits[0] and secret.decode() not in str(hits)


@pytest.mark.parametrize("data", [
    b"\0" * 2048, b"\xff" * 2048, b"\x01" * 2048, b"RIFF1234WAVE" + b"x" * 512,
])
def test_renamed_binary_not_ignored(tmp_path, data):
    path = _archive(tmp_path, ".whl", [("pkg/data.txt", data)])
    assert _load_scanner()._check_archive(path, {"src/pkg/data.txt"})


@pytest.mark.parametrize("suffix", [".tar.gz", ".whl"])
def test_oversize_file_refused_not_skipped(tmp_path, monkeypatch, suffix):
    scanner = _load_scanner()
    # Exercise the same limit with a small compressed fixture.
    monkeypatch.setattr(scanner, "_MAX_TEXT_BYTES", 1024)
    path = _archive(tmp_path, suffix, [("pkg/model.dat", b"\0" * 2048)])
    hits = scanner._check_archive(path, {"model.dat", "src/pkg/model.dat"})
    assert hits and "size" in hits[0].lower()


@pytest.mark.parametrize("suffix,name", [
    (".tar.gz", "pkg-1/src/pkg.egg-info/scratch.txt"),
    (".tar.gz", "pkg-1/scratch/pkg.egg-info/PKG-INFO"),
    (".tar.gz", "pkg-1/notes/setup.cfg"),
    (".tar.gz", "pkg-1/notes/PKG-INFO"),
    (".whl", "pkg-1.dist-info/local.py"),
    (".whl", "pkg-1.dist-info/direct_url.json"),
    (".whl", "pkg-1.dist-info/licenses/notes/private.txt"),
])
def test_generated_directories_not_blanket_exempt(tmp_path, suffix, name):
    path = _archive(tmp_path, suffix, [(name, b"local")])
    assert _load_scanner()._check_archive(path, set())


def test_generated_metadata_still_checked_for_secrets(tmp_path):
    path = _archive(tmp_path, ".whl", [("pkg-1.dist-info/METADATA", b"sk-" + b"x" * 32)])
    assert _load_scanner()._check_archive(path, set())


def test_asset_name_does_not_exempt_text_from_private_name_scan(tmp_path, canary_banlist):
    name = "hotato/data/silero_vad.onnx"
    path = _archive(tmp_path, ".whl", [(name, _CANARY.encode())])
    assert _load_scanner()._check_archive(path, {"src/" + name})


def test_companion_does_not_inherit_core_asset_exemption(tmp_path):
    root = "packages/hotato-mcp"
    name = "hotato/data/silero_vad.onnx"
    path = _archive(tmp_path, ".whl", [(name, b"\0model")])
    assert _load_scanner()._check_archive(path, {root + "/src/" + name}, root)


def test_sdist_ships_speech_stems(tmp_path, monkeypatch):
    scanner = _load_scanner()
    # Use the release manifest in a full checkout. Minimal test trees don't
    # contain it, so exercise the same paths with a temporary include.
    if not os.path.exists(MANIFEST):
        monkeypatch.setattr(scanner, "REPO_ROOT", tmp_path)
        (tmp_path / "MANIFEST.in").write_text(
            "recursive-include examples/speech/stems *.wav\n", encoding="utf-8")
    tracked = {
        f"examples/speech/stems/{scenario}/{stem}.wav"
        for scenario in ("lat-02-prompt-response-sluggish", "lat-03-prompt-response-overeager")
        for stem in ("agent0", "agent1", "caller0")
    }
    entries = [("pkg-1/" + name, b"RIFF1234WAVE\0") for name in tracked]
    path = _archive(tmp_path, ".tar.gz", entries)
    assert scanner._check_archive(path, tracked) == []


@pytest.mark.parametrize("name", ["scratch/private.wav", "examples/speech/private.wav",
                                   "examples/speech/stems/new/private.onnx"])
def test_sdist_refuses_tracked_assets_outside_includes(tmp_path, monkeypatch, name):
    scanner = _load_scanner()
    monkeypatch.setattr(scanner, "REPO_ROOT", tmp_path)
    (tmp_path / "MANIFEST.in").write_text(
        "recursive-include examples/speech/stems *.wav\n", encoding="utf-8")
    # An archive must not be able to grant itself permission to ship a file.
    path = _archive(tmp_path, ".tar.gz", [
        ("pkg-1/MANIFEST.in", b"global-include *.wav *.onnx\n"),
        ("pkg-1/" + name, b"\0asset"),
    ])
    hits = scanner._check_archive(path, {"MANIFEST.in", name})
    assert len(hits) == 1 and "FORBIDDEN" in hits[0] and name in hits[0]


def test_new_manifest_asset_needs_both_inclusion_and_tracking(tmp_path, monkeypatch):
    scanner = _load_scanner()
    monkeypatch.setattr(scanner, "REPO_ROOT", tmp_path)
    manifest = tmp_path / "MANIFEST.in"
    name = "examples/new-demo/session/caller.wav"
    path = _archive(tmp_path, ".tar.gz", [("pkg-1/" + name, b"\0asset")])
    manifest.write_text("include examples/new-demo/*.wav\n", encoding="utf-8")
    assert scanner._check_archive(path, {name})  # a single * can't cross /
    manifest.write_text("include examples/new-demo/*/*.wav\n", encoding="utf-8")
    assert scanner._check_archive(path, {name}) == []
    assert "UNTRACKED" in "\n".join(scanner._check_archive(path, set()))
    assert scanner._check_archive(path, {"packages/hotato-mcp/" + name}, "packages/hotato-mcp")
    wheel = _archive(tmp_path, ".whl", [(name, b"\0asset")])
    assert scanner._check_archive(wheel, {"src/" + name})


def test_manifest_order_and_pruning_for_sdist_media(tmp_path, monkeypatch):
    scanner = _load_scanner()
    monkeypatch.setattr(scanner, "REPO_ROOT", tmp_path)
    (tmp_path / "MANIFEST.in").write_text(
        "graft examples\n"
        "prune examples/rendered\n"
        "recursive-exclude examples *.onnx *.mp3\n"
        "global-exclude *.wav\n"
        "recursive-include examples/speech/stems *.wav  # public stems\n"
        "exclude examples/speech/stems/local.wav\n"
        "include docs/assets/*.png\n", encoding="utf-8")
    allowed = {"examples/speech/stems/new/voice.wav", "docs/assets/demo.png", "examples/demo.gif"}
    denied = {"examples/rendered/demo.png", "examples/weights.onnx", "examples/private.wav",
              "examples/speech/stems/local.wav", "docs/assets/nested/demo.png",
              "examples/speech/stems/disguised.txt"}
    entries = [("pkg-1/" + name, b"\0asset") for name in allowed | denied]
    path = _archive(tmp_path, ".tar.gz", entries)
    hits = scanner._check_archive(path, allowed | denied)
    assert {hit.split("pkg-1/")[-1] for hit in hits} == denied


def test_manifest_relative_include_and_exclusion(tmp_path, monkeypatch):
    scanner = _load_scanner()
    monkeypatch.setattr(scanner, "REPO_ROOT", tmp_path)
    (tmp_path / "MANIFEST.in").write_text(
        "recursive-include ./examples *.wav\n"
        "prune ./examples/local\n", encoding="utf-8")
    tracked = {"examples/new/voice.wav", "examples/local/voice.wav"}
    path = _archive(tmp_path, ".tar.gz", [("pkg-1/" + name, b"\0audio") for name in tracked])
    hits = scanner._check_archive(path, tracked)
    assert len(hits) == 1 and "examples/local/voice.wav" in hits[0]


def test_package_data_star_does_not_select_hidden_recording(tmp_path):
    name = "hotato/data/audio/.local.wav"
    path = _archive(tmp_path, ".whl", [(name, b"\0audio")])
    assert _load_scanner()._check_archive(path, {"src/" + name})


@pytest.mark.parametrize("suffix", [".tar.gz", ".whl"])
def test_package_assets_follow_build_globs(tmp_path, monkeypatch, suffix):
    scanner = _load_scanner()
    monkeypatch.setattr(scanner, "REPO_ROOT", tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.setuptools.package-data]\n'
        'hotato = ["data/new/*.wav", "data/next.onnx", "data/*.json"]\n'
        '[tool.setuptools.exclude-package-data]\n'
        'hotato = ["data/new/private.wav"]\n', encoding="utf-8")
    allowed = {"hotato/data/new/voice.wav", "hotato/data/next.onnx"}
    denied = {"hotato/data/new/local/voice.wav", "hotato/data/new/private.wav",
              "hotato/data/hidden.json", "hotato/data/silero_vad.onnx"}
    prefix = "pkg-1/src/" if suffix == ".tar.gz" else ""
    entries = [(prefix + name, b"\0asset") for name in allowed | denied]
    path = _archive(tmp_path, suffix, entries)
    hits = scanner._check_archive(path, {"src/" + name for name in allowed | denied})
    assert {hit.split(": ")[-1] for hit in hits} == {prefix + name for name in denied}


@pytest.mark.parametrize("old_python", [False, True])
def test_wheel_audio_globs_are_not_limited_to_example_suffix(tmp_path, monkeypatch, old_python):
    if old_python:
        monkeypatch.setitem(sys.modules, "tomllib", None)
    names = {"hotato/data/audio/next.wav", "hotato/data/demo/failing/audio/next.wav"}
    path = _archive(tmp_path, ".whl", [(name, b"\0audio") for name in names])
    assert _load_scanner()._check_archive(path, {"src/" + name for name in names}) == []


def test_bad_build_rules_fail_closed(tmp_path, monkeypatch):
    scanner = _load_scanner()
    monkeypatch.setattr(scanner, "REPO_ROOT", tmp_path)
    (tmp_path / "MANIFEST.in").write_text("graft examples\nprune\n", encoding="utf-8")
    path = _archive(tmp_path, ".tar.gz", [("pkg-1/examples/new.wav", b"\0audio")])
    assert "build rules" in "\n".join(scanner._check_archive(path, {"examples/new.wav"}))


def test_public_sdist_assets_and_metadata(tmp_path):
    tracked = {
        "src/hotato/data/audio/01-hard-interruption.example.wav",
        "src/hotato/data/demo/failing/audio/fd-01-missed-interruption.example.wav",
        "src/hotato/data/silero_vad.onnx",
        "tests/fixtures/dtmf/conformant.wav",
    }
    entries = [("pkg-1/" + name, b"\0asset") for name in tracked]
    entries.extend(("pkg-1/" + name, b"public") for name in [
        "PKG-INFO", "setup.cfg", "src/hotato.egg-info/PKG-INFO",
        "src/hotato.egg-info/SOURCES.txt", "src/hotato.egg-info/dependency_links.txt",
        "src/hotato.egg-info/entry_points.txt", "src/hotato.egg-info/requires.txt",
        "src/hotato.egg-info/top_level.txt",
    ])
    path = _archive(tmp_path, ".tar.gz", entries)
    assert _load_scanner()._check_archive(path, tracked) == []


def test_public_wheel_assets_licenses_and_templates(tmp_path):
    entries = [("hotato/data/silero_vad.onnx", b"\0asset"),
               ("hotato/data/audio/01-hard-interruption.example.wav", b"RIFF1234WAVE\0"),
               ("hotato/py.typed", b""),
               ("hotato/.env.example", b"API_KEY=${YOUR_API_KEY}")]
    tracked = {"src/" + name for name, _ in entries}
    entries.extend(("hotato-2.8.0.dist-info/" + name, b"public") for name in [
        "METADATA", "WHEEL", "RECORD", "entry_points.txt", "top_level.txt",
        "licenses/LICENSE", "licenses/NOTICE", "licenses/THIRD-PARTY-NOTICES.md",
        "licenses/LICENSES/PyRIT-MIT.txt",
    ])
    path = _archive(tmp_path, ".whl", entries)
    scanner = _load_scanner()
    assert scanner._check_archive(path, tracked) == []
    assert "silero_vad.onnx" in "\n".join(scanner._check_archive(path, set()))
