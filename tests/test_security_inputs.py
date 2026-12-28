"""Hostile or mistaken inputs that hotato must refuse. Every file and key is made up."""

import argparse
import hashlib
import io
import json
import urllib.request
import zipfile

import pytest

from hotato import capture, cloud_cli, contract, mcp_limits
from hotato.cloud import connections


def _pack(path):
    body = b"made up"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("a.txt", body)
        zf.writestr(contract.MANIFEST_NAME,
                    json.dumps({"a.txt": hashlib.sha256(body).hexdigest()}))
    return str(path)


def test_force_unpack_keeps_a_folder_of_user_files(tmp_path):
    out = tmp_path / "work"
    out.mkdir()
    (out / "notes.txt").write_text("keep")
    with pytest.raises(ValueError, match="will not replace"):
        contract.unpack_contract(_pack(tmp_path / "p.hotato"), str(out), force=True)
    assert (out / "notes.txt").read_text() == "keep"


def test_force_unpack_still_replaces_empty_and_earlier_unpack(tmp_path):
    pack = _pack(tmp_path / "p.hotato")
    out = tmp_path / "out"
    out.mkdir()
    contract.unpack_contract(pack, str(out), force=True)
    (out / "contract.json").write_text("{}")
    contract.unpack_contract(pack, str(out), force=True)
    assert [p.name for p in out.iterdir()] == ["a.txt"]


@pytest.mark.parametrize("tail", ["/", "/."])
def test_force_unpack_keeps_a_linked_folder_named_with_a_tail(tmp_path, tail):
    real = tmp_path / "real"
    real.mkdir()
    (real / "contract.json").write_text("{}")
    (real / "keep.txt").write_text("keep")
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="will not replace"):
        contract.unpack_contract(_pack(tmp_path / "p.hotato"),
                                 str(tmp_path / "link") + tail, force=True)
    assert (real / "keep.txt").read_text() == "keep"
    assert (real / "contract.json").exists()


@pytest.mark.parametrize("name", ["my-notes.txt", "traces/my-notes.txt"])
def test_force_unpack_keeps_user_files_beside_a_contract(tmp_path, name):
    out = tmp_path / "work"
    (out / name).parent.mkdir(parents=True)
    (out / "contract.json").write_text("{}")
    (out / name).write_text("keep")
    with pytest.raises(ValueError, match="will not replace"):
        contract.unpack_contract(_pack(tmp_path / "p.hotato"), str(out), force=True)
    assert (out / name).read_text() == "keep"
    assert not list(tmp_path.glob(".hotato-unpack-tmp-*"))


@pytest.mark.parametrize("header", ["X-CEKURA-API-KEY", "X-Auth-Token", "Api-Key", "My-Own-Key"])
def test_redirect_to_another_host_drops_any_key_header(monkeypatch, header):
    monkeypatch.setattr(capture, "_resolve_host_addresses", lambda h: ["8.8.8.8"])
    req = urllib.request.Request("https://a.example/x",
                                 headers={header: "TESTKEY-1234", "Accept": "text/plain"})
    handler = capture._CredentialSafeRedirectHandler()
    new = handler.redirect_request(req, None, 302, "Found", {}, "https://b.example/y")
    assert "TESTKEY-1234" not in str(new.header_items())
    assert new.get_header("Accept") == "text/plain"
    same = handler.redirect_request(req, None, 302, "Found", {}, "https://a.example/y")
    assert "TESTKEY-1234" in str(same.header_items())


def test_redirect_guard_still_applies_on_a_second_redirect(monkeypatch):
    monkeypatch.setattr(capture, "_resolve_host_addresses", lambda h: ["8.8.8.8"])
    seen = []
    req = urllib.request.Request("https://a.example/x")
    req.hotato_redirect_guard = seen.append
    handler = capture._CredentialSafeRedirectHandler()
    new = handler.redirect_request(req, None, 302, "Found", {}, "https://a.example/y")
    handler.redirect_request(new, None, 302, "Found", {}, "https://a.example/z")
    assert seen == ["https://a.example/y", "https://a.example/z"]


def test_assistant_tools_refuse_a_folder_that_holds_home(tmp_path, monkeypatch):
    home = tmp_path / "ann"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # what Windows reads
    monkeypatch.chdir(tmp_path)
    with pytest.raises(mcp_limits.Refused, match="project folder"):
        mcp_limits.workspace_path("ann/secret.txt")


def _suite(root, ref, scenario=None):
    (root / "suite.json").write_text(json.dumps({
        "kind": "hotato.suite", "version": 1, "suite_id": "s", "name": "s", "tests": [ref]}))
    if scenario:
        (root / "t.json").write_text(json.dumps({"scenario": scenario}))
    return {"action": "run_suite", "suite": "suite.json", "agent": "a"}


