"""The one-command console self-host: the compose stack, Dockerfile.cloud, the
start script (deploy/cloud-start.py), the Render / Fly / Railway configs, the Helm
chart and the image release workflow.

None of this needs Docker, Helm or a network: the configs are parsed and checked
against the files they name. `docker compose config` and `helm lint` run only
when those tools are present. The start script's settings logic is standard
library; its database steps run when the console extra is installed.
"""
from __future__ import annotations

import fnmatch
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parents[1]
COMPOSE = REPO / "docker-compose.yml"
DOCKERFILE_CLOUD = REPO / "Dockerfile.cloud"
START = REPO / "deploy" / "cloud-start.py"
CHART = REPO / "deploy" / "helm" / "hotato"
WORKFLOW = REPO / ".github" / "workflows" / "docker-cloud.yml"
SELF_HOST = REPO / "docs" / "retired" / "SELF-HOST.md"


def _load_start():
    spec = importlib.util.spec_from_file_location("hotato_cloud_start", START)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


start = _load_start()


@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _env(svc: dict) -> dict:
    env = svc.get("environment", {}) or {}
    if isinstance(env, list):
        env = dict(e.split("=", 1) for e in env if "=" in e)
    return env


# =========================================================================
# docker-compose.yml: the console stack is the default
# =========================================================================

def test_compose_default_stack_is_console_postgres_and_secrets(compose):
    services = compose["services"]
    default = sorted(n for n, s in services.items() if not s.get("profiles"))
    assert default == ["console", "db", "secrets"]


def test_compose_builds_reference_existing_files(compose):
    for name, svc in compose["services"].items():
        build = svc.get("build")
        if not build:
            assert "image" in svc, f"{name} has neither build nor image"
            continue
        ctx = REPO / build.get("context", ".")
        assert ctx.is_dir(), f"{name}: build context {ctx} missing"
        assert (ctx / build.get("dockerfile", "Dockerfile")).is_file(), \
            f"{name}: dockerfile missing"
    assert compose["services"]["console"]["build"]["dockerfile"] == "Dockerfile.cloud"


def test_compose_env_files_exist_or_are_optional(compose):
    for name, svc in compose["services"].items():
        for ef in svc.get("env_file", []) or []:
            if isinstance(ef, str):
                assert (REPO / ef).is_file(), f"{name}: env_file {ef} missing"
            elif ef.get("required", True):
                assert (REPO / ef["path"]).is_file(), f"{name}: env_file {ef} missing"


def test_compose_named_volumes_are_declared(compose):
    declared = set(compose.get("volumes", {}))
    for name, svc in compose["services"].items():
        for mount in svc.get("volumes", []) or []:
            src = str(mount).split(":", 1)[0]
            if src.startswith((".", "/")):
                assert (REPO / src).exists(), f"{name}: bind source {src} missing"
            else:
                assert src in declared, f"{name}: volume {src!r} not declared"


def test_compose_console_waits_for_db_and_db_for_secrets(compose):
    s = compose["services"]
    assert s["console"]["depends_on"]["db"]["condition"] == "service_healthy"
    assert s["db"]["depends_on"]["secrets"]["condition"] == "service_completed_successfully"
    assert "healthcheck" in s["db"]
    assert not s["db"].get("ports"), "Postgres must publish no port"
    assert not s["secrets"].get("ports")


def test_compose_console_publishes_loopback_8080(compose):
    ports = compose["services"]["console"]["ports"]
    assert ports == ["127.0.0.1:${HOTATO_PORT:-8080}:8080"]


def test_compose_console_and_db_share_the_password_file(compose):
    s = compose["services"]
    path = _env(s["db"])["POSTGRES_PASSWORD_FILE"]
    assert _env(s["console"])["POSTGRES_PASSWORD_FILE"] == path
    # the file lives on the volume the secrets job writes
    secrets_mount = next(m for m in s["secrets"]["volumes"] if m.startswith("hotato-secrets:"))
    written_dir = secrets_mount.split(":")[1]
    assert "f=%s/postgres_password" % written_dir in s["secrets"]["command"][0]
    for svc in ("db", "console"):
        mount = next(m for m in s[svc]["volumes"] if m.startswith("hotato-secrets:"))
        assert path.startswith(mount.split(":")[1] + "/")
        assert mount.endswith(":ro")


