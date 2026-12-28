"""``hotato cloud``: the command surface for the optional team app.

This module is part of the stdlib-only core. ``push`` needs nothing beyond the
standard library (so a CI box can post artifacts without installing the extra);
``serve`` and ``admin`` import the ``hotato.cloud`` package lazily and say what
to install when it is missing.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from . import errors as _errors

TESTRUN = "hotato.testrun.v1"
EVENT = "hotato.monitorevent.v1"
BATCH = 200
# The server's own tokens are far longer. A token of one or two characters is
# also found inside ordinary words, so masking it would garble the printed lines.
MIN_TOKEN = 8
EXIT_CODES = {
    "cloud": ((2, "no subcommand given (see hotato cloud serve --help)"),),
    "cloud serve": (
        (0, "the server ran and shut down cleanly"),
        (2, "the [cloud] extra is not installed, or HOTATO_CLOUD_SECRET is missing or too short"),
    ),
    "cloud push": (
        (0, "every artifact was accepted by the server"),
        (1, "the server rejected at least one artifact (the reason is printed)"),
        (2, "nothing to push, an unreadable file, an unknown schema, or the server was "
            "unreachable / refused the token"),
    ),
    "cloud admin": (
        (2, "no subcommand given (see hotato cloud admin create-user --help)"),
    ),
    "cloud admin reset-user": (
        (0, "the account's password, second factor, sessions, linked sign-ons, API tokens and "
            "unused invitations were removed"),
        (2, "the [cloud] extra is missing, the secret is not set, no account has the email, or "
            "the new password was refused"),
    ),
    "cloud admin check-accounts": (
        (0, "nothing to look at"),
        (1, "at least one account or token is listed"),
        (2, "the [cloud] extra is missing or the secret is not set"),
    ),
    "cloud admin create-user": (
        (0, "the account, its organisation and a first project were created"),
        (2, "the [cloud] extra is missing, the secret is not set, the email exists, or the "
            "password is too short"),
    ),
}


def _need_extra() -> Optional[int]:
    try:
        import importlib.util as u
        missing = [n for n in ("fastapi", "sqlalchemy", "jinja2", "uvicorn", "argon2",
                               "cryptography", "multipart") if u.find_spec(n) is None]
    except Exception:  # pragma: no cover
        missing = []
    if missing:
        print("error: the team app needs the optional extra. Install it with:\n"
              "  pip install 'hotato[cloud]'\n"
              f"(missing: {', '.join(missing)})", file=sys.stderr)
        return 2
    return None


def _cmd_serve(args) -> int:
    rc = _need_extra()
    if rc:
        return rc
    import importlib
    return importlib.import_module("hotato.cloud.cli").serve(args.host, args.port)


def _cmd_create_user(args) -> int:
    rc = _need_extra()
    if rc:
        return rc
    import importlib
    password = os.environ.get("HOTATO_CLOUD_NEW_PASSWORD") or None
    return importlib.import_module("hotato.cloud.cli").create_user(
        args.email, args.org, password)


def _cmd_reset_user(args) -> int:
    rc = _need_extra()
    if rc:
        return rc
    import importlib
    password = os.environ.get("HOTATO_CLOUD_NEW_PASSWORD") or None
    return importlib.import_module("hotato.cloud.cli").reset_user(
        args.email, set_password=args.set_password, password=password)


def _cmd_check_accounts(args) -> int:
    rc = _need_extra()
    if rc:
        return rc
    import importlib
    return importlib.import_module("hotato.cloud.cli").check_accounts()


# ----------------------------------------------------------------------- push

def _is_loopback(host: str) -> bool:
    return host in ("localhost", "127.0.0.1", "::1", "[::1]")


def _read_artifacts(path: Path) -> List[Tuple[str, object]]:
    """(label, parsed JSON value) for a file or a directory tree of .json/.jsonl."""
    files = [path] if path.is_file() else sorted(
        p for p in path.rglob("*") if p.is_file() and p.suffix in (".json", ".jsonl"))
    out = []
    for f in files:
        with _errors.open_regular(f, "r", encoding="utf-8") as fh:  # FIFO-safe
            text = fh.read()
        if f.suffix == ".jsonl":
            for n, line in enumerate(text.splitlines(), 1):
                if line.strip():
                    out.append((f"{f}:{n}", json.loads(line)))
        else:
            out.append((str(f), json.loads(text)))
    return out


def _schema_of(v) -> Optional[str]:
    if isinstance(v, dict):
        return v.get("schema")
    if isinstance(v, list) and v and isinstance(v[0], dict):
        return v[0].get("schema")
    return None


def _scrub(text: str, token: str) -> str:
    """``text`` without the token: for every printed line that the server or
    the system worded. The token is the only secret left to mask, because
    ``push`` refuses an address that holds a user name or password."""
    return text.replace(token, "<redacted>") if token else text


class RedirectRefused(urllib.error.URLError):
    """The server answered a push with a redirect. The request carries the
    token, so it is sent on to no address: another host, another port and http
    after https would hand the token to a third party, and a redirect on the
    same server would turn the POST into a GET without the artifact, which no
    server accepts as a push. ``target`` is the scheme, host and port of where the
    server pointed; the path is hidden, because it can repeat the path of --url."""

    def __init__(self, target: str):
        self.target = _errors.sanitize_destination(target)
        super().__init__(f"redirect to {self.target}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Python before 3.11 does not treat 308 as a redirect on its own.
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        if fp is not None:
            fp.close()
        raise RedirectRefused(newurl)


def _post(url: str, token: str, body) -> Tuple[int, str]:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "User-Agent": "hotato-cloud-push"})
    handlers = [_NoRedirect()]
    if _is_loopback(urllib.parse.urlparse(url).hostname or ""):
        # This machine is reached directly. Through http_proxy the token would
        # leave it, unencrypted over plain http.
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=60) as r:  # noqa: S310 operator-supplied URL
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def push(path: str, url: str, project: str, token: str, *,
         allow_insecure: bool = False, out=print, poster: Callable = _post) -> int:
    if _errors.holds_at_sign(url):
        # Refused before the address is parsed, looked up or asked: the HTTP
        # library keeps a user name and password inside the host name, and a
        # password with a "/" in it makes its own first part the host, which
        # would get the request and the token. The line repeats none of the address.
        out('error: --url must not hold a user name or password, so an "@" is refused '
            'anywhere in it; the token goes in --token, and an "@" that belongs to the '
            "path is written %40")
        return 2
    # The same rule as for every command that sends a key (errors.address_fault).
    fault = _errors.address_fault(url)
    if fault == "percent":
        # The HTTP library turns %40 in the host part back into "@" and looks the
        # user name and password up with the host. A sign written %2540 is not
        # decoded twice, but the secret would be looked up or printed just the
        # same. The line repeats none of the address.
        out('error: --url must not hold a "%" in its host part, because %40 there is an "@" '
            "and what stands before it a user name or password; the token goes in --token "
            "(the zone of an IPv6 address is written %25, as in [fe80::1%25eth0])")
        return 2
    if fault == "backslash":
        out('error: --url must not hold a "\\" in its host part; write the address with '
            "slashes, such as https://hotato.example.com")
        return 2
    if fault == "invalid":
        # "http://localhost:.other.example:80" parses as the host localhost with a
        # broken port, but the HTTP library looks up "localhost:.other.example".
        raise http.client.InvalidURL("the address is not valid")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        out("error: --url must be an http(s) address such as https://hotato.example.com")
        return 2
    if parsed.scheme == "http" and not _is_loopback(parsed.hostname or "") and not allow_insecure:
        out("error: refusing to send the token over plain http to a non-local host "
            "(use https, or --allow-insecure)")
        return 2
    p = Path(path)
    if not p.exists():
        out(f"error: {path} does not exist")
        return 2
    try:
        items = _read_artifacts(p)
    except (OSError, ValueError) as exc:
        out(f"error: cannot read artifacts: {exc}")
        return 2
    base = url.rstrip("/") + f"/api/v1/projects/{urllib.parse.quote(project, safe='')}"
    testruns = [(lbl, v) for lbl, v in items if _schema_of(v) == TESTRUN]
    events = [(lbl, v) for lbl, v in items if _schema_of(v) == EVENT]
    unknown = [lbl for lbl, v in items if _schema_of(v) not in (TESTRUN, EVENT)]
    for lbl in unknown:
        out(f"skipped {lbl}: not a {TESTRUN} or {EVENT} artifact")
    if not testruns and not events:
        out(f"error: nothing to push under {path}")
        return 2
    rejected = failed = ok = 0
    for lbl, v in testruns:
        status, body = poster(base + "/testruns", token, v)
        if status in (401, 404):
            out(f"error: the server refused the token or project (HTTP {status})")
            return 2
        if status == 201:
            ok += 1
            out(f"pushed test run from {lbl}")
        else:
            rejected += 1
            out(f"rejected {lbl}: HTTP {status} {_scrub(body, token)[:300]}")
    flat = []
    for lbl, v in events:
        flat.extend((lbl, e) for e in (v if isinstance(v, list) else [v]))
    for i in range(0, len(flat), BATCH):
        chunk = flat[i:i + BATCH]
        status, body = poster(base + "/events", token, [e for _, e in chunk])
        if status in (401, 404):
            out(f"error: the server refused the token or project (HTTP {status})")
            return 2
        if status == 201:
            ok += len(chunk)
        else:
            rejected += len(chunk)
            out(f"rejected {len(chunk)} events starting at {chunk[0][0]}: "
                f"HTTP {status} {_scrub(body, token)[:300]}")
    out(f"pushed {ok} artifact(s); rejected {rejected}; skipped {len(unknown)}")
    return 1 if rejected else (2 if failed else 0)


def _cmd_push(args) -> int:
    url = args.url or os.environ.get("HOTATO_CLOUD_URL", "")
    project = args.project or os.environ.get("HOTATO_CLOUD_PROJECT", "")
    # A pasted secret often ends in a line break, which is not part of the token.
    token = (args.token or os.environ.get("HOTATO_CLOUD_TOKEN", "")).strip()
    if not (url and project and token):
        print("error: --url, --project and --token are required "
              "(or HOTATO_CLOUD_URL, HOTATO_CLOUD_PROJECT, HOTATO_CLOUD_TOKEN)", file=sys.stderr)
        return 2
    # Control characters, U+0085 among them, and the line and paragraph separators.
    if any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in token):
        # Said in its own words and before any request; the token is not printed.
        print("error: the token holds a line break or control character "
              "(see --token and HOTATO_CLOUD_TOKEN)", file=sys.stderr)
        return 2
    if not all(" " <= ch <= "~" for ch in token):
        # A pasted no-break space or soft hyphen looks like nothing on the screen,
        # and the server would only answer that the token is wrong.
        print("error: the token holds a character that no token has, such as a no-break "
              "space, a soft hyphen or a letter with an accent; copy it again (see "
              "--token and HOTATO_CLOUD_TOKEN)", file=sys.stderr)
        return 2
    if len(token) < MIN_TOKEN:
        print(f"error: the token is too short: a token has at least {MIN_TOKEN} characters "
              "(see --token and HOTATO_CLOUD_TOKEN)", file=sys.stderr)
        return 2
    # A secret inside the address stays out of the terminal and CI logs: every
    # line below names the address through this one masked form, the scheme, host
    # and port. The path is hidden: it can hold a password or the token.
    safe = _errors.sanitize_destination(url)
    try:
        return push(args.path, url, project, token, allow_insecure=args.allow_insecure)
    except RedirectRefused as exc:
        print(f"error: {safe} answered with a redirect to {_scrub(exc.target, token)}; "
              "the token is not sent on after a redirect, so give the final address of "
              "your server as --url", file=sys.stderr)
        return 2
    except http.client.InvalidURL:
        # The HTTP library's address error only. Its text repeats part of the
        # address, so none of it is printed.
        print(f"error: could not reach {safe}: the address is not valid; check the host "
              "and port, and leave out any user name or password (the token goes in "
              "--token)", file=sys.stderr)
        return 2
    except ValueError:
        # Not the address error above: the address or the token holds something
        # that cannot be sent (a character no request can carry). The text of
        # the error can repeat either one, so none of it is printed.
        print(f"error: could not send to {safe}: the address or the token is not in a "
              "form that can be sent (check both for stray characters)", file=sys.stderr)
        return 2
    except (urllib.error.URLError, OSError) as exc:
        reason = _scrub(str(getattr(exc, "reason", exc)), token)
        print(f"error: could not reach {safe}: {reason}", file=sys.stderr)
        return 2
    except http.client.HTTPException:
        # An answer that is not HTTP, or a cut-off one. Its text is whatever the
        # service sent, the request with the token included, so none is printed.
        print(f"error: could not read the answer of {safe}: it is not a complete HTTP "
              "answer; check the host and port", file=sys.stderr)
        return 2


# ------------------------------------------------------------------- register


def json_envelope(command: str, fn, summary: Optional[dict] = None) -> int:
    """Run ``fn()`` (returns the exit code) with its printed lines captured, then print
    one JSON object: ``{"tool", "command", "ok", "exit_code", "messages", ...summary}``."""
    import contextlib
    import io

    buf, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        rc = fn()
    lines = [ln for ln in (buf.getvalue() + err.getvalue()).splitlines() if ln.strip()]
    doc = {"tool": "hotato", "command": command, "ok": rc == 0, "exit_code": rc,
           "messages": lines}
    doc.update(summary or {})
    print(json.dumps(doc, indent=2, sort_keys=True))
    return rc