@pytest.mark.parametrize("ref", [".env2", "outside", "sub/../.env2", "plain-link"])
@pytest.mark.parametrize("through_test", [False, True])
def test_assistant_tools_refuse_suite_refs_to_hidden_or_outside_files(
        tmp_path, monkeypatch, ref, through_test):
    root = tmp_path / "project"
    (root / "sub").mkdir(parents=True)
    monkeypatch.chdir(root)
    (root / ".env2").write_text("KEY=TESTKEY-1234")
    (root / "plain-link").symlink_to(root / ".env2")
    (tmp_path / "secret.txt").write_text("TESTKEY-1234")
    if ref == "outside":
        ref = str(tmp_path / "secret.txt")
    args = _suite(root, "t.json", ref) if through_test else _suite(root, ref)
    with pytest.raises(mcp_limits.Refused):
        mcp_limits.check_arguments("scenario", args)


def test_assistant_tools_still_accept_a_suite_of_project_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "suites").mkdir()
    (tmp_path / "s.yaml").write_text("{}")
    (tmp_path / "t.json").write_text(json.dumps({"scenario": "s.yaml"}))
    args = _suite(tmp_path / "suites", "../t.json")
    args["suite"] = "suites/suite.json"
    mcp_limits.check_arguments("scenario", args)


def test_pack_does_not_write_through_a_planted_link(tmp_path):
    bundle = tmp_path / "x.hotato"
    bundle.mkdir()
    (bundle / "contract.json").write_text("{}")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (tmp_path / "x.pack.part").symlink_to(victim)
    out = tmp_path / "x.pack"
    contract.pack_contract(str(bundle), out_path=str(out))
    assert victim.read_text() == "keep"
    assert not out.is_symlink() and zipfile.is_zipfile(out)


def test_push_error_does_not_print_the_password_in_the_url(monkeypatch, capsys):
    def fail(*a, **k):
        raise OSError("no route")

    monkeypatch.setattr(cloud_cli, "push", fail)
    args = argparse.Namespace(url="https://u:TESTKEY-1234@host.example", project="p",
                              token="TOKEN-12345", path=".", allow_insecure=False)
    assert cloud_cli._cmd_push(args) == 2
    printed = capsys.readouterr().err
    assert "host.example" in printed and "TESTKEY-1234" not in printed


def test_withdrawn_site_local_address_is_refused(monkeypatch):
    monkeypatch.delenv("HOTATO_ALLOW_PRIVATE_URLS", raising=False)
    with pytest.raises(ValueError, match="non-public"):
        capture._reject_private_host("fec0::1", "a test download")


def test_redirect_to_another_host_drops_the_google_key(monkeypatch):
    monkeypatch.setattr(capture, "_resolve_host_addresses", lambda h: ["8.8.8.8"])
    req = urllib.request.Request("https://a.example/x",
                                 headers={"x-goog-api-key": "TESTKEY-1234"})
    new = capture._CredentialSafeRedirectHandler().redirect_request(
        req, None, 302, "Found", {}, "https://b.example/y")
    assert "TESTKEY-1234" not in str(new.header_items())


@pytest.mark.parametrize("address", ["100.64.0.1", "100.100.100.200"])
def test_shared_address_space_is_refused(monkeypatch, address):
    monkeypatch.delenv("HOTATO_ALLOW_PRIVATE_URLS", raising=False)
    with pytest.raises(ValueError, match="non-public"):
        capture._reject_private_host(address, "a test download")


def test_assistant_tools_refuse_paths_in_root_or_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # what Windows reads
    for folder in ("/", tmp_path):
        monkeypatch.chdir(folder)
        with pytest.raises(mcp_limits.Refused, match="project folder"):
            mcp_limits.workspace_path("a.txt")
    (tmp_path / "project").mkdir()
    monkeypatch.chdir(tmp_path / "project")
    assert mcp_limits.workspace_path("a.txt").name == "a.txt"


def test_assistant_tools_refuse_hidden_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("KEY=TESTKEY-1234")
    with pytest.raises(mcp_limits.Refused, match="hidden"):
        mcp_limits.check_arguments("judge", {"reference": ".env"})
    mcp_limits.check_arguments("judge", {"reference": ".hotato/ref.txt"})
    with pytest.raises(mcp_limits.Refused, match="hidden"):
        mcp_limits.check_arguments("pin", {"ref": "apx-000000000000", "from": ".priv"})
    mcp_limits.check_arguments("pin", {"ref": "apx-000000000000", "from": "hotato-output"})
    mcp_limits.check_arguments("check", {"from": "vapi"})


def test_platform_key_requests_use_the_safe_redirect_handler(monkeypatch):
    seen = []
    monkeypatch.setattr(capture, "_ensure_safe_opener", lambda: seen.append(1))
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=None: io.BytesIO(b"[]"))
    assert connections._vendor_json(
        "vapi", "GET", "https://api.vapi.ai/assistant", "TESTKEY-1234") == []
    assert seen