def test_compose_secrets_job_escapes_its_shell_variables(compose):
    """Compose interpolates `$VAR`/`${VAR}` itself; the job's shell variables
    must be `$$`-escaped so they reach the shell."""
    script = compose["services"]["secrets"]["command"][0]
    assert "$$f" in script
    assert not re.search(r"(?<!\$)\$(?!\$)", script.replace("$$", "")), \
        "an unescaped $ in the secrets job would be interpolated by compose"


def test_compose_console_settings(compose):
    env = _env(compose["services"]["console"])
    assert env["POSTGRES_HOST"] == "db"
    assert env["HOTATO_STATE_DIR"] == "/var/lib/hotato"
    assert env["HOTATO_SEED_DEMO"] == "${HOTATO_SEED_DEMO:-true}"
    # no colon: an empty value in .env turns the demo org off
    assert env["HOTATO_CLOUD_DEMO_ORG"] == "${HOTATO_CLOUD_DEMO_ORG-demo}"
    mounts = compose["services"]["console"]["volumes"]
    assert "hotato-state:/var/lib/hotato" in mounts


def test_cloud_compose_file_still_parses():
    data = yaml.safe_load((REPO / "docker-compose.cloud.yml").read_text(encoding="utf-8"))
    assert data["services"]["app"]["build"]["dockerfile"] == "Dockerfile.cloud"


def test_env_example_names_the_console_settings():
    text = (REPO / "deploy" / "hotato.env.example").read_text(encoding="utf-8")
    for key in ("HOTATO_PORT", "HOTATO_SEED_DEMO", "HOTATO_ADMIN_EMAIL", "HOTATO_CLOUD_SECRET",
                "POSTGRES_PASSWORD", "DATABASE_URL", "COMPOSE_PROFILES", "cp deploy/hotato.env.example .env"):
        assert key in text


def test_dot_env_is_ignored_by_git_and_docker():
    gitignore = REPO / ".gitignore"
    if gitignore.is_file():          # absent from an extracted sdist
        assert ".env" in gitignore.read_text(encoding="utf-8").split()
    assert ".env" in (REPO / ".dockerignore").read_text(encoding="utf-8").split()


# =========================================================================
# Dockerfile.cloud
# =========================================================================

def _dockerignored(rel: str) -> bool:
    """.dockerignore semantics for one path: the last matching pattern wins."""
    ignored = False
    for line in (REPO / ".dockerignore").read_text(encoding="utf-8").splitlines():
        pat = line.strip()
        if not pat or pat.startswith("#"):
            continue
        neg = pat.startswith("!")
        pat = pat[1:] if neg else pat
        pat = pat.lstrip("/").replace("**/", "")
        parts = rel.split("/")
        prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
        if any(fnmatch.fnmatch(p, pat) for p in prefixes) or fnmatch.fnmatch(parts[-1], pat):
            ignored = not neg
    return ignored


def _copy_sources(text: str):
    for line in text.splitlines():
        m = re.match(r"\s*COPY\s+(?!--from)(.+)", line)
        if m:
            for src in m.group(1).split()[:-1]:
                yield src


def test_dockerfile_cloud_copy_sources_exist_and_reach_the_build():
    text = DOCKERFILE_CLOUD.read_text(encoding="utf-8")
    srcs = list(_copy_sources(text))
    assert "README.pypi.md" in srcs and "deploy/cloud-start.py" in srcs
    for src in srcs:
        assert (REPO / src).exists(), f"COPY source {src} missing"
        assert not _dockerignored(src), f"COPY source {src} is excluded by .dockerignore"


def test_dockerfile_cloud_runs_non_root_with_healthcheck_and_entrypoint():
    text = DOCKERFILE_CLOUD.read_text(encoding="utf-8")
    users = re.findall(r"(?m)^USER\s+(\S+)", text)
    assert users and users[-1] not in ("root", "0")
    assert re.search(r"(?m)^HEALTHCHECK\b", text) and "/healthz" in text
    assert 'ENTRYPOINT ["python", "/opt/hotato-deploy/cloud-start.py"]' in text
    assert "chown hotato:hotato /var/lib/hotato" in text


