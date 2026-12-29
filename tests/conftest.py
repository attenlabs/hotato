import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)


import ipaddress
import pathlib
import socket
import subprocess
import threading

import pytest

# The "made with hotato" footer link (hotato.attribution) is switched off for
# the suite so the many self-containment and byte-stable HTML checks read the
# report body alone. tests/test_attribution.py clears this per test and checks
# the footer on real rendered pages.
os.environ["HOTATO_NO_ATTRIBUTION"] = "1"

# The one-line retirement notice (hotato.retire) goes to stderr when a retired
# command runs; the suite switches it off so tests that read stderr see only the
# command's own output. tests/test_retire.py clears this where it tests the notice.
os.environ["HOTATO_NO_RETIRE_NOTICE"] = "1"


@pytest.fixture(autouse=True)
def _results_store_in_tmp(monkeypatch, tmp_path_factory):
    """Commands that record into the shared results store (hotato.store) never
    touch the real ~/.hotato/hotato.db during the suite."""
    if "HOTATO_STORE" not in os.environ:
        monkeypatch.setenv("HOTATO_STORE",
                           str(tmp_path_factory.mktemp("results-store") / "hotato.db"))


@pytest.fixture(autouse=True)
def _cloud_artifacts_in_tmp(monkeypatch, tmp_path_factory):
    """A cloud app built without an artifact dir keeps the call recordings it
    stores (cloud/evidence.py) in a temporary folder, never in the checkout."""
    if "HOTATO_CLOUD_ARTIFACT_DIR" not in os.environ:
        monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_DIR",
                           str(tmp_path_factory.mktemp("cloud-artifacts")))


_SUITES = pathlib.Path(_ROOT) / "corpus" / "suites"
_CLASSES = pathlib.Path(_ROOT) / "corpus" / "classes"
_EXAMPLES = pathlib.Path(_ROOT) / "examples"
_RENDER = _EXAMPLES / "render_examples.py"

def pytest_sessionstart(session):
    """Render suite/class/example audio when absent. Deterministic (seed =
    sha256(id)), so a fresh render is byte-identical to the committed audio.
    This is what lets the sdist prune the heavy rendered wavs and still run the
    full suite from an extracted tree: the labels and builders ship, the audio
    is reconstructed on first collection."""
    if _SUITES.is_dir():
        missing = [d for d in _SUITES.iterdir()
                   if d.is_dir() and (d / "scenarios").is_dir() and not (d / "audio").is_dir()]
        if missing:
            subprocess.run([sys.executable, str(_SUITES / "build_suites.py")], check=True, cwd=_ROOT)
    if _CLASSES.is_dir():
        missing = [d for d in _CLASSES.iterdir()
                   if d.is_dir() and (d / "scenarios").is_dir() and not (d / "audio").is_dir()]
        if missing:
            subprocess.run([sys.executable, str(_CLASSES / "build_classes.py")], check=True, cwd=_ROOT)
    # examples/audio and examples/funnel-demo/audio, rendered in place by the
    # canonical generator when either is missing.
    if _RENDER.is_file():
        example_scen_dirs = [
            _EXAMPLES / "scenarios",
            _EXAMPLES / "funnel-demo" / "scenarios",
            _EXAMPLES / "full-duplex" / "scenarios",
            _EXAMPLES / "autopsy" / "scenarios",
        ]
        if any(s.is_dir() and not (s.parent / "audio").is_dir()
               for s in example_scen_dirs):
            subprocess.run([sys.executable, str(_RENDER)], check=True, cwd=_ROOT)


def pytest_terminal_summary(terminalreporter):
    """Flake record. CI runs with one rerun (pytest-rerunfailures); a test that
    failed and then passed on its rerun is a flake. Its node id is appended to
    $HOTATO_FLAKE_LOG, which CI uploads and annotates, and the test goes into
    tests/QUARANTINE.md with an owner. A flake does not fail the run; it is
    named on every run until it is fixed."""
    path = os.environ.get("HOTATO_FLAKE_LOG")
    reruns = terminalreporter.stats.get("rerun", [])
    if not path or not reruns or os.environ.get("PYTEST_XDIST_WORKER"):
        return
    failed = {r.nodeid for r in terminalreporter.stats.get("failed", [])}
    flakes = sorted({r.nodeid for r in reruns} - failed)
    if flakes:
        with open(path, "a", encoding="utf-8") as fh:
            fh.writelines(n + "\n" for n in flakes)


@pytest.fixture(autouse=True)
def _drive_opt_in(monkeypatch):
    """The drive module places a billable call only when HOTATO_DRIVE_OPT_IN=1.
    Tests that use its fake providers run with the opt-in set; the test that
    checks the refusal removes it."""
    monkeypatch.setenv("HOTATO_DRIVE_OPT_IN", "1")


_REAL_LOOKUP = socket.getaddrinfo


def _local_lookup(host, *args, **kwargs):
    """Look up this machine and plain IP addresses; any other name is unknown."""
    name = host.decode("ascii", "replace") if isinstance(host, bytes) else host
    if name and name.lower() not in ("localhost", socket.gethostname().lower()):
        try:
            ipaddress.ip_address(name.partition("%")[0])
        except ValueError:
            raise socket.gaierror(socket.EAI_NONAME,
                                  f"the test suite looks up no outside name: {name}") from None
    return _REAL_LOOKUP(host, *args, **kwargs)


@pytest.fixture(autouse=True, scope="session")
def _no_outside_names():
    """No test reaches a platform by its name, on a machine with a network too.
    A test that needs an answer for a name puts its own lookup in place."""
    socket.getaddrinfo = _local_lookup
    yield
    socket.getaddrinfo = _REAL_LOOKUP


@pytest.fixture(autouse=True)
def _no_job_outlives_its_test():
    """The team server hands a retry to its thread pool minutes later. A test's
    retries end with the test, or they would run inside another one."""
    yield
    for t in threading.enumerate():
        pool = getattr(getattr(t, "function", None), "__self__", None)
        if (isinstance(t, threading.Timer)
                and str(getattr(pool, "_thread_name_prefix", "")).startswith("hotato-job")):
            t.cancel()


@pytest.fixture
def full_errors(monkeypatch):
    """The errors of broken-off replays as the text report shows them; the result
    itself holds fixed words only."""
    from hotato import replay
    seen, fixed_words = [], replay.public_error

    def note(error):
        seen.append(error)
        return fixed_words(error)

    monkeypatch.setattr(replay, "public_error", note)
    return seen
