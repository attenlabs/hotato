"""The single structured error contract shared by both agent surfaces.

Success is a schema'd envelope (``schema/envelope.v1.json`` or
``schema/envelope.v2.json`` for unmeasured placeholders); this module is
its failure counterpart (``schema/error.v1.json``). The CLI (``--format json``)
and the one MCP tool both emit the SAME ``ok: false`` object for the same
classes of bad input, so an agent needs a single parser for the whole call
lifecycle: branch on ``ok`` (absent on a success envelope), then on
``error_code``.

Additive only. It introduces no new success behaviour and never touches the
success envelope. The one deliberate surface difference is in the ``message``
text: on the MCP surface any CLI flag names are rewritten to the tool's
parameter names (``stereo`` / ``caller`` / ``agent`` / ``suite`` ...) so the
surfaced message instructs the model in its own vocabulary. The shape and the
``error_code`` are identical on both surfaces.
"""

from __future__ import annotations

import contextlib as _contextlib
import contextvars as _contextvars
import json as _json
import os as _os
import re as _re
import sys as _sys

from ._engine.vad import BackendUnavailable

_URL_IN_TEXT_RE = _re.compile(
    r"(?i)\b[a-z][a-z0-9+.-]*://[^\s<>\"']+"
)


def sanitize_url(url) -> str:
    """Return a URL that is safe to include in logs and error messages.

    URL userinfo and the complete query/fragment are untrusted secret-bearing
    surfaces: webhook URLs commonly carry tokens in the query, pre-signed
    recording URLs carry signatures there, and ``user:password@host`` embeds a
    credential in the authority.  Preserve only the routing context useful for
    diagnosis (scheme, host, explicit port, and path).  A query is represented
    by the literal marker ``?redacted``; userinfo and fragments are removed.

    Parsing failures return a constant marker rather than the original value,
    because echoing a malformed URL is the unsafe failure mode this helper is
    intended to prevent.
    """
    from urllib.parse import urlsplit, urlunsplit

    if not isinstance(url, str) or not url:
        return "<redacted-url>"
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if not parsed.scheme or not host:
            return "<redacted-url>"
        port = parsed.port  # raises ValueError for a malformed/out-of-range port
    except (TypeError, ValueError):
        return "<redacted-url>"

    display_host = host
    if ":" in display_host and not display_host.startswith("["):
        display_host = f"[{display_host}]"
    netloc = display_host + (f":{port}" if port is not None else "")
    query = "redacted" if parsed.query else ""
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path, query, ""))


def holds_at_sign(address) -> bool:
    """True when ``address`` holds an ``@`` anywhere, not in its host part only.

    A user name or password in front of the host ends in ``@``. When the
    password holds a ``/``, ``?`` or ``#`` that is not percent-encoded, a URL
    parser ends the host there: it takes the text before it for the host and the
    rest of the password for the path, so a check of the host part finds
    nothing. The whole text is therefore checked, before any name lookup. The
    full-width and small forms of the sign count too.
    """
    return any(sign in str(address) for sign in ("@", "\uff20", "\ufe6b"))


# A host part with brackets is one IPv6 address in them, then a port or nothing.
# Python 3.12.0 keeps text outside the brackets and looks it up with the host.
_BRACKETED = _re.compile(r"\[[0-9A-Fa-f:.]+(%25[0-9A-Za-z._~-]+)?\](:[0-9]*)?")
# The one "%" that a host part may hold: %25 in front of an IPv6 zone.
_IPV6_WITH_ZONE = _re.compile(r"\[[0-9A-Fa-f:.]+%25[0-9A-Za-z._~-]+\](:[0-9]*)?")
# Request headers that carry no secret; any other header is taken for a key.
_KEYLESS_HEADERS = frozenset(
    ("accept", "content-type", "user-agent", "cartesia-version", "anthropic-version"))


