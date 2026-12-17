"""constraints/cloud.txt, what the self-hosted web app installs, fits pyproject.toml, and
its check notices a package or version the file does not name (scripts/cloud_constraints.py)."""
import importlib.util
import os

import pytest

pytest.importorskip("tomllib")   # Python 3.11+
pytest.importorskip("packaging")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "cloud_constraints", os.path.join(ROOT, "scripts", "cloud_constraints.py"))
cc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cc)


def test_the_file_fits_the_extras():
    assert cc.check() == []


def test_a_changed_extra_makes_it_stale(monkeypatch):
    real = cc.requirements()
    monkeypatch.setattr(cc, "requirements", lambda: sorted(real + ["newthing>=1"]))
    said = " ".join(cc.check())
    assert "changed in pyproject.toml" in said and "newthing has no version" in said
    raised = ["fastapi>=999" if r.startswith("fastapi") else r for r in real]
    monkeypatch.setattr(cc, "requirements", lambda: raised)
    assert any("does not satisfy fastapi>=999" in p for p in cc.check())


def test_installed_packages_have_to_be_the_named_ones(tmp_path, capsys):
    have = cc.pins(cc.read(cc.OUT))
    listed = tmp_path / "list.txt"

    def problems(*extra):
        listed.write_text("\n".join(("hotato==2.0.0", *extra)) + "\n", encoding="utf-8")
        return cc.check_installed(str(listed))
    good = f"FastAPI=={have['fastapi'][0]}"
    assert problems(good) == []
    assert problems(good, "leftpad==1.0")[0].startswith("leftpad==1.0 is installed")
    assert problems("fastapi==0.1")[0].startswith("fastapi==0.1 is installed")
    assert "nothing to check" in problems()[0]     # an audit of nothing is not a pass
