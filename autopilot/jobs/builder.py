"""builder job: headless coding agent (Gemini CLI on Vertex AI, which the project's credits pay
for; partner models on Vertex are billed through Marketplace instead) takes the top
BACKLOG.md item, works on a branch, and opens a PR with the github-bot-token.
The token can push branches and open PRs only; branch
protection and CODEOWNERS bind it. Changes to owner-only paths are refused before the push."""
import json
import os
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from common import bot_token, debit, dry_run, env_float, gate_violation, gh, main_guard, now, redact, repo  # noqa: E402
import vertex_models as models  # noqa: E402
from gates.policy import classify_file, load_config  # noqa: E402

# Read, search and edit tools run without confirmation under auto_edit; these are the only shell
# commands the agent may run. Anything else needs a confirmation nobody gives, so it is refused.
SHELL_TOOLS = ("run_shell_command(pytest)", "run_shell_command(python3 -m pytest)",
               "run_shell_command(git diff)", "run_shell_command(git status)")
#: Gemini CLI settings for the agent's own HOME: no usage statistics leave the job.
AGENT_SETTINGS = {"privacy": {"usageStatisticsEnabled": False}, "telemetry": {"enabled": False}}


# ---- pure logic -------------------------------------------------------------
def top_item(md, tag=None):
    """First un-done numbered item: `N. title` (done items are marked `[x]`). With `tag`
    (BUILDER_ITEM, e.g. "W2.6a"), the un-done item that starts with that tag, so parallel
    executions each build a different item; None when no such item is open."""
    for ln in md.splitlines():
        m = re.match(r"^\s*\d+\.\s+(?!\[x\])(.*)$", ln)
        if m and (not tag or m.group(1).strip().split(" ", 1)[0] == tag):
            return m.group(1).strip()
    return None


BACKLOG = "autopilot/BACKLOG.md"  # path inside the cloned repository


def slug(title):
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40]


def forbidden_paths(files, cfg=None):
    cfg = cfg or load_config()
    return [f for f in files if classify_file(f, cfg) == "owner_only"]


def agent_prompt(item):
    return (f"Implement this backlog item in the repository in the current directory: {item}\n"
            "Write the code and tests. Run the test suite until it passes. Do not edit autopilot/ "
            "or .github/. Do not add placeholder or 'coming soon' text. "
            "Keep the change small. Do not commit; stop when tests pass.")


def agent_argv(prompt, model=None):
    """Gemini CLI, headless. Spend is bounded by the agents debit taken before the run and the
    subprocess timeout (the CLI has no budget flag)."""
    return ["gemini", "--prompt", prompt, "--model", model or os.environ.get("BUILDER_MODEL", "gemini-3-pro-preview"),
            "--approval-mode", "auto_edit", "--allowed-tools", ",".join(SHELL_TOOLS),
            "--output-format", "text"]


def agent_env(home=None):
    """The agent's environment: Gemini on Vertex AI through the job's own service account.
    It never sees a GitHub credential (bot token or App key) and carries no Claude-on-Vertex
    switch, so nothing it starts can bill a Marketplace model."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GITHUB_BOT", "GITHUB_APP", "ANTHROPIC_", "CLAUDE_CODE_"))
           and k != "CLOUD_ML_REGION"}
    env.update(GOOGLE_GENAI_USE_VERTEXAI="true", GOOGLE_CLOUD_PROJECT=os.environ.get("GCP_PROJECT", ""),
               GOOGLE_CLOUD_LOCATION=models.vertex_region())
    if home:
        env["HOME"] = home
    return env


def agent_home(parent):
    """A HOME for the agent holding only its settings file. -> path."""
    home = os.path.join(parent, "agent-home")
    os.makedirs(os.path.join(home, ".gemini"), exist_ok=True)
    with open(os.path.join(home, ".gemini", "settings.json"), "w") as f:
        json.dump(AGENT_SETTINGS, f)
    return home


# ---- runner -----------------------------------------------------------------
def sh(argv, cwd, **kw):
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, **kw)


def work(store, rec):
    r = repo()
    model = rec["model"] = models.resolve("builder")
    if not debit(store, "agents", env_float("BUILDER_MAX_USD", 5), env_float("AGENTS_CAP_USD", 0)):
        return {"skipped": "agents spend cap reached"}
    tok = bot_token() if not dry_run() else None
    with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as aux:
        url = f"https://x-access-token:{tok}@github.com/{r}.git" if tok else f"https://github.com/{r}.git"
        cp = sh(["git", "clone", "--depth", "50", url, d], None)
        if cp.returncode != 0:  # never let the tokenised URL reach the exception text
            raise RuntimeError(f"git clone of {r} failed ({cp.returncode}): {redact(cp.stderr)[-300:]}")
        # keep the credential out of .git/config while the agent works in this checkout
        sh(["git", "remote", "set-url", "origin", f"https://github.com/{r}.git"], d)
        tag = os.environ.get("BUILDER_ITEM", "").strip() or None
        item = top_item(open(os.path.join(d, BACKLOG)).read(), tag)
        if not item:
            return {"skipped": f"no open backlog item {tag}" if tag else "backlog empty"}
        rec["item"] = item
        branch = f"autopilot/{slug(item)}-{now().strftime('%Y%m%d')}"
        sh(["git", "checkout", "-b", branch], d).check_returncode()
        agent = sh(agent_argv(agent_prompt(item), model), d, env=agent_env(agent_home(aux)), timeout=3300)
        rec["agent_exit"] = agent.returncode
        tests = sh([sys.executable, "-m", "pytest", "-q"], d)
        rec["tests_exit"] = tests.returncode
        files = sh(["git", "status", "--porcelain"], d).stdout.splitlines()
        files = [ln[3:] for ln in files]
        bad = forbidden_paths(files)
        if bad:
            gate_violation(rec, "owner_only_paths", ", ".join(bad[:10]))
        if bad or not files or tests.returncode:
            return {"pr": None, "reason": "forbidden paths" if bad else ("no change" if not files else "tests red"),
                    "forbidden": bad}
        if dry_run():
            return {"pr": None, "reason": "dry-run", "files": files}
        sh(["git", "add", "-A"], d)
        sh(["git", "-c", "user.name=hotato-autopilot", "-c", "user.email=autopilot@users.noreply.github.com",
            "commit", "-m", item], d)
        tok = bot_token()  # re-read: an App installation token lasts 1 h, the agent may have used most of it
        sh(["git", "remote", "set-url", "origin", f"https://x-access-token:{tok}@github.com/{r}.git"], d)
        sh(["git", "push", "origin", branch], d).check_returncode()
        pr = gh(f"/repos/{r}/pulls", tok, "POST", {"title": item, "head": branch, "base": "main",
                                                  "body": f"Backlog item: {item}\n\nOpened by the builder job."})
        gh(f"/repos/{r}/issues/{pr['number']}/labels", tok, "POST", {"labels": ["autopilot"]})
        return {"pr": pr["number"], "files": files}


if __name__ == "__main__":
    main_guard("builder", work)
