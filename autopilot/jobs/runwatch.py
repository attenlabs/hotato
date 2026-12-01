"""A long job's own clock: progress lines while it works, and a watchdog that ends it loudly
before Cloud Run's task timeout would end it silently.

Cloud Run kills a task at its timeout with nothing from the application in the log. A job that
uses this module prints a JSON progress line every minute (stage, elapsed seconds, counters), and
at the hard deadline the watchdog logs an alert naming the stage it was stuck in, dumps every
thread's stack, runs the registered cleanups (the Atlas writer lock) and exits non-zero.
"""
import faulthandler
import json
import os
import sys
import threading
import time

from common import alert

STATE = {"job": None, "stage": "start", "t0": time.monotonic(), "counters": {}, "cleanups": []}
_LOCK = threading.Lock()


def reset(job, t0=None):
    with _LOCK:
        STATE.update(job=job, stage="start", t0=time.monotonic() if t0 is None else t0,
                     counters={}, cleanups=[])


def elapsed(mono=time.monotonic):
    return mono() - STATE["t0"]


def say(event, **extra):
    """One progress line on stdout, flushed (the image also sets PYTHONUNBUFFERED=1)."""
    with _LOCK:
        doc = {"progress": event, "job": STATE["job"], "stage": STATE["stage"],
               "elapsed_s": int(elapsed()), **STATE["counters"], **extra}
    print(json.dumps(doc, sort_keys=True), flush=True)


def stage(name, **extra):
    with _LOCK:
        STATE["stage"] = name
    say("stage", **extra)


def count(name, n=1):
    with _LOCK:
        STATE["counters"][name] = STATE["counters"].get(name, 0) + n


def counter(name):
    return STATE["counters"].get(name, 0)


def on_timeout(fn):
    """Register a cleanup the watchdog runs before it exits (each bounded, failures ignored)."""
    with _LOCK:
        STATE["cleanups"].append(fn)


def forget(fn):
    with _LOCK:
        if fn in STATE["cleanups"]:
            STATE["cleanups"].remove(fn)


def _bounded(fn, timeout_s):
    t = threading.Thread(target=lambda: _quiet(fn), daemon=True)
    t.start()
    t.join(timeout_s)


def _quiet(fn):
    try:
        fn()
    except Exception:  # noqa: BLE001 - best effort on the way out
        pass


def expire(hard_s, exit=os._exit, out=None):
    """The hard deadline passed: say so, show where every thread is, clean up, exit 3."""
    out = out or sys.stderr
    stuck = STATE["stage"]
    alert("job_deadline", "ERROR",
          f"stopped after {int(elapsed())}s in stage '{stuck}' (hard deadline {int(hard_s)}s, before the "
          f"Cloud Run task timeout); thread stacks follow", STATE["job"])
    try:
        faulthandler.dump_traceback(file=out, all_threads=True)
    except Exception:  # noqa: BLE001 - out may not have a file descriptor (tests)
        pass
    for fn in list(STATE["cleanups"]):
        _bounded(fn, 20)
    sys.stdout.flush()
    exit(3)


def start(job, hard_s, every_s=60.0, exit=os._exit):
    """Start the progress/watchdog thread. -> a function that stops it."""
    reset(job)
    stop = threading.Event()

    def loop():
        while not stop.wait(min(every_s, max(1.0, hard_s - elapsed()))):
            if elapsed() >= hard_s:
                expire(hard_s, exit=exit)
                return
            say("alive")
    threading.Thread(target=loop, name="runwatch", daemon=True).start()
    # Backstop if the interpreter itself is wedged: dump the stacks and exit a minute later.
    try:
        faulthandler.dump_traceback_later(hard_s + 60, exit=True, file=sys.__stderr__)
    except (AttributeError, OSError, ValueError):  # no real stderr (an embedding host)
        pass

    def halt():
        stop.set()
        faulthandler.cancel_dump_traceback_later()
    return halt
