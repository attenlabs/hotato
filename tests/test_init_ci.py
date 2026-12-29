"""`hotato init ci --system SYSTEM [--out DIR]`: the one canonical CI config
per system (GitLab CI, Jenkins, Azure Pipelines, CircleCI).

Pinned here: each system writes exactly its one well-known file, the content
pins the CURRENT package version and the gate command (`hotato contract
verify`, the same one the starter workflow pins), the YAML
configs parse with yaml.safe_load, the gate is guarded so an empty
contracts/ directory is a normal starting state (never a red
pipeline), overwrite is refused without --force, --out is honored, output is
deterministic, and every hotato flag a generated config uses is a real,
currently-registered CLI flag (cross-checked against `hotato describe`'s own
manifest, so the configs cannot silently drift from the CLI)."""

import re
from pathlib import Path

import pytest

from hotato import __version__, cli, initcmd, initwire
from tests._cli import cli_json


def _scaffold(out_dir, system="gitlab", *extra):
    return cli._dispatch([
        "init", "ci", "--system", system, "--out", str(out_dir), *extra,
    ])


EXPECTED_FILES = {
    "gitlab": ".gitlab-ci.yml",
    "jenkins": "Jenkinsfile",
    "azure": "azure-pipelines.yml",
    "circleci": ".circleci/config.yml",
}

_CONTRACT_GATE = "hotato prove --contracts contracts --contracts-junit hotato.xml"


def _generated_text(tmp_path, system):
    assert _scaffold(tmp_path, system) == 0
    rel = EXPECTED_FILES[system]
    path = tmp_path
    for part in rel.split("/"):
        path = path / part
    return path.read_text(encoding="utf-8")


# --- the file set -----------------------------------------------------------

def test_ci_systems_cover_the_four_documented_systems():
    assert set(initcmd.CI_SYSTEMS) == set(EXPECTED_FILES)


@pytest.mark.parametrize("system", initcmd.CI_SYSTEMS)
def test_generates_exactly_the_one_canonical_file(tmp_path, system):
    out = tmp_path / system
    assert _scaffold(out, system) == 0
    found = {
        str(p.relative_to(out)).replace("\\", "/")
        for p in out.rglob("*") if p.is_file()
    }
    assert found == {EXPECTED_FILES[system]}


# --- content ----------------------------------------------------------------

def test_every_generated_ci_file_says_a_pinned_test_holds_call_audio(tmp_path):
    """Pinning writes the call into contracts/, the folder these files check, so
    each one says who may be able to read it before anybody commits it."""
    texts = {s: _generated_text(tmp_path / s, s) for s in initcmd.CI_SYSTEMS}
    texts["github"] = initwire._workflow_text("hotato init --ci github")
    texts["starter"] = initcmd._starter_workflow_yaml("vapi")
    for name, text in texts.items():
        assert "contains the call's audio" in text, name
        assert "may hear that call" in text, name


@pytest.mark.parametrize("system", initcmd.CI_SYSTEMS)
def test_content_pins_the_current_version_and_the_gate(tmp_path, system):
    text = _generated_text(tmp_path, system)
    assert f"hotato=={__version__}" in text
    assert _CONTRACT_GATE in text
    assert "hotato run" not in text and "fixtures" not in text
    # The comment header says what it does and points at the docs.
    first = text.splitlines()[0]
    assert first.startswith(("#", "//"))
    assert "hotato turn-taking gate" in first
    assert "docs/CI.md" in text


@pytest.mark.parametrize("system", initcmd.CI_SYSTEMS)
def test_gates_never_hard_fail_on_a_fresh_repo(tmp_path, system):
    # The gate command sits behind a POSIX-shell guard: no contracts/ yet
    # means an echo, exit 0, never a red pipeline.
    text = _generated_text(tmp_path, system)
    assert "if ls contracts/*.hotato > /dev/null 2>&1; then" in text


@pytest.mark.parametrize("system", initcmd.CI_SYSTEMS)
def test_generation_is_deterministic(tmp_path, system):
    first = _generated_text(tmp_path / "a", system)
    second = _generated_text(tmp_path / "b", system)
    assert first == second


