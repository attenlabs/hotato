"""Extras hygiene: the core stays standard-library only, every heavy dependency sits
behind an extra, `all` really is all of them, and an extra whose packages do not
publish for some Pythons says so with an environment marker instead of failing the
install.
"""

import os
import sys
import textwrap

import pytest

from tests._hang import run_process

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Extras `all` leaves out on purpose: the dev tools, and the two diarization
# alternatives (NeMo needs a GPU; the hosted one sends audio to a hosted service).
NOT_IN_ALL = {"dev", "all", "diarize-sortformer", "diarize-hosted"}

# Packages that publish only for part of the supported 3.9-3.13 range, per extra:
# (extra, distribution) -> the Python minors the requirement must install on.
FLOORS = {
    ("kokoro", "kokoro"): {10, 11, 12},
    ("sim", "kokoro"): {10, 11, 12},
    ("all", "kokoro"): {10, 11, 12},
    ("sim", "pipecat-ai"): {10, 11, 12, 13},
    ("diarize", "pyannote-audio"): {10, 11, 12, 13},
    ("all", "pyannote-audio"): {10, 11, 12, 13},
    # aiortc needs PyAV 14, which has no Python 3.9 wheel
    ("load", "aiortc"): {10, 11, 12, 13},
    ("all", "aiortc"): {10, 11, 12, 13},
}


def _pyproject():
    tomllib = pytest.importorskip("tomllib")  # Python 3.11+; CI runs those too
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as fh:
        return tomllib.load(fh)


def _req(s):
    from packaging.requirements import Requirement

    return Requirement(s)


def _norm(name):
    return name.lower().replace("_", "-").replace(".", "-")


def test_core_has_no_required_dependencies():
    assert _pyproject()["project"]["dependencies"] == []


def test_all_is_the_union_of_every_other_extra():
    extras = _pyproject()["project"]["optional-dependencies"]
    want = set()
    for name, reqs in extras.items():
        if name not in NOT_IN_ALL:
            want |= {str(_req(r)) for r in reqs}
    have = {str(_req(r)) for r in extras["all"]}
    assert want - have == set(), "missing from hotato[all]: %s" % sorted(want - have)
    assert have - want == set(), "in hotato[all] but in no other extra: %s" % sorted(have - want)


def test_every_extra_named_in_the_exclusions_exists():
    extras = _pyproject()["project"]["optional-dependencies"]
    assert NOT_IN_ALL <= set(extras)


@pytest.mark.parametrize("key", sorted(FLOORS))
def test_partial_python_support_is_a_marker_not_a_failed_install(key):
    extra, dist = key
    reqs = [_req(r) for r in _pyproject()["project"]["optional-dependencies"][extra]]
    found = [r for r in reqs if _norm(r.name) == dist]
    assert found, "%s is no longer in hotato[%s]; update FLOORS" % (dist, extra)
    for r in found:
        assert r.marker is not None, "hotato[%s]: %s needs a python_version marker" % (extra, r)
        ok = {m for m in range(9, 15) if r.marker.evaluate(
            {"python_version": "3.%d" % m, "python_full_version": "3.%d.0" % m})}
        want = FLOORS[key] | ({14} if 13 in FLOORS[key] else set())
        assert ok == want, "hotato[%s]: %s installs on 3.%s" % (extra, r, sorted(ok))


BLOCKER = textwrap.dedent(r"""
    import importlib.abc, sys, io, contextlib
    BEFORE = {m.split(".")[0] for m in sys.modules}  # loaded at startup by site hooks, before us
    STD = set(sys.stdlib_module_names) | {"hotato", "__main__"}
    tried = []

    class Block(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            top = name.split(".")[0]
            if top not in STD:
                tried.append(top)
                raise ImportError("blocked third-party import: " + name)
            return None

    sys.meta_path.insert(0, Block())
    from hotato import cli, commands
    commands.discover(refresh=True, entry_points=False)
    for argv in (["--help"], ["describe", "--format", "json"]):
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                rc = cli.main(argv)
        except SystemExit as e:
            rc = e.code
        assert rc in (0, None), (argv, rc)
    third = sorted({m.split(".")[0] for m in sys.modules} - STD - BEFORE)
    print("THIRD", ",".join(third))
""")


def test_a_plain_install_runs_on_the_standard_library_alone(tmp_path):
    """--help and describe (which import every registered command module) work with
    every third-party import refused, and nothing third-party ends up loaded."""
    if not hasattr(sys, "stdlib_module_names"):
        pytest.skip("needs Python 3.10+")
    env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src"), HOTATO_HOME=str(tmp_path))
    r = run_process([sys.executable, "-c", BLOCKER], capture_output=True, text=True,
                       env=env, cwd=ROOT)
    assert r.returncode == 0, r.stderr[-2000:]
    lines = dict(l.split(" ", 1) for l in r.stdout.splitlines() if l.startswith("THIRD "))
    assert lines["THIRD"].strip() == "", "third-party modules loaded: " + lines["THIRD"]