# =========================================================================
# deploy/cloud-start.py: settings logic (standard library)
# =========================================================================

def test_start_script_compiles_and_is_executable():
    import py_compile
    py_compile.compile(str(START), doraise=True)
    assert os.access(START, os.X_OK)


def test_read_value_prefers_env_then_file(tmp_path):
    f = tmp_path / "s"
    f.write_text("from-file\n")
    assert start.read_value({"X": " v ", "X_FILE": str(f)}, "X") == ("v", "env")
    assert start.read_value({"X": "", "X_FILE": str(f)}, "X") == ("from-file", "file")
    assert start.read_value({"X_FILE": str(tmp_path / "missing")}, "X") == ("", "")


def test_stored_value_generates_once_owner_only(tmp_path):
    state = tmp_path / "state"
    v1, src1 = start.stored_value(str(state), "HOTATO_CLOUD_SECRET", lambda: "abc" * 8)
    assert (v1, src1) == ("abc" * 8, "generated")
    path = state / "hotato_cloud_secret"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert start.stored_value(str(state), "HOTATO_CLOUD_SECRET", lambda: "other") == \
        ("abc" * 8, "stored")
    assert start.stored_value("", "X", lambda: "y") == ("", "")
    assert start.stored_value(str(state), "NOPE") == ("", "")


def test_database_url_sources(tmp_path):
    pw = tmp_path / "pw"
    pw.write_text("p@ss/w:rd\n")
    assert start.database_url({"DATABASE_URL": "postgres://a"}) == "postgres://a"
    assert start.database_url({"POSTGRES_HOST": "db", "POSTGRES_PASSWORD_FILE": str(pw)}) == \
        "postgresql://hotato:p%40ss%2Fw%3Ard@db:5432/hotato"
    assert start.database_url({"POSTGRES_HOST": "h", "POSTGRES_USER": "u", "POSTGRES_DB": "d",
                               "POSTGRES_PORT": "6543"}) == "postgresql://u@h:6543/d"
    assert start.database_url({"HOTATO_STATE_DIR": "/s"}) == "sqlite:////s/hotato-cloud.sqlite3"
    assert start.database_url({}) == ""


def test_workspace_does_not_read_the_console_env(compose):
    paths = [ef["path"] if isinstance(ef, dict) else ef
             for ef in compose["services"]["hotato-workspace"].get("env_file", [])]
    assert "./.env" not in paths and ".env" not in paths


def test_manifest_ships_the_console_deploy_files():
    text = (REPO / "MANIFEST.in").read_text(encoding="utf-8")
    for rel in ("Dockerfile.cloud", "docker-compose.cloud.yml", "render.yaml",
                "railway.json", "fly.toml"):
        assert re.search(r"(?m)^include .*\b%s\b" % re.escape(rel), text), rel
    assert "recursive-include deploy *" in text


def test_workflow_refuses_a_tag_without_the_entrypoint():
    assert "test -f deploy/cloud-start.py" in WORKFLOW.read_text(encoding="utf-8")


def test_wait_seconds_tolerates_bad_input():
    assert start.wait_seconds({}) == 60.0
    assert start.wait_seconds({"HOTATO_DB_WAIT": "5"}) == 5.0
    assert start.wait_seconds({"HOTATO_DB_WAIT": "soon"}) == 60.0
    assert start.wait_seconds({"HOTATO_DB_WAIT": "-3"}) == 0.0


def test_resolve_exports_the_host_public_url():
    assert start.resolve({"RENDER_EXTERNAL_URL": "https://x.onrender.com"})[
        "HOTATO_CLOUD_PUBLIC_URL"] == "https://x.onrender.com"
    assert start.resolve({"FLY_APP_NAME": "acme"})["HOTATO_CLOUD_PUBLIC_URL"] == \
        "https://acme.fly.dev"
    assert "HOTATO_CLOUD_PUBLIC_URL" not in start.resolve({"HOTATO_PORT": "9090"})