def address_fault(address):
    """The one rule for an address that a key is sent to: ``None`` when it is
    good, else ``"at"``, ``"percent"``, ``"backslash"`` or ``"invalid"``. Each
    of these lets an address name one host to a reader and another to the
    library that looks it up. No lookup, no I/O."""
    import unicodedata
    from urllib.parse import urlsplit

    if holds_at_sign(address):
        return "at"
    try:
        parsed = urlsplit(str(address))
    except ValueError:
        return "invalid"
    # The full-width and small forms of a sign count as the sign itself.
    host_part = unicodedata.normalize("NFKC", parsed.netloc)
    if "%" in host_part and not _IPV6_WITH_ZONE.fullmatch(host_part):
        return "percent"
    if "\\" in host_part:
        return "backslash"
    if ("[" in host_part or "]" in host_part) and not _BRACKETED.fullmatch(host_part):
        return "invalid"
    try:
        _ = parsed.port  # read for its check: a number from 0 to 65535, or none
    except ValueError:
        return "invalid"
    return None


_ADDRESS_FAULTS = {
    "at": 'it holds an "@"; a user name or password does not belong in an address, and '
          'an "@" that belongs to the path is written %40',
    "percent": 'its host part holds a "%", which can stand for an "@"',
    "backslash": 'its host part holds a "\\"; write it with slashes',
    "invalid": "it is not valid; check the host and port",
}


def check_key_address(address) -> None:
    """Refuse, before any lookup, an address that no key may be sent to. The
    message repeats none of the address."""
    fault = address_fault(address)
    if fault:
        raise ValueError("refusing to send the key to this address: " + _ADDRESS_FAULTS[fault])


def check_key_request(url, headers) -> None:
    """:func:`check_key_address` for a request whose ``headers`` carry a key,
    and the same rule for the key itself: printable ASCII only. The HTTP
    library repeats a key with a line break in it in its error text."""
    keys = [str(value) for name, value in (headers or {}).items()
            if value and str(name).lower() not in _KEYLESS_HEADERS]
    if not keys:
        return
    check_key_address(url)
    if not all(" " <= ch <= "~" for value in keys for ch in value):
        raise ValueError(
            "refusing to send the key: it holds a line break, a control character or "
            "a character that no key has; copy it again")


def sanitize_urls_in_text(value) -> str:
    """Redact every URL embedded in arbitrary exception/body text.

    Network libraries and remote error pages can repeat the request URL in an
    exception or response body.  Sanitizing only Hotato's explicit ``url``
    argument would therefore still leak the same query token through the
    diagnostic detail.  This is the single text-level path used before those
    details reach a user-facing error or warning.
    """
    text = str(value)
    return _URL_IN_TEXT_RE.sub(lambda match: sanitize_url(match.group(0)), text)


def hide_url_keys(value) -> str:
    """Shorten only the URLs that carry a login, a query or a fragment.

    For every error hotato prints: a user who gives a pre-signed recording URL
    where a file is expected must not find its signature in a build log. Other
    URLs, and examples such as ``ws://host:port/path``, stay as they are.
    """
    def hide(match):
        url = match[0]
        after = _re.split(r"[?#]", url, maxsplit=1)[1:]
        return sanitize_url(url) if "@" in url or after and _re.search(r"\w", after[0]) else url

    return _URL_IN_TEXT_RE.sub(hide, str(value))


def sanitize_destination(url) -> str:
    """Like :func:`sanitize_url`, but also hides the path.

    For notification destinations (Slack incoming webhooks, generic alert
    webhooks) the path itself is the credential, so only scheme, host and an
    explicit port are kept; a non-empty path becomes ``/...``.
    """
    from urllib.parse import urlsplit, urlunsplit

    safe = sanitize_url(url)
    if safe == "<redacted-url>":
        return safe
    parsed = urlsplit(safe)
    path = "/..." if parsed.path not in ("", "/") or parsed.query else ""
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def sanitize_destinations_in_text(value) -> str:
    """Text form of :func:`sanitize_destination` for warnings about deliveries."""
    text = str(value)
    return _URL_IN_TEXT_RE.sub(lambda match: sanitize_destination(match.group(0)), text)


class HttpResponseTooLarge(ValueError):
    """A remote response exceeded an explicit in-process byte ceiling.

    This remains a ``ValueError`` so CLI/MCP callers keep the existing
    ``invalid_input`` / exit-2 error contract.  The distinct subclass lets
    transports with a stronger public error type (for example the rubric and
    state-adapter lanes) translate the refusal without brittle message
    matching.
    """