# --- the YAML configs parse, with each system's load-bearing shape ----------

def test_gitlab_config_shape(tmp_path):
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(_generated_text(tmp_path, "gitlab"))
    job = doc["hotato"]
    assert job["image"] == "python:3.12"
    assert f"pip install hotato=={__version__}" in job["script"][0]
    assert job["artifacts"]["when"] == "always"
    assert job["artifacts"]["reports"]["junit"] == "hotato.xml"
    assert set(job["artifacts"]["paths"]) == {
        "contracts-verify.json", "hotato.xml",
    }


def test_azure_config_shape(tmp_path):
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(_generated_text(tmp_path, "azure"))
    assert doc["pool"]["vmImage"] == "ubuntu-latest"
    tasks = [s.get("task") for s in doc["steps"] if "task" in s]
    assert tasks == ["UsePythonVersion@0", "PublishTestResults@2",
                     "CopyFiles@2", "PublishBuildArtifacts@1"]
    publish = [s for s in doc["steps"]
               if s.get("task") in ("PublishTestResults@2", "CopyFiles@2",
                                    "PublishBuildArtifacts@1")]
    assert all(s["condition"] == "always()" for s in publish)
    scripts = "\n".join(s["script"] for s in doc["steps"] if "script" in s)
    assert _CONTRACT_GATE in scripts


def test_circleci_config_shape(tmp_path):
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(_generated_text(tmp_path, "circleci"))
    assert doc["version"] == 2.1
    job = doc["jobs"]["hotato"]
    assert job["docker"] == [{"image": "cimg/python:3.12"}]
    steps = job["steps"]
    assert steps[0] == "checkout"
    step_names = [s["run"]["name"] for s in steps
                  if isinstance(s, dict) and "run" in s]
    assert step_names == ["Install hotato", "Verify contracts",
                          "Collect reports"]
    assert {"store_test_results": {"path": "hotato-ci-reports"}} in steps
    assert {"store_artifacts": {"path": "hotato-ci-reports"}} in steps
    assert doc["workflows"]["hotato"]["jobs"] == ["hotato"]


def test_jenkinsfile_is_a_declarative_pipeline(tmp_path):
    text = _generated_text(tmp_path, "jenkins")
    assert "pipeline {" in text
    assert "agent { docker { image 'python:3.12' } }" in text
    # Publishes JUnit + the JSON reports whatever the stage outcome, and
    # tolerates the fresh-repo case where neither exists yet.
    assert "post {" in text and "always {" in text
    assert "junit allowEmptyResults: true, testResults: 'hotato.xml'" in text
    assert "allowEmptyArchive: true" in text
    # The venv-scoped binary keeps every stage on the one pinned install.
    assert f".hotato-venv/bin/pip install hotato=={__version__}" in text
    assert ".hotato-venv/bin/hotato prove --contracts contracts" in text
    # Balanced Groovy braces (a cheap structural parse for a non-YAML file).
    assert text.count("{") == text.count("}")


# --- idempotency -------------------------------------------------------------

@pytest.mark.parametrize("system", initcmd.CI_SYSTEMS)
def test_overwrite_needs_force(tmp_path, system):
    assert _scaffold(tmp_path, system) == 0
    assert _scaffold(tmp_path, system) == 2
    assert _scaffold(tmp_path, system, "--force") == 0


def test_refusal_leaves_the_existing_file_untouched(tmp_path):
    (tmp_path / ".gitlab-ci.yml").write_text("# mine\n", encoding="utf-8")
    assert _scaffold(tmp_path, "gitlab") == 2
    assert (tmp_path / ".gitlab-ci.yml").read_text(encoding="utf-8") == "# mine\n"


def test_unknown_system_is_exit_2(tmp_path):
    with pytest.raises(SystemExit) as excinfo:
        cli._dispatch(["init", "ci", "--system", "nope", "--out", str(tmp_path / "w")])
    assert excinfo.value.code == 2
    with pytest.raises(initcmd.InitError):
        initcmd.scaffold_ci("nope", str(tmp_path / "w2"))
    assert not (tmp_path / "w2").exists()