def test_public_url_from_each_host():
    assert start.public_url({"HOTATO_CLOUD_PUBLIC_URL": "https://q.example/",
                             "RENDER_EXTERNAL_URL": "https://r"}) == "https://q.example"
    assert start.public_url({"RENDER_EXTERNAL_URL": "https://x.onrender.com"}) == \
        "https://x.onrender.com"
    assert start.public_url({"RAILWAY_PUBLIC_DOMAIN": "x.up.railway.app"}) == \
        "https://x.up.railway.app"
    assert start.public_url({"FLY_APP_NAME": "acme"}) == "https://acme.fly.dev"
    assert start.public_url({"HOTATO_PORT": "9090", "PORT": "8080"}) == "http://localhost:9090"
    assert start.public_url({}) == "http://localhost:8080"


def test_resolve_generates_the_secret_and_fills_defaults(tmp_path):
    env = {"HOTATO_STATE_DIR": str(tmp_path), "HOTATO_SEED_DEMO": "true"}
    out = start.resolve(env)
    assert len(out["HOTATO_CLOUD_SECRET"]) >= 16
    assert (tmp_path / "hotato_cloud_secret").read_text().strip() == out["HOTATO_CLOUD_SECRET"]
    assert start.resolve(env)["HOTATO_CLOUD_SECRET"] == out["HOTATO_CLOUD_SECRET"]
    assert out["HOTATO_CLOUD_ARTIFACT_DIR"] == str(tmp_path / "artifacts")
    assert out["HOTATO_CLOUD_DEMO_ORG"] == "demo"
    assert out["DATABASE_URL"].startswith("sqlite:///")
    assert env == {"HOTATO_STATE_DIR": str(tmp_path), "HOTATO_SEED_DEMO": "true"}


def test_resolve_keeps_what_is_given(tmp_path):
    env = {"HOTATO_STATE_DIR": str(tmp_path), "HOTATO_CLOUD_SECRET": "given-secret-1234567",
           "HOTATO_CLOUD_ARTIFACT_DIR": "/rec", "HOTATO_CLOUD_DEMO_ORG": "acme-demo",
           "HOTATO_SEED_DEMO": "true", "DATABASE_URL": "postgresql://x"}
    out = start.resolve(env)
    assert out["HOTATO_CLOUD_SECRET"] == "given-secret-1234567"
    assert out["HOTATO_CLOUD_ARTIFACT_DIR"] == "/rec"
    assert out["HOTATO_CLOUD_DEMO_ORG"] == "acme-demo"
    assert out["DATABASE_URL"] == "postgresql://x"
    assert not (tmp_path / "hotato_cloud_secret").exists()


def test_resolve_without_seed_leaves_the_demo_off():
    out = start.resolve({"HOTATO_SEED_DEMO": "false", "HOTATO_CLOUD_DEMO_ORG": ""})
    assert out["HOTATO_CLOUD_DEMO_ORG"] == ""
    assert "HOTATO_CLOUD_SECRET" not in out   # no state dir: the console reports it


def test_admin_email_and_serve_command():
    assert start.admin_email({"HOTATO_SEED_DEMO": "true"}) == "admin@hotato.local"
    assert start.admin_email({"HOTATO_ADMIN_EMAIL": " Me@Example.com "}) == "me@example.com"
    assert start.admin_email({}) == ""
    assert start.serve_command({"PORT": "10000"}) == \
        ["hotato", "cloud", "serve", "--host", "0.0.0.0", "--port", "10000"]
    assert start.serve_command({})[-1] == "8080"


def test_banner_and_password_note():
    text = start.banner("http://localhost:8080", True,
                        {"email": "admin@hotato.local", "password_note": "pw123"})
    assert "Open:     http://localhost:8080" in text
    assert "http://localhost:8080/demo" in text
    assert "admin@hotato.local" in text and "pw123" in text
    assert "/demo" not in start.banner("http://x", False, None)
    assert start.password_note("created", "pw", "env", "/s") == \
        "the value of HOTATO_ADMIN_PASSWORD"
    assert start.password_note("created", "pw", "generated", "/s") == \
        "pw  (stored in /s/hotato_admin_password)"
    assert start.password_note("created", "pw", "once", "") == "pw"
    assert "created" in start.password_note("exists", "", "", "")
    assert "new account only" in start.password_note("exists", "pw", "env", "")