def read_bounded_http_body(response, *, max_bytes: int,
                           subject: str = "HTTP response") -> bytes:
    """Read at most ``max_bytes`` from an urllib-style response.

    A plain ``response.read()`` gives a remote peer an unbounded allocation in
    this process.  Refuse a declared oversize ``Content-Length`` before reading
    any body bytes, then request exactly one byte beyond the ceiling so a
    chunked response (or one with no length header) is rejected deterministically
    as soon as it crosses the same limit.

    ``subject`` is caller-authored diagnostic context.  Callers that include a
    URL must pass it through :func:`sanitize_url` first.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")

    raw_length = None
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            raw_length = headers.get("Content-Length")
        except (AttributeError, TypeError):
            raw_length = None
    if raw_length is None:
        getheader = getattr(response, "getheader", None)
        if callable(getheader):
            try:
                raw_length = getheader("Content-Length")
            except (AttributeError, TypeError):
                raw_length = None

    try:
        declared_length = int(str(raw_length).strip()) if raw_length is not None else None
    except (TypeError, ValueError):
        declared_length = None
    if declared_length is not None and declared_length >= 0 and declared_length > max_bytes:
        raise HttpResponseTooLarge(
            f"{subject} exceeds the {max_bytes}-byte response limit; refusing "
            "the body before reading it"
        )

    body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise HttpResponseTooLarge(
            f"{subject} exceeds the {max_bytes}-byte response limit"
        )
    return body


# What the running command reads: (path as given, option to name). Set by the
# command line for one run; empty for library callers.
_READS: _contextvars.ContextVar = _contextvars.ContextVar("hotato_reads", default=())


@_contextlib.contextmanager
def reading(paths):
    """While this is open, :func:`refuse_over_input` protects ``paths``: files,
    and in a folder every recording."""
    token = _READS.set(tuple(str(p) for p in paths))
    try:
        yield
    finally:
        _READS.reset(token)


def refuse_over_input(*written) -> None:
    """Raise before a result lands on a file that the running command reads,
    under whatever name, link or folder it was reached."""
    for path in written:
        if not _os.path.isfile(path):
            continue
        for read in _READS.get():
            if _os.path.isdir(read):
                inside = _os.path.realpath(path).startswith(_os.path.join(_os.path.realpath(read), ""))
                from .scanfolder import AUDIO_EXTS
                hit = inside and str(path).lower().endswith(AUDIO_EXTS)
            else:
                hit = _os.path.isfile(read) and _os.path.samefile(read, path)
            if hit:
                raise ValueError(f"this would write the result over {path}, which it reads; "
                                 "give the result another name")


def require_regular_file(path) -> None:
    """Refuse a non-regular file (FIFO/named pipe, device, socket) BEFORE any
    ``open()``/``wave.open()`` on it.

    Opening a FIFO for reading blocks at the OS level until a writer appears, so
    a FIFO path (deliberate, or a stale half-written capture pipe) would hang the
    whole process with no error. ``os.stat()`` never blocks and follows symlinks,
    so a symlink to a FIFO is caught too. A missing/unreadable path still raises
    the normal ``OSError`` here (same as ``open()`` would), so ``file_not_found``
    classification is unaffected; only a non-regular file gets the ``ValueError``.
    Every path that ultimately calls ``wave.open()`` should route through here.
    """
    import os as _os
    import stat as _stat

    st = _os.stat(path)
    if not _stat.S_ISREG(st.st_mode):
        raise ValueError(
            f"{path!r} is not a regular file (found a named pipe/FIFO or other "
            "special file); hotato can only read a plain PCM WAV file. If you "
            "are streaming from a live process, write the finished recording "
            "to a real file first, then pass that path."
        )


def wav_read(path):
    """Open a recording for reading with :func:`require_regular_file` applied
    first, so no read-mode open anywhere can block forever on a writer-less FIFO.
    Returns a ``wave.Wave_read``-shaped object (usable as a context manager):
    PCM WAV natively, other WAV codecs and ffmpeg-readable containers through
    ``hotato.audioin``."""
    require_regular_file(path)
    from .audioin import open_audio

    return open_audio(path)


def open_regular(path, mode: str = "rb", **kwargs):
    """``open(path, mode, **kwargs)`` with :func:`require_regular_file` applied
    first, so a read on an externally supplied path (raw bytes for hashing, or a
    JSON/text config/scenario/trace) can never block forever on a writer-less
    FIFO. Read modes only. ``kwargs`` (e.g. ``encoding``) pass through to open."""
    require_regular_file(path)
    # open-ok: this IS the guarded helper; require_regular_file ran above
    return open(path, mode, **kwargs)


def _libc_rename_no_replace():
    """A one-syscall no-replace rename from the running libc, or ``None``.

    Probed by SYMBOL PRESENCE (``renameat2`` with RENAME_NOREPLACE, else
    ``renamex_np`` with RENAME_EXCL), never by platform name -- the same
    capability-gate discipline as the store's ``os.supports_dir_fd`` check. The
    returned callable takes ``(source, destination)`` and returns ``True`` on
    success or ``False`` when the KERNEL/FILESYSTEM under the symbol lacks the
    no-replace flag (ENOSYS/EINVAL/EOPNOTSUPP -- an old kernel or an NFS mount),
    so the caller falls back exactly as if the symbol were absent. An existing
    destination raises ``FileExistsError``; anything else raises ``OSError``."""
    import ctypes as _ctypes
    import errno as _errno
    import os as _os

    try:
        libc = _ctypes.CDLL(None, use_errno=True)
    except (OSError, TypeError):
        return None  # no dlopen(NULL) on this runtime (e.g. the Windows CRT)

    def _finish(result, destination):
        if result == 0:
            return True
        code = _ctypes.get_errno()
        if code in (_errno.EEXIST, _errno.ENOTEMPTY):
            raise FileExistsError(code, _os.strerror(code), destination)
        flag_unsupported = {_errno.ENOSYS, _errno.EINVAL}
        flag_unsupported.add(getattr(_errno, "EOPNOTSUPP", _errno.ENOSYS))
        if code in flag_unsupported:
            return False
        raise OSError(code, _os.strerror(code), destination)

    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is not None:
        renameat2.argtypes = [_ctypes.c_int, _ctypes.c_char_p,
                              _ctypes.c_int, _ctypes.c_char_p, _ctypes.c_uint]
        renameat2.restype = _ctypes.c_int

        def _syscall(source, destination):
            at_fdcwd = -100      # AT_FDCWD: both paths resolve from the cwd
            rename_noreplace = 1  # <linux/fs.h> RENAME_NOREPLACE
            return _finish(
                renameat2(at_fdcwd, _os.fsencode(source),
                          at_fdcwd, _os.fsencode(destination),
                          rename_noreplace),
                destination,
            )
        return _syscall

    renamex_np = getattr(libc, "renamex_np", None)
    if renamex_np is not None:
        renamex_np.argtypes = [_ctypes.c_char_p, _ctypes.c_char_p,
                               _ctypes.c_uint]
        renamex_np.restype = _ctypes.c_int

        def _syscall(source, destination):
            rename_excl = 0x00000004  # <stdio.h> RENAME_EXCL: no replace
            return _finish(
                renamex_np(_os.fsencode(source), _os.fsencode(destination),
                           rename_excl),
                destination,
            )
        return _syscall

    return None  # a libc, but neither no-replace symbol


def rename_no_replace(source, destination) -> None:
    """Publish ``source`` at ``destination`` atomically, refusing -- never
    replacing -- a destination that already exists.

    The plain publish idiom (check ``destination`` exists, then ``os.replace``)
    leaves a window between the check and the rename: a destination created
    inside it is silently clobbered. Here the existence check and the rename
    are ONE operation, so a racing creation surfaces as ``FileExistsError``
    (leaving the source in place for the caller's cleanup) instead of being
    overwritten. Works for regular files and directories; like every
    tmp-then-``os.replace`` writer in this codebase, the source must live on
    the destination's own filesystem.

    Capability-gated, never platform-named:

    1. a libc exposing a no-replace rename (:func:`_libc_rename_no_replace`)
       does the whole publish as one syscall, files and directories alike;
    2. a regular-file source falls back to ``os.link`` + ``os.unlink``:
       hard-linking refuses an existing name atomically on every mainstream
       filesystem (NTFS included), then the now-duplicate source name is
       dropped (a crash between the two leaves only a harmless extra name);
    3. a directory source falls back to CLAIMING the destination name with
       ``os.mkdir`` -- atomic, an existing name raises ``FileExistsError``
       here -- then renaming over the just-claimed empty directory. POSIX
       ``os.rename`` replaces it in one step (only OUR claim, never
       third-party data); a runtime whose ``os.rename`` refuses ANY existing
       destination (the Windows CRT) lands in the retry below, where that
       same native refusal keeps the no-replace guarantee if a racer takes
       the name in between.
    """
    import errno as _errno
    import os as _os

    syscall = _libc_rename_no_replace()
    if syscall is not None and syscall(source, destination):
        return

    if not _os.path.isdir(source):
        _os.link(source, destination)
        _os.unlink(source)
        return

    _os.mkdir(destination, 0o700)
    try:
        _os.rename(source, destination)
    except OSError as exc:
        # A rename that refuses the claim itself: drop the claim and rename
        # again. Only a runtime with natively no-replace ``os.rename`` refuses
        # an EMPTY directory destination, so the retry cannot clobber.
        if exc.errno not in (_errno.EEXIST, _errno.ENOTEMPTY, _errno.EACCES):
            raise
        _os.rmdir(destination)
        _os.rename(source, destination)


def safe_json_dumps(obj, **kwargs) -> str:
    """``json.dumps`` that refuses to emit RFC-8259-invalid output.

    Python's default (``allow_nan=True``) silently serializes
    ``float('nan')`` / ``float('inf')`` / ``float('-inf')`` as the bare,
    non-standard tokens ``NaN`` / ``Infinity`` / ``-Infinity``. Any strict
    JSON parser (JavaScript's ``JSON.parse``, most non-Python consumers)
    throws on those, and ``jq`` silently coerces them to ``null`` (data loss).
    Since hotato advertises its ``--format json`` output as literal,
    paste-ready, agent-drivable JSON, every emitter forces ``allow_nan=False``
    and converts the resulting ``ValueError`` into the tool's standard clean,
    finite-number usage error (caught by the CLI/MCP HANDLED boundary -> exit
    2, structured error) instead of shipping broken JSON."""
    kwargs.setdefault("allow_nan", False)
    try:
        return _json.dumps(obj, **kwargs)
    except ValueError as exc:
        raise ValueError(
            "a value in the output is not a finite number (NaN/Infinity); "
            "check the input fix plan / config for non-finite numbers."
        ) from exc


# =========================================================================
# Shared structural / parse helpers.
#
# These centralize idioms that were reimplemented across the schema validators
# (conversation / conversation-test / scenario / rubric) and the file loaders.
# The MECHANISM is shared here; each caller keeps its own schema-specific
# message text, which is load-bearing per that schema's honesty invariant.
# This module is a leaf (only ``_engine.vad``), so every caller can import it
# with no cycle.
# =========================================================================

def load_json_file(path, label=None, *, encoding: str = "utf-8"):
    """Open a regular file (FIFO-safe via :func:`open_regular`) and ``json.load``
    it, converting a ``JSONDecodeError`` into the standard usage ``ValueError``
    (the caller's exit-2 path). ``label`` overrides how the file is named in that
    error message (default ``repr(path)``)."""
    with open_regular(path, "r", encoding=encoding) as fh:
        try:
            return _json.load(fh)
        except _json.JSONDecodeError as exc:
            subject = label if label is not None else repr(path)
            raise ValueError(f"{subject} is not valid JSON: {exc}") from exc


def reject_overall_score(obj, message: str) -> None:
    """The honesty-wall mechanism: refuse a mapping that carries a forbidden
    ``overall_score`` key. One check, shared by every schema validator; the
    ``message`` stays the caller's, because each schema's wording is load-bearing
    (a scenario 'never scores anything', a conversation-test 'success is a
    boolean', ...)."""
    if isinstance(obj, dict) and "overall_score" in obj:
        raise ValueError(message)


def check_kind_version(doc, *, kind, version, subject: str) -> None:
    """Structural ``kind``+``version`` const check shared by the schema
    validators. The ``kind`` mismatch message is identical across schemas; the
    version-mismatch message differs only by ``subject`` (e.g. ``"conversation"``,
    ``"suite"``). Raises ``ValueError`` on a mismatch."""
    if doc.get("kind") != kind:
        raise ValueError(f"'kind' must be {kind!r}, got {doc.get('kind')!r}")
    if doc.get("version") != version:
        raise ValueError(
            f"unsupported {subject} version {doc.get('version')!r}; "
            f"this build supports version {version}"
        )


# A word-shaped token (snake_case / dotted / hyphenated) may be emitted BARE in
# the small YAML/flow subset the assertion + scenario + conversation-test
# emitters share (and the parser reads back); any other scalar must be quoted so
# the subset reads it back verbatim. ONE definition -- both assert_'s emitter and
# conversation_test's starter emitter import it (it had been copy-pasted between
# them to avoid an import cycle; there is none through this leaf module).
SAFE_BARE_TOKEN_RE = _re.compile(r"^[A-Za-z0-9_.\-]+$")
YAML_RESERVED_BARE = ("true", "false", "null", "~", "")


def is_safe_bare_token(s: str) -> bool:
    """True if ``s`` may be rendered as a bare token in the shared YAML/flow
    subset: a word-shaped token that is not a reserved scalar."""
    return bool(SAFE_BARE_TOKEN_RE.match(s)) and s.lower() not in YAML_RESERVED_BARE


def format_public_number(value) -> str:
    """Locale-independent, bounded numeric formatting for share-safe public
    sentences (``.6g``). ONE definition -- the assertion engine's
    ``public_reason`` and the Failure Record's contract-observed sentence both
    call it -- so a platform's float formatting can never change a rendered
    headline (e.g. ``0.25`` is ``"0.25"`` everywhere, never ``"0.250000001"``).
    ``.6g`` also caps precision, which incidentally erases float round-trip
    artifacts (``0.1 + 0.2`` renders ``"0.3"``)."""
    return format(float(value), ".6g")


class ChannelRangeError(ValueError):
    """A caller/agent channel index that is out of range for a recording. A
    ``ValueError`` subclass so every existing ``except ValueError`` and the
    :data:`HANDLED` contract still catch it (exit 2, structured error), but a
    distinct type so a batch command (``analyze`` / ``loop`` / ``sweep``) can
    tell a GLOBAL flag mistake -- the same bad ``--caller-channel`` /
    ``--agent-channel`` for every file -- apart from a genuinely per-file
    problem (a mono or corrupt WAV) and propagate it as a usage error instead
    of silently degrading it into a per-file skip."""


TOOL = "hotato"
SCHEMA_VERSION = "1"
# Every failure class maps to the CLI's existing exit-2 (unusable input / usage
# error) convention; the result envelope's own exit_code stays frozen to 0 or 1.
ERROR_EXIT_CODE = 2

# The exception classes the input-hardening layer raises for a clean, expected
# error (never a bug). Both surfaces catch exactly these and turn them into the
# structured error object; anything else is a real fault and must not be masked.
#
# ``OSError`` (the superclass of FileNotFoundError, PermissionError,
# IsADirectoryError, NotADirectoryError, FileExistsError, ...) is included so that
# EVERY filesystem-input problem -- not just a missing file -- gets the same clean
# exit-2 / structured-json treatment instead of leaking a raw traceback and the
# wrong exit code. A directory passed where a file is expected, an unreadable
# (chmod 000) input, or an existing --out that cannot be replaced are all input
# errors, not bugs.
#
# ``MemoryError`` is included so that an oversized recording (the decode funnel
# fully materializes a WAV's PCM bytes in one ``readframes`` call, with no
# pre-flight size cap) is refused cleanly -- exit 2, structured error -- instead
# of a raw traceback and the uncaught-exception default exit code.
#
# ``RecursionError`` is included so a pathologically deeply nested JSON input
# (e.g. thousands of nested arrays in a webhook payload, a --scenarios-dir
# scenario file, or a contract.json) gets the same clean exit-2 treatment
# instead of a bare traceback: CPython's stdlib ``json`` decoder recurses once
# per nesting level and raises a bare ``RecursionError`` (not a
# ``json.JSONDecodeError``) on deeply nested input. Neither MemoryError nor
# RecursionError is a subclass of ValueError or OSError, so both must be
# listed explicitly.
HANDLED = (ValueError, OSError, BackendUnavailable, MemoryError, RecursionError)

# Stable error_code slugs. Append-only: a consumer may branch on these, so an
# existing slug never changes meaning. Kept in sync with the enum in
# schema/error.v1.json.
ERROR_CODES = (
    "missing_input",
    "mode_conflict",
    "mono_as_stereo",
    "sample_rate_mismatch",
    "file_not_found",
    "unknown_suite",
    "not_scorable",
    "backend_unavailable",
    "usage_error",
    "input_too_deeply_nested",
)

# CLI flag -> MCP parameter name, for rewriting a surfaced message so it
# instructs the model in its own vocabulary. Applied longest-key-first so that
# for example "--caller-channel" is rewritten before "--caller".
_FLAG_TO_PARAM = {
    "--caller-channel": "caller_channel",
    "--agent-channel": "agent_channel",
    "--max-talk-over": "max_talk_over_sec",
    "--max-time-to-yield": "max_time_to_yield_sec",
    "--stereo": "stereo",
    "--caller": "caller",
    "--agent": "agent",
    "--suite": "suite",
    "--onset": "onset_sec",
    "--stack": "stack",
    "--expect": "expect",
}


def rewrite_flags(message: str) -> str:
    """Rewrite CLI flag names in a message to the MCP tool's parameter names, so
    a message authored for the CLI correctly instructs a model calling the tool.
    Longest flag first so a prefix flag never eats a longer one."""
    out = message
    for flag in sorted(_FLAG_TO_PARAM, key=len, reverse=True):
        out = out.replace(flag, _FLAG_TO_PARAM[flag])
    return out


def classify(exc: Exception) -> tuple[str, str]:
    """Map a raised, expected error to ``(error_code, message)``. Pure; no side
    effects. The message is the CLI-vocabulary text (flags intact); callers that
    surface to a model rewrite it with :func:`rewrite_flags`."""
    if isinstance(exc, BackendUnavailable):
        return "backend_unavailable", str(exc)
    if isinstance(exc, RecursionError):
        # RecursionError's own str() names the innermost recursive call
        # (interpreter-internal, not useful to a caller), so it needs its own
        # branch ahead of the generic ``msg = str(exc)`` fallback below.
        return (
            "input_too_deeply_nested",
            "input JSON is too deeply nested to parse safely.",
        )
    if isinstance(exc, MemoryError):
        # MemoryError's own str() is usually empty, so it needs its own
        # branch ahead of the generic ``msg = str(exc)`` fallback below --
        # otherwise the surfaced message would be blank.
        return (
            "usage_error",
            "the recording is too large to decode in memory. Score a "
            "shorter clip, or run on a machine with more RAM.",
        )
    if isinstance(exc, FileNotFoundError):
        name = getattr(exc, "filename", None)
        if name:
            return "file_not_found", f"{name!r}: no such file."
        return "file_not_found", str(exc) or "no such file."
    if isinstance(exc, OSError):
        # Any other filesystem-input error (a directory where a file was
        # expected, a permission-denied read/write, an --out that already
        # exists). A clean usage error, not a crash: name the path and the OS
        # reason without a Python traceback.
        name = getattr(exc, "filename", None)
        reason = getattr(exc, "strerror", None) or str(exc)
        if name:
            return "usage_error", f"{name!r}: {reason}."
        return "usage_error", reason or "unusable file input."

    msg = str(exc)
    low = msg.lower()
    if "is not scorable:" in low:
        # trust.not_scorable_message's marker: the input-health gate refused
        # this recording (identical channels, a silent channel, too little
        # speech to attribute a turn). Already a declared, documented code in
        # schema/error.v1.json -- reachable at last -- so a machine reader can
        # tell "your export is wrong" from "you typed the flag wrong".
        return "not_scorable", msg
    if "has one channel" in low:
        return "mono_as_stereo", msg
    if "sample-rate mismatch" in low:
        return "sample_rate_mismatch", msg
    if "unknown suite" in low:
        return "unknown_suite", msg
    if ("cannot be combined with a single recording" in low
            or "two different result files" in low):
        return "mode_conflict", msg
    if low.startswith("provide "):
        return "missing_input", msg
    return "usage_error", msg


def error_object(error_code: str, message: str) -> dict:
    """Build the structured error object (schema/error.v1.json)."""
    return {
        "tool": TOOL,
        "schema_version": SCHEMA_VERSION,
        "ok": False,
        "error_code": error_code,
        "message": hide_url_keys(message),
        "exit_code": ERROR_EXIT_CODE,
    }


def cli_error(exc: Exception) -> dict:
    """The structured error for the CLI ``--format json`` path: CLI-vocabulary
    message (the user is on the CLI, so the flag names are the right vocabulary)."""
    code, message = classify(exc)
    return error_object(code, message)


def mcp_error(exc: Exception) -> dict:
    """The structured error for the one MCP tool: same shape and error_code as
    the CLI, with the message rewritten from CLI flags to tool parameter names."""
    code, message = classify(exc)
    return error_object(code, rewrite_flags(message))


def validate_input_mode(
    stereo=None, caller=None, agent=None, suite=None
) -> None:
    """Structurally enforce EXACTLY ONE input mode for the MCP tool (the wire
    equivalent of a ``oneOf`` / pydantic root validator): a single recording
    (``stereo``, or BOTH ``caller`` and ``agent``) OR a ``suite``, never both and
    never an incomplete single. Raises a ValueError that :func:`classify` maps to
    ``mode_conflict`` or ``missing_input``, so a bad combination is a clean
    structured error rather than a raw throw. Messages are already in tool
    (parameter-name) vocabulary."""
    single_any = bool(stereo or caller or agent)
    if suite and single_any:
        raise ValueError(
            "suite runs the bundled labelled battery and cannot be combined "
            "with a single recording (stereo / caller / agent). Pass exactly "
            "one input mode: a single recording, or suite."
        )
    if suite:
        return
    if stereo:
        return
    if caller and agent:
        return
    raise ValueError(
        "provide a single recording (stereo, or BOTH caller and agent), or "
        "suite to run the bundled battery. Pass exactly one input mode."
    )


#: Folders a system keeps for itself on a drive: found files, trash, snapshots,
#: indexes. Often only the administrator may open them. ``.Trash-1000`` and the
#: like are named by :func:`walk_recordings` itself.
_SYSTEM_FOLDERS = {"lost+found", "system volume information", "$recycle.bin",
                   "recycler", ".trashes", ".spotlight-v100", ".fseventsd",
                   ".documentrevisions-v100", ".temporaryitems",
                   ".snapshots", ".snapshot", "#recycle", "@recycle", "@eadir"}


def walk_recordings(folder: str):
    """``os.walk`` for a folder of recordings, but a subfolder that cannot be
    read stops it. ``os.walk`` leaves such a subfolder out without a word, and
    every number would then be given without its calls. Passed over are the
    folders a system keeps for itself, and one that is gone by now. A linked
    subfolder is not followed either (its calls could count twice, or it could
    lead back here), and a note on stderr says so."""
    def stop(exc: OSError) -> None:
        path = str(exc.filename or folder)
        name = _os.path.basename(path).lower()
        if path != folder and (
                isinstance(exc, (FileNotFoundError, NotADirectoryError))
                or name in _SYSTEM_FOLDERS or name.startswith(".trash-")):
            return
        raise ValueError(
            f"The folder {path!r} cannot be read ({exc.strerror or exc}), so its "
            "recordings would be missing from the result. Give yourself read "
            "access to it, or move it out of the folder you check."
        ) from exc

    links = []
    for root, dirs, files in _os.walk(folder, onerror=stop):
        links += [path for path in (_os.path.join(root, d) for d in dirs)
                  if _os.path.islink(path)]
        yield root, dirs, files
    if links:
        names = ", ".join(repr(path) for path in sorted(links)[:3])
        more = f" and {len(links) - 3} more" if len(links) > 3 else ""
        print(f"note: linked folders are not followed: {names}{more}. Recordings in "
              "them are not in this result; check such a folder by its own path.",
              file=_sys.stderr)
