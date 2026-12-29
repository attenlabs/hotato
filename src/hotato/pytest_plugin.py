"""Pytest integration: a ``hotato_score`` fixture and an opt-in suite gate.

Loaded automatically via the ``pytest11`` entry point when hotato is installed
(or explicitly with ``-p hotato.pytest_plugin``). Inert unless used: it adds
two fixtures and three flags and nothing else, so a plain pytest run behaves
identically.

Fixture, for asserting on real measurements inside your own tests:

    def test_call_yields(hotato_score):
        env = hotato_score(stereo="call.wav", expect="yield")
        assert env["summary"]["regression"] is False
        assert env["events"][0]["verdict"]["seconds_to_yield"] < 1.0

Session gate, for CI:

    pytest --hotato-suite

runs the bundled battery after your tests and fails the session (exit 1) on a
regression or incomplete coverage, printing the affected events. Point
``--hotato-suite-scenarios`` / ``--hotato-suite-audio`` at your own labelled
set to gate on it instead of the bundled fixtures.

Depends on nothing beyond pytest itself; the scoring core stays stdlib-only.
"""

from __future__ import annotations

import sys

import pytest

_SUITE_DEFAULT = "barge-in"


def pytest_addoption(parser):
    group = parser.getgroup("hotato", "hotato turn-taking eval")
    group.addoption(
        "--hotato-suite",
        action="store",
        nargs="?",
        const=_SUITE_DEFAULT,
        default=None,
        dest="hotato_suite",
        metavar="SUITE",
        help="after the test session, run the hotato battery and fail the "
             f"session (exit 1) on regression or incomplete coverage; default: {_SUITE_DEFAULT!r}",
    )
    group.addoption(
        "--hotato-suite-scenarios",
        action="store",
        default=None,
        dest="hotato_suite_scenarios",
        metavar="DIR",
        help="directory of scenario JSON labels for --hotato-suite "
             "(defaults to the bundled battery)",
    )
    group.addoption(
        "--hotato-suite-audio",
        action="store",
        default=None,
        dest="hotato_suite_audio",
        metavar="DIR",
        help="directory of scenario audio for --hotato-suite "
             "(defaults to the bundled fixtures)",
    )


def pytest_configure(config):
    suite = config.getoption("hotato_suite")
    if suite is not None and not suite.strip():
        raise pytest.UsageError("--hotato-suite needs a non-empty name or no value")
    for option in ("--hotato-suite-scenarios", "--hotato-suite-audio"):
        directory = config.getoption(option)
        if suite is not None and directory is not None and not directory.strip():
            raise pytest.UsageError(f"{option} needs a non-empty directory path")


def pytest_report_header(config):
    """The directories may stand in addopts while only CI adds the gate, so say it, do not stop."""
    if config.getoption("hotato_suite") is None:
        idle = [o for o in ("--hotato-suite-scenarios", "--hotato-suite-audio")
                if config.getoption(o) is not None]
        if idle:
            return f"hotato: no suite runs without --hotato-suite; ignored: {', '.join(idle)}"


@pytest.fixture
def hotato_score():
    """Score a recording (or a battery) and return the hotato JSON envelope.

    Same inputs as the CLI: ``hotato_score(stereo="call.wav", expect="yield")``
    or ``hotato_score(caller="c.wav", agent="a.wav")`` or
    ``hotato_score(suite="barge-in")``. Assert on the returned envelope; this
    helper never asserts for you, so the test states its own expectation.
    """
    from .core import _score_single, _score_suite

    def _score(suite=None, **kwargs):
        if suite:
            return _score_suite(suite=suite, **kwargs)
        kwargs["gate_verdict_eligibility"] = True
        return _score_single(**kwargs)

    return _score


@pytest.fixture
def hotato_turn_taking():
    """Assert hotato's turn-taking checks on a two-channel recording
    (caller ch0, agent ch1) and return the report:

        def test_no_dead_air(hotato_turn_taking):
            hotato_turn_taking("session.wav", max_dead_air_sec=4.0)

    Fails the test (``AssertionError``) on talk-over, an un-yielded barge-in
    or dead air past the limits; see ``hotato.turn_checks``. For a Pipecat
    eval or a LiveKit AgentSession use ``hotato.integrations.pipecat`` /
    ``hotato.integrations.livekit``, which capture the recording for you.
    """
    from .turn_checks import check_recording

    def _check(recording, **limits):
        return check_recording(recording, **limits).assert_ok()

    return _check


def pytest_sessionfinish(session, exitstatus):
    config = session.config
    if config.option.collectonly or hasattr(config, "workerinput"):
        return
    suite = config.getoption("hotato_suite")
    if not suite:
        return
    from .core import _score_suite, process_exit_code

    tr = config.pluginmanager.getplugin("terminalreporter")
    if tr is not None:
        tr.section(f"hotato suite: {suite}")

    def write(line):
        if tr is not None:
            tr.write_line(line)
        else:
            print(line, file=sys.stderr)

    try:
        env = _score_suite(
            suite=suite,
            scenarios_dir=config.getoption("hotato_suite_scenarios"),
            audio_dir=config.getoption("hotato_suite_audio"),
        )
    except (ValueError, FileNotFoundError) as exc:
        write(f"hotato: could not run the suite: {exc}")
        _fail_session(session)
        return
    s = env["summary"]
    if tr is not None:
        write(f"{s['passed']} of {s['events']} events pass (failed={s['failed']})")
    for e in env["events"]:
        v = e["verdict"]
        if e.get("scorable") is False:
            write(f"NOT SCORABLE {e['event_id']}: {e.get('not_scorable_reason')}")
        elif not v["passed"]:
            fx = e.get("fix") or {}
            fc = f" fix[{fx.get('fix_class')}]" if fx else ""
            write(f"FAIL {e['event_id']}:{fc} "
                          f"{'; '.join(v.get('reasons') or [])}")
    code = process_exit_code(env)
    if code == 1:
        write("hotato: regression detected; failing the session.")
        _fail_session(session)
        return
    # Coverage gate: a battery that scored NOTHING (every scenario not-scorable
    # -- e.g. a wrong/empty --hotato-suite-audio dir -- or no scenarios at all)
    # is a setup failure, not a green run. Fail the session, but honestly: this
    # is insufficient coverage, NOT a regression (a missing audio file is an
    # input problem, never a measured miss).
    scorable = s["events"] - s.get("not_scorable", 0)
    if code == 2:
        reason = "no scorable events" if scorable <= 0 else "incomplete battery"
        write(
            f"hotato: {reason} (check --hotato-suite-audio / "
            "--hotato-suite-scenarios); failing the session on insufficient "
            "coverage."
        )
        _fail_session(session)


def _fail_session(session) -> None:
    """Mark a clean session failed. ``wrap_session`` returns
    ``session.exitstatus`` after ``pytest_sessionfinish`` (which drives this
    summary hook), so setting it here sticks."""
    # Escalate a clean (or empty) session; never mask a test failure or worse status
    # (2 interrupted / 3 internal error / 4 usage error).
    if session is not None and session.exitstatus in (0, 5):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