def test_exec_mode_runs_the_command_with_settled_settings(tmp_path, monkeypatch):
    seen = {}

    def fake_exec(file, args):
        seen["args"] = args
        seen["secret"] = os.environ.get("HOTATO_CLOUD_SECRET")
        raise SystemExit(0)

    monkeypatch.setattr(start.os, "execvp", fake_exec)
    # main() writes the settled settings into os.environ: give it a copy.
    monkeypatch.setattr(os, "environ", dict(os.environ))
    os.environ["HOTATO_STATE_DIR"] = str(tmp_path)
    os.environ.pop("HOTATO_CLOUD_SECRET", None)
    with pytest.raises(SystemExit):
        start.main(["exec", "hotato", "cloud", "admin", "create-user", "a@b.co"])
    assert seen["args"] == ["hotato", "cloud", "admin", "create-user", "a@b.co"]
    assert seen["secret"] == (tmp_path / "hotato_cloud_secret").read_text().strip()
    assert start.main(["exec"]) == 2


# =========================================================================
# deploy/cloud-start.py: database steps (needs the console extra)
# =========================================================================

def _cloud():
    for mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx",
                "multipart"):
        pytest.importorskip(mod)


def test_prepare_seeds_the_demo_and_creates_the_sign_in(tmp_path, monkeypatch):
    _cloud()
    from fastapi.testclient import TestClient

    from hotato.cloud.app import create_app

    for k in ("HOTATO_CLOUD_SECRET", "DATABASE_URL", "HOTATO_ADMIN_PASSWORD",
              "HOTATO_ADMIN_EMAIL", "HOTATO_CLOUD_DEMO_ORG", "HOTATO_CLOUD_ARTIFACT_DIR"):
        monkeypatch.delenv(k, raising=False)
    base = {"HOTATO_STATE_DIR": str(tmp_path), "HOTATO_SEED_DEMO": "true",
            "HOTATO_DB_WAIT": "0"}
    env = start.resolve(base)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    admin = start.prepare(env)
    assert admin["email"] == "admin@hotato.local"
    pw = (tmp_path / "hotato_admin_password").read_text().strip()
    assert pw in admin["password_note"]
    # a second start finds the account and names the same stored password
    again = start.prepare(env)
    assert pw in again["password_note"]

    client = TestClient(create_app(), follow_redirects=False)
    assert client.get("/demo").status_code == 303
    tok = re.search(r'name="csrf_token" value="([0-9a-f]+)"',
                    client.get("/login").text).group(1)
    r = client.post("/login", data={"email": admin["email"], "password": pw,
                                    "csrf_token": tok})
    assert r.status_code == 303
    home = client.get("/").text
    assert "Workspace" in home and "Demo workspace" in home


def test_ensure_admin_is_idempotent(tmp_path, monkeypatch):
    _cloud()
    from sqlalchemy import func, select

    from hotato.cloud import db as m

    engine = m.make_engine("sqlite:///%s" % (tmp_path / "c.sqlite3"))
    m.ensure_schema(engine)
    sessions = m.make_session_factory(engine)
    with sessions() as db:
        db.add(m.Org(id="demo", name="Demo workspace"))
        db.commit()
        calls = []

        def pw():
            calls.append(1)
            return "a-long-password"

        assert start.ensure_admin(db, "a@b.co", pw, "demo", hasher=lambda p: "h:" + p) == \
            ("created", "a-long-password")
        assert start.ensure_admin(db, "a@b.co", pw, "demo", hasher=lambda p: "h:" + p) == \
            ("exists", "")
        assert calls == [1]
        roles = sorted(r for (r,) in db.execute(select(m.Membership.role)))
        assert roles == ["owner", "viewer"]
        assert db.scalar(select(func.count()).select_from(m.User)) == 1
    engine.dispose()


# =========================================================================
# Render, Fly, Railway
# =========================================================================

def test_render_blueprint():
    data = yaml.safe_load((REPO / "render.yaml").read_text(encoding="utf-8"))
    (web,) = data["services"]
    assert web["runtime"] == "docker"
    assert (REPO / web["dockerfilePath"]).is_file()
    assert web["healthCheckPath"] == "/healthz"
    env = {e["key"]: e for e in web["envVars"]}
    dbs = {d["name"] for d in data["databases"]}
    assert env["DATABASE_URL"]["fromDatabase"]["name"] in dbs
    assert env["DATABASE_URL"]["fromDatabase"]["property"] == "connectionString"
    assert env["HOTATO_CLOUD_SECRET"]["generateValue"] is True
    assert env["HOTATO_ADMIN_PASSWORD"]["generateValue"] is True
    assert env["HOTATO_SEED_DEMO"]["value"] == "true"