# --- --out -------------------------------------------------------------------

def test_out_defaults_to_the_current_directory(tmp_path, monkeypatch):
    # The documented common case: `hotato init ci --system gitlab` run from
    # the repo root; each system reads its config from exactly that root.
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["init", "ci", "--system", "gitlab"]) == 0
    assert (tmp_path / ".gitlab-ci.yml").is_file()


def test_out_honored_and_created(tmp_path):
    out = tmp_path / "deep" / "repo"
    assert _scaffold(out, "circleci") == 0
    assert (out / ".circleci" / "config.yml").is_file()


# --- machine JSON -------------------------------------------------------------

def test_json_output_shape(tmp_path):
    out = cli_json(["init", "ci", "--system", "circleci", "--out", str(tmp_path)])
    assert out["kind"] == "init-ci"
    assert out["system"] == "circleci"
    assert out["files"] == [".circleci/config.yml"]  # '/'-separated, always
    assert out["pinned_version"] == __version__
    assert any("hotato prove --contracts contracts" in c for c in out["next"])


# --- render_text ---------------------------------------------------------------

def test_render_text_names_the_gate_and_the_docs(tmp_path):
    result = initcmd.scaffold_ci("gitlab", str(tmp_path))
    text = initcmd.render_ci_text(result)
    assert ".gitlab-ci.yml" in text
    assert f"hotato=={__version__}" in text
    assert "docs/CI.md" in text


@pytest.mark.parametrize("system", initcmd.CI_SYSTEMS)
def test_ci_stages_only_the_named_contract_after_audio_warning(tmp_path, system):
    result = initcmd.scaffold_ci(system, str(tmp_path))
    steps = result["next"]
    assert [s for s in steps if s.startswith("git add ")] == [
        f"git add {EXPECTED_FILES[system]} contracts/refund-cutoff-001.hotato"]
    for text in ("\n".join(steps), initcmd.render_ci_text(result)):
        assert text.index("contains call audio") < text.index("git add ")


def test_ci_help_warns_before_commit(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.build_parser().parse_args(["init", "ci", "--help"])
    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    assert help_text.index("contains call audio") < help_text.index("Commit")


@pytest.mark.parametrize("guide", ["AGENTS.md", "HOTATO.md"])
def test_starter_guidance_does_not_commit_all_contracts(guide):
    from hotato import initwire

    text = (initwire._section_text("livekit") if guide == "AGENTS.md"
            else initcmd._starter_hotato_md("livekit"))
    assert "contains call audio" in text
    assert "commit `contracts/`" not in text.lower()


def test_quickstart_stages_only_the_demo_bundle():
    guide = (Path(__file__).resolve().parents[1] / "docs/GETTING-STARTED.md").read_text(encoding="utf-8")
    assert re.findall(r"^git add .*", guide, re.M) == [
        "git add contracts/pin-6b6440627a76-1-barge-in.hotato"]
    assert guide.index("contains call audio") < guide.index("git add ")
    assert "commit `contracts/`" not in guide.lower()


# --- every hotato flag in a generated config is a real CLI flag --------------

def _find_subcommand(manifest, dotted_name):
    for c in manifest["subcommands"]:
        if c["name"] == dotted_name:
            return c
        found = _find_subcommand({"subcommands": c.get("subcommands", [])}, dotted_name)
        if found:
            return found
    return None


def _flag_names(cmd) -> set:
    return {a["name"] for a in cmd["args"]}


@pytest.mark.parametrize("system", initcmd.CI_SYSTEMS)
def test_generated_config_flags_are_real(tmp_path, system):
    text = _generated_text(tmp_path, system)
    flags_used = set(re.findall(r"--[a-z][a-z-]*", text))
    manifest = cli_json(["describe"])
    real_flags = set()
    for name in ("prove", "init ci"):
        cmd = _find_subcommand(manifest, name)
        assert cmd is not None, name
        real_flags |= _flag_names(cmd)
    assert flags_used <= real_flags, flags_used - real_flags
