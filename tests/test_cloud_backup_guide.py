"""docs/SELF-HOST.md, "Back up", "Restore" and "Test a backup": the printed SQLite commands
and the printed check run here as they stand, on a server with example recordings and a
saved platform key."""
import os
import re
import shutil
import sys

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)
if os.name == "nt" or shutil.which("bash") is None:
    pytest.skip("the guide's commands are for a POSIX shell", allow_module_level=True)

from sqlalchemy import select  # noqa: E402

from hotato.cloud import app as _app  # noqa: E402,F401  (every table)
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import demoseed  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import Vault  # noqa: E402
from tests._hang import run_process

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = "the-secret-of-the-first-server"


def _blocks():
    with open(os.path.join(ROOT, "docs", "SELF-HOST.md"), encoding="utf-8") as fh:
        text = fh.read()
    found = re.findall(r"```(\w+)\n(.*?)```", text[text.index("## Back up\n"):], re.S)
    bash = [b for lang, b in found if lang == "bash"]
    backup = next(b for b in bash if "sqlite3.connect" in b)
    restore = next(b for b in bash if "sqlite:///" in b)
    return backup, restore, next(b for lang, b in found if lang == "python")


def test_back_up_restore_and_check_on_sqlite(tmp_path, monkeypatch):
    backup, restore, check = _blocks()
    live, kept = tmp_path / "live", tmp_path / "kept"
    live.mkdir()
    for name in ("DATABASE_URL", "HOTATO_CLOUD_ARTIFACT_DIR", "HOTATO_CLOUD_ARTIFACT_BUCKET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOTATO_CLOUD_SECRET", SECRET)
    monkeypatch.chdir(live)
    assert demoseed.main(["--org", "demo"]) == 0
    engine = m.engine_for(Settings.from_env())
    with m.make_session_factory(engine)() as db:
        project = db.scalars(select(m.Project.id)).first()
        db.add(m.Connection(project_id=project, provider="vapi",
                            secret_enc=Vault(SECRET).encrypt("the platform key")))
        db.commit()
    engine.dispose()

    # `python` and `hotato` as an installed server has them
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, args in (("python", ""), ("hotato", "-m hotato ")):
        (tools / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" {args}"$@"\n', encoding="utf-8")
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        [os.path.join(ROOT, "src"), os.environ.get("PYTHONPATH", "")]))

    def sh(script, cwd, **env):
        done = run_process(["bash", "-e", "-c", script], cwd=cwd, capture_output=True,
                              text=True, env=dict(os.environ, **env))
        return done.returncode, done.stdout + done.stderr

    first, rest = backup.split("\n", 1)
    assert first.startswith("B=")
    assert sh(f'B="{kept}"\n{rest}', live) == (0, "")
    assert sorted(os.listdir(kept)) == ["artifacts", "hotato-cloud.sqlite3", "version.txt"]
    shutil.rmtree(live)

    (tmp_path / "check_restore.py").write_text(check, encoding="utf-8")
    run = f'B="{kept}"\n{restore}\npython ../check_restore.py'
    code, said = sh(run, tmp_path)
    assert code == 0, said
    assert "secrets: 1 in the database, 0 cannot be read" in said
    assert re.search(r"recordings: [1-9]\d* in the database, 0 cannot be read", said)

    # the two faults the check is for: another secret, and a recording that is not there
    again = restore.replace("mkdir restored && cd restored", "cd restored", 1) \
        .replace("cp -a", "true", 1) + "\npython ../check_restore.py"
    code, said = sh(f'B="{kept}"\n{again}', tmp_path, HOTATO_CLOUD_SECRET="another-secret-0123456789")
    assert code == 1 and "secrets: 1 in the database, 1 cannot be read" in said
    shutil.rmtree(tmp_path / "restored" / "hotato-cloud-artifacts")
    code, said = sh(f'B="{kept}"\n{again}', tmp_path)
    assert code == 1 and re.search(r"recordings: \d+ in the database, [1-9]\d* cannot", said)