def test_fly_config():
    tomllib = pytest.importorskip("tomllib")
    data = tomllib.loads((REPO / "fly.toml").read_text(encoding="utf-8"))
    assert (REPO / data["build"]["dockerfile"]).is_file()
    assert str(data["http_service"]["internal_port"]) == data["env"]["PORT"]
    assert data["http_service"]["checks"][0]["path"] == "/healthz"
    assert data["env"]["HOTATO_SEED_DEMO"] == "true"


def test_railway_config():
    data = json.loads((REPO / "railway.json").read_text(encoding="utf-8"))
    assert data["build"]["builder"] == "DOCKERFILE"
    assert (REPO / data["build"]["dockerfilePath"]).is_file()
    assert data["deploy"]["healthcheckPath"] == "/healthz"


# =========================================================================
# Image release workflow (never run here)
# =========================================================================

def test_console_image_workflow():
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    on = data.get("on", data.get(True))          # YAML 1.1 reads `on` as True
    assert on["push"]["tags"] == ["v*.*.*"]
    steps = data["jobs"]["build-push"]["steps"]
    build = next(s for s in steps if s.get("uses", "").startswith("docker/build-push-action"))
    w = build["with"]
    assert w["file"] == "Dockerfile.cloud" and (REPO / w["file"]).is_file()
    assert set(w["platforms"].split(",")) == {"linux/amd64", "linux/arm64"}
    tags = [t.strip() for t in w["tags"].splitlines() if t.strip()]
    assert tags and all(t.startswith("ghcr.io/attenlabs/hotato:") for t in tags)
    assert all("cloud" in t.split(":", 1)[1] for t in tags), \
        "console tags must not collide with the workspace image's <version>/latest"
    for s in steps:
        if "uses" in s:
            assert re.search(r"@[0-9a-f]{40}$", s["uses"]), f"unpinned action {s['uses']}"
    assert data["jobs"]["build-push"]["permissions"]["packages"] == "write"


def test_helm_default_image_tag_matches_the_workflow():
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    assert values["image"]["repository"] == "ghcr.io/attenlabs/hotato"
    helpers = (CHART / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
    assert '"%s-cloud" .Chart.AppVersion' in helpers
    assert "-cloud" in WORKFLOW.read_text(encoding="utf-8")


# =========================================================================
# Helm chart (static checks; helm lint when helm is installed)
# =========================================================================

def _templates():
    return sorted((CHART / "templates").glob("*"))


def test_chart_metadata():
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))
    assert chart["apiVersion"] == "v2" and chart["name"] == "hotato"
    assert chart["type"] == "application"
    names = {p.name for p in _templates()}
    for must in ("deployment.yaml", "service.yaml", "ingress.yaml", "app-secret.yaml",
                 "postgresql.yaml", "pvc.yaml", "_helpers.tpl", "NOTES.txt"):
        assert must in names


def _has_path(values, dotted: str) -> bool:
    cur = values
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def test_chart_templates_reference_only_defined_values():
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    for tpl in _templates():
        for ref in re.findall(r"\.Values\.([A-Za-z0-9_.]+)", tpl.read_text(encoding="utf-8")):
            assert _has_path(values, ref.rstrip(".")), f"{tpl.name}: .Values.{ref} undefined"


