"""`hotato init [--stack S] [--ci github] [--no-agents-md] [--dry-run]`: wire the
turn-taking checks into an existing agent repo. File plan, idempotency, never
overwriting, stack detection, the AGENTS.md section, the generated test
running offline, and the committed starter repos staying in lockstep."""

import json
import os
import shutil
import subprocess
import sys

import pytest

from hotato import __version__, cli, initwire

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILING_WAV = os.path.join(ROOT, "src", "hotato", "data", "demo", "failing",
                           "audio", "fd-01-missed-interruption.example.wav")

ALL = [initwire.CONFIG_PATH, initwire.TEST_PATH, initwire.WORKFLOW_PATH,
       initwire.AGENTS_PATH]


def _actions(result):
    return {f["path"]: f["action"] for f in result["files"]}


def _snapshot(root):
    out = {}
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            p = os.path.join(dirpath, name)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, root)] = fh.read()
    return out


# ---------------------------------------------------------------------------
# File plan
# ---------------------------------------------------------------------------


def test_plan_minimal_is_config_test_and_agents_section(tmp_path):
    result = initwire.plan_init(str(tmp_path))
    assert _actions(result) == {initwire.CONFIG_PATH: "create",
                                initwire.TEST_PATH: "create",
                                initwire.AGENTS_PATH: "create"}
    assert result["command"] == "hotato init --stack generic"
    assert result["stack"] == "generic"
    assert result["stack_source"] == "default"


def test_plan_full_adds_workflow_and_agents(tmp_path):
    result = initwire.plan_init(str(tmp_path), stack="livekit", ci="github",
                                agents=True)
    assert list(_actions(result)) == ALL
    assert set(_actions(result).values()) == {"create"}
    assert result["command"] == "hotato init --stack livekit --ci github"


