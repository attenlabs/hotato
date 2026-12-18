"""Last-resort deadlock guards, never performance thresholds."""
import socket
import subprocess
import threading
import urllib.error
import urllib.request
from concurrent.futures import Future
from contextlib import contextmanager


def guarded(fn, *args, **kwargs):
    result = Future()

    def run():
        try:
            result.set_result(fn(*args, **kwargs))
        except BaseException as exc:
            result.set_exception(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(120)
    assert not thread.is_alive(), f"hang guard: {fn.__name__} did not return"
    return result.result()


def run_process(*args, **kwargs):
    """The slowest invocations build/install a package or run a whole action."""
    try:
        return subprocess.run(*args, timeout=600, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(f"hang guard: subprocess did not finish: {exc}") from exc


@contextmanager
def local_response(request):
    """Cover connection and body reads, preserving ordinary HTTP errors."""
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            yield response
    except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
        if isinstance(getattr(exc, "reason", exc), (socket.timeout, TimeoutError)):
            raise AssertionError("hang guard: local HTTP server did not respond") from exc
        raise