def test_chart_templates_are_balanced_and_includes_defined():
    helpers = (CHART / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
    defined = set(re.findall(r'define "([^"]+)"', helpers))
    for tpl in _templates():
        text = tpl.read_text(encoding="utf-8")
        assert text.count("{{") == text.count("}}"), f"{tpl.name}: unbalanced braces"
        actions = re.findall(r"{{-?\s*(if|with|range|define|end)\b", text)
        opens = sum(1 for a in actions if a != "end")
        assert opens == actions.count("end"), f"{tpl.name}: unbalanced blocks"
        for inc in re.findall(r'include "([^"]+)"', text):
            assert inc in defined, f"{tpl.name}: include {inc!r} not defined"


def test_chart_values_cover_postgres_external_db_and_ingress():
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    assert values["postgresql"]["enabled"] is True
    assert "url" in values["externalDatabase"]
    assert values["ingress"]["enabled"] is False
    assert values["console"]["seedDemo"] is True
    assert values["podSecurityContext"]["runAsUser"] == 10001


def _helm(*args):
    r = subprocess.run(["helm", "lint", str(CHART), *args], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run(["helm", "template", "hotato", str(CHART), *args],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    return {d["kind"]: d for d in docs}


def _console_env(objs):
    (c,) = objs["Deployment"]["spec"]["template"]["spec"]["containers"]
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in c["env"]}


@pytest.mark.skipif(not shutil.which("helm"), reason="helm not installed")
def test_helm_default_render_bundles_postgres():
    objs = _helm()
    assert {"Deployment", "Service", "Secret", "StatefulSet"} <= set(objs)
    assert "Ingress" not in objs and "PersistentVolumeClaim" not in objs
    assert set(objs["Secret"]["data"]) == {"HOTATO_CLOUD_SECRET", "HOTATO_ADMIN_PASSWORD",
                                           "POSTGRES_PASSWORD"}
    env = _console_env(objs)
    assert env["POSTGRES_HOST"] == "hotato-postgresql"
    assert env["HOTATO_SEED_DEMO"] == "true" and env["HOTATO_CLOUD_TRUST_PROXY"] == "false"
    assert "DATABASE_URL" not in env
    (c,) = objs["Deployment"]["spec"]["template"]["spec"]["containers"]
    appv = yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))["appVersion"]
    assert c["image"] == "ghcr.io/attenlabs/hotato:%s-cloud" % appv


@pytest.mark.skipif(not shutil.which("helm"), reason="helm not installed")
def test_helm_external_db_ingress_and_persistence():
    objs = _helm("--set", "ingress.enabled=true", "--set", "postgresql.enabled=false",
                 "--set", "externalDatabase.url=postgresql://u:p@h/d",
                 "--set", "persistence.enabled=true")
    assert {"Ingress", "PersistentVolumeClaim"} <= set(objs)
    assert "StatefulSet" not in objs
    assert "DATABASE_URL" in objs["Secret"]["data"]
    env = _console_env(objs)
    assert env["DATABASE_URL"]["secretKeyRef"]["key"] == "DATABASE_URL"
    assert env["HOTATO_CLOUD_TRUST_PROXY"] == "true"
    assert env["HOTATO_CLOUD_PUBLIC_URL"] == "http://hotato.example.com"
    assert objs["Deployment"]["spec"]["strategy"]["type"] == "Recreate"


# =========================================================================
# docs/SELF-HOST.md covers every way in
# =========================================================================

@pytest.mark.parametrize("heading", [
    "## Console with Docker", "## Console on Render", "## Console on Railway",
    "## Console on Fly.io", "## Console on Kubernetes (Helm)", "## Upgrade the console",
    "## Back up the console",
])
def test_selfhost_doc_has_console_sections(heading):
    assert heading in SELF_HOST.read_text(encoding="utf-8")


def test_selfhost_doc_names_files_that_exist():
    text = SELF_HOST.read_text(encoding="utf-8")
    for rel in ("Dockerfile.cloud", "render.yaml", "railway.json", "fly.toml",
                "deploy/helm/hotato", "deploy/cloud-start.py", "deploy/hotato.env.example",
                "docker-compose.cloud.yml"):
        assert rel in text, f"SELF-HOST.md does not mention {rel}"
        assert (REPO / rel).exists(), f"{rel} is named in SELF-HOST.md but missing"


def test_selfhost_doc_has_no_placeholder_copy():
    low = SELF_HOST.read_text(encoding="utf-8").lower()
    for phrase in ("coming soon", "not yet", "roadmap"):
        assert phrase not in low


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
def test_start_script_is_tracked_executable():
    r = subprocess.run(["git", "ls-files", "-s", str(START.relative_to(REPO))], cwd=REPO,
                       capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout:
        pytest.skip("not tracked yet")
    assert r.stdout.startswith("100755")