def test_dry_run_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["init", "--stack", "pipecat", "--ci", "github",
                     "--agents", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "nothing written" in out
    for rel in ALL:
        assert rel in out
    assert os.listdir(tmp_path) == []


def test_json_output(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["init", "--ci", "github", "--format", "json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["kind"] == "init"
    assert doc["dry_run"] is False
    assert [f["path"] for f in doc["files"]] == ALL
    assert all("_text" not in f for f in doc["files"])


def test_bare_init_wires_the_repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["init"]) == 0
    assert (tmp_path / initwire.CONFIG_PATH).is_file()
    assert (tmp_path / initwire.TEST_PATH).is_file()
    assert not (tmp_path / initwire.WORKFLOW_PATH).exists()
    assert initwire.SECTION_BEGIN in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")


def test_no_agents_md_leaves_agents_and_claude_md_alone(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "CLAUDE.md").write_text("# mine\n", encoding="utf-8")
    assert cli._dispatch(["init", "--no-agents-md", "--format", "json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["command"] == "hotato init --stack generic --no-agents-md"
    assert not (tmp_path / "AGENTS.md").exists()
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8") == "# mine\n"


def test_existing_claude_md_gets_the_same_section_idempotently(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "CLAUDE.md").write_text("# mine\n", encoding="utf-8")
    assert cli._dispatch(["init"]) == 0
    assert "a re-run refreshes only it" in capsys.readouterr().out
    claude = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert claude.startswith("# mine\n\n" + initwire.SECTION_BEGIN)
    assert "hotato pin apx-" in claude
    again = initwire.run_init(str(tmp_path))
    assert _actions(again)["CLAUDE.md"] == "unchanged"


def test_unknown_stack_is_a_usage_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli._dispatch(["init", "--stack", "nope"])
    assert exc.value.code == 2
    with pytest.raises(initwire.InitError):
        initwire.plan_init(str(tmp_path), stack="nope")


# ---------------------------------------------------------------------------
# Idempotency and never overwriting
# ---------------------------------------------------------------------------


def test_second_run_changes_nothing(tmp_path):
    initwire.run_init(str(tmp_path), stack="livekit", ci="github", agents=True)
    before = _snapshot(tmp_path)
    again = initwire.run_init(str(tmp_path), stack="livekit", ci="github",
                              agents=True)
    assert set(_actions(again).values()) == {"unchanged"}
    assert _snapshot(tmp_path) == before


def test_adding_flags_later_keeps_earlier_files_current(tmp_path):
    initwire.run_init(str(tmp_path), stack="vapi")
    later = initwire.run_init(str(tmp_path), stack="vapi", ci="github",
                              agents=True)
    acts = _actions(later)
    assert acts[initwire.CONFIG_PATH] == "unchanged"
    assert acts[initwire.TEST_PATH] == "unchanged"
    assert acts[initwire.WORKFLOW_PATH] == "create"


def test_existing_files_are_skipped_and_reported(tmp_path, monkeypatch, capsys):
    (tmp_path / "tests").mkdir()
    mine = "def test_mine():\n    assert True\n"
    (tmp_path / initwire.TEST_PATH).write_text(mine, encoding="utf-8")
    (tmp_path / initwire.CONFIG_PATH).write_text("{}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["init", "--stack", "retell"]) == 0
    out = capsys.readouterr().out
    assert "skip" in out and "not overwritten" in out
    assert initwire.TEST_PATH in out.split("skipped", 1)[1]
    assert (tmp_path / initwire.TEST_PATH).read_text(encoding="utf-8") == mine
    assert (tmp_path / initwire.CONFIG_PATH).read_text(encoding="utf-8") == "{}\n"


# ---------------------------------------------------------------------------
# Stack detection (read-only)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fname,text,stack", [
    ("pyproject.toml",
     '[project]\nname = "a"\ndependencies = ["livekit-agents[openai]>=1.0"]\n',
     "livekit"),
    ("requirements.txt", "pipecat-ai[daily]==0.0.80\ntwilio\n", "pipecat"),
    ("package.json", '{"dependencies": {"@vapi-ai/server-sdk": "^0.5"}}', "vapi"),
    ("requirements.txt", "retell-sdk\n", "retell"),
    ("requirements.txt", "twilio>=9\n", "twilio"),
    ("requirements.txt", "elevenlabs\n", "elevenlabs"),
    ("requirements.txt", "deepgram-sdk>=3\n", "deepgram"),
    ("package.json", '{"dependencies": {"@deepgram/sdk": "3"}}', "deepgram"),
    ("requirements.txt", "telnyx\n", "telnyx"),
    ("requirements.txt", "requests\nnumpy\n", None),
])
def test_detect_stack(tmp_path, fname, text, stack):
    (tmp_path / fname).write_text(text, encoding="utf-8")
    got = initwire.detect_stack(str(tmp_path))
    assert got["stack"] == stack
    if stack:
        assert got["evidence"] and got["evidence"][0]["file"] == fname


def test_detected_stack_shapes_the_config(tmp_path):
    (tmp_path / "requirements.txt").write_text("livekit-agents\n", encoding="utf-8")
    result = initwire.run_init(str(tmp_path))
    assert result["stack"] == "livekit" and result["stack_source"] == "detected"
    cfg = json.loads((tmp_path / initwire.CONFIG_PATH).read_text(encoding="utf-8"))
    assert cfg["stack"] == "livekit"
    assert cfg["recordings"] == "hotato-output/livekit-*.wav"


def test_stack_flag_overrides_detection(tmp_path):
    (tmp_path / "requirements.txt").write_text("livekit-agents\n", encoding="utf-8")
    result = initwire.plan_init(str(tmp_path), stack="twilio")
    assert result["stack"] == "twilio" and result["stack_source"] == "flag"


# ---------------------------------------------------------------------------
# AGENTS.md section
# ---------------------------------------------------------------------------


def test_agents_section_appended_after_user_content(tmp_path):
    user = "# AGENTS.md\n\nBuild with make.\n"
    (tmp_path / "AGENTS.md").write_text(user, encoding="utf-8")
    result = initwire.run_init(str(tmp_path), agents=True)
    assert _actions(result)["AGENTS.md"] == "append"
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert text.startswith(user.rstrip("\n") + "\n\n" + initwire.SECTION_BEGIN)
    assert "hotato pin apx-" in text and initwire.TEST_PATH in text


def test_agents_section_replaced_in_place(tmp_path):
    stale = (f"# AGENTS.md\n\nbefore\n\n{initwire.SECTION_BEGIN}\nold text\n"
             f"{initwire.SECTION_END}\n\nafter\n")
    (tmp_path / "AGENTS.md").write_text(stale, encoding="utf-8")
    result = initwire.run_init(str(tmp_path), stack="pipecat", agents=True)
    assert _actions(result)["AGENTS.md"] == "replace"
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "old text" not in text
    assert text.startswith("# AGENTS.md\n\nbefore\n\n" + initwire.SECTION_BEGIN)
    assert text.endswith(initwire.SECTION_END + "\n\nafter\n")
    assert text.count(initwire.SECTION_BEGIN) == 1
    assert "(stack: pipecat)" in text
    again = initwire.run_init(str(tmp_path), stack="pipecat", agents=True)
    assert _actions(again)["AGENTS.md"] == "unchanged"


def test_agents_section_coexists_with_registration_block(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["init", "--agents"]) == 0          # registration only
    assert not (tmp_path / initwire.CONFIG_PATH).exists()
    assert cli._dispatch(["init", "--stack", "livekit", "--agents"]) == 0
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "<!-- hotato:begin -->" in text and "<!-- hotato:end -->" in text
    assert text.count(initwire.SECTION_BEGIN) == 1


def test_agents_begin_without_end_is_refused(tmp_path, monkeypatch):
    broken = f"# AGENTS.md\n\n{initwire.SECTION_BEGIN}\nhalf\n"
    (tmp_path / "AGENTS.md").write_text(broken, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["init", "--agents", "--stack", "vapi"]) == 2
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == broken
    assert not (tmp_path / initwire.CONFIG_PATH).exists()


# ---------------------------------------------------------------------------
# What it generates
# ---------------------------------------------------------------------------


def test_workflow_uses_the_repo_action_at_this_version(tmp_path):
    initwire.run_init(str(tmp_path), ci="github")
    wf = (tmp_path / initwire.WORKFLOW_PATH).read_text(encoding="utf-8")
    assert f"uses: attenlabs/hotato@v{__version__}" in wf
    assert f'"hotato=={__version__}"' in wf
    assert f"python -m pytest -q {initwire.TEST_PATH}" in wf
    assert "secrets." not in wf


def _pytest(repo):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(ROOT, "src")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q",
         initwire.TEST_PATH], cwd=repo, env=env, capture_output=True, text=True)


def test_generated_test_passes_offline_on_the_bundled_sample(tmp_path):
    initwire.run_init(str(tmp_path), stack="generic")
    r = _pytest(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "2 passed" in r.stdout


def test_generated_test_fails_on_a_captured_failing_call(tmp_path):
    initwire.run_init(str(tmp_path), stack="pipecat")
    (tmp_path / "recordings").mkdir()
    shutil.copy(FAILING_WAV, tmp_path / "recordings" / "session.wav")
    r = _pytest(tmp_path)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "barge_in" in r.stdout


# ---------------------------------------------------------------------------
# The committed starter repos are exactly what init generates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stack", ["livekit", "pipecat"])
def test_starter_matches_init_output(tmp_path, stack):
    starter = os.path.join(ROOT, "examples", f"{stack}-starter")
    initwire.run_init(str(tmp_path), stack=stack, ci="github", agents=True)
    for rel in ALL:
        with open(os.path.join(starter, *rel.split("/")), encoding="utf-8") as fh:
            committed = fh.read()
        assert committed == (tmp_path / rel).read_text(encoding="utf-8"), (
            f"examples/{stack}-starter/{rel} is stale; regenerate: delete it, then "
            f"hotato init --stack {stack} --ci github "
            f"--out examples/{stack}-starter")
    # its own declared dependencies detect the same stack
    assert initwire.detect_stack(starter)["stack"] == stack
    with open(os.path.join(starter, "README.md"), encoding="utf-8") as fh:
        assert len(fh.read().splitlines()) <= 15


@pytest.mark.parametrize("stack", ["livekit", "pipecat"])
def test_starter_tests_run_offline(stack):
    r = _pytest(os.path.join(ROOT, "examples", f"{stack}-starter"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "2 passed" in r.stdout


# ---------------------------------------------------------------------------
# The beyond-the-core-loop block in the AGENTS.md section
# ---------------------------------------------------------------------------

_MONITOR_BY_STACK = {
    "vapi": "`hotato monitor run --stack vapi --once --rules rules.json`",
    "retell": "`hotato monitor run --stack retell --once --rules rules.json`",
    "twilio": "`hotato monitor run --stack twilio --once --rules rules.json`",
    "elevenlabs": "`hotato monitor run --stack elevenlabs --once --rules rules.json --allow-mono`",
    "livekit": "`hotato monitor run --stack livekit --sessions hotato-output --once`",
    "pipecat": "`hotato monitor run --stack pipecat --sessions hotato-output --once`",
    "deepgram": "`hotato monitor run --once` (platforms: `hotato monitor run --help`)",
    "generic": "`hotato monitor run --once` (platforms: `hotato monitor run --help`)",
}


@pytest.mark.parametrize("stack", initwire.STACKS)
def test_agents_section_names_the_monitor_command_for_the_stack(tmp_path, stack):
    initwire.run_init(str(tmp_path), stack=stack)
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "### Beyond the core loop" in text
    want = _MONITOR_BY_STACK.get(stack, "`hotato monitor run --stack telnyx --once --rules rules.json`")
    assert f"- In production: {want}, `hotato monitor trends`" in text
    assert text.index("Pin a failing call") < text.index("Beyond the core loop") < text.index(
        "Every command and flag")
    assert set(_actions(initwire.run_init(str(tmp_path), stack=stack)).values()) == {"unchanged"}


def test_no_agents_md_writes_no_block(tmp_path):
    initwire.run_init(str(tmp_path), stack="vapi", agents=False)
    assert not (tmp_path / "AGENTS.md").exists()


def test_block_lines_for_missing_commands_are_left_out(tmp_path, monkeypatch):
    from hotato import commands

    have = commands.registered_names()
    monkeypatch.setattr(commands, "registered_names", lambda: have - {"judge"})
    initwire.run_init(str(tmp_path), stack="vapi")
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "simulate-before-release" not in text and "Model-judged results" not in text
    assert "watch-production-calls" in text and "uvx --from hotato hotato-mcp" in text


def test_agents_section_carries_the_stable_marker_once(tmp_path):
    # The marker line is the one string a code search counts; it sits right
    # after the begin marker, appears once per section, and a re-run keeps
    # the file byte-identical.
    assert initwire.AGENTS_MARKER == "<!-- hotato:agents-block v1 -->"
    initwire.run_init(str(tmp_path), stack="pipecat", agents=True)
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert initwire.SECTION_BEGIN + "\n" + initwire.AGENTS_MARKER + "\n" in text
    assert text.count(initwire.AGENTS_MARKER) == 1
    again = initwire.run_init(str(tmp_path), stack="pipecat", agents=True)
    assert _actions(again)["AGENTS.md"] == "unchanged"
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == text


def test_agents_section_from_before_the_marker_gains_it_once(tmp_path):
    old = (f"# AGENTS.md\n\n{initwire.SECTION_BEGIN}\n## hotato: old\n"
           f"{initwire.SECTION_END}\n")
    (tmp_path / "AGENTS.md").write_text(old, encoding="utf-8")
    result = initwire.run_init(str(tmp_path), stack="pipecat", agents=True)
    assert _actions(result)["AGENTS.md"] == "replace"
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert text.count(initwire.AGENTS_MARKER) == 1


@pytest.mark.parametrize("starter", ["livekit-starter", "pipecat-starter"])
def test_committed_starter_agents_md_carries_the_marker(starter):
    with open(os.path.join(ROOT, "examples", starter, "AGENTS.md"),
              encoding="utf-8") as fh:
        text = fh.read()
    assert initwire.SECTION_BEGIN + "\n" + initwire.AGENTS_MARKER + "\n" in text


def test_workflow_distinguishes_empty_contracts_from_stored_clips():
    workflow = initwire._workflow_text('hotato init')
    assert "hashFiles('contracts/**')" not in workflow
    assert "contracts/*.hotato/contract.json" in workflow
    assert '::notice::' in workflow and 'GITHUB_STEP_SUMMARY' in workflow
