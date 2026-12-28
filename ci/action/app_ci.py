"""The Action's link to a hotato Cloud project (stdlib only).

``fetch``   downloads the project's pinned test set with the project API token and lays
            it out the way the sprint kit does: ``<out>/contracts/`` (moments the agent
            handled within the limits: a failure here is a regression and fails the
            build) and ``<out>/contracts-known-failing/`` (moments that already broke a
            limit when they were pinned: listed, never silently passing, never failing
            the build). Writes the step outputs.
``report``  runs after the gate step: verifies what the gate did not (the known-failing
            set), measures the stated gates, posts the run back to the project so it
            shows under Tests, writes the job summary, and exits 1 when a pinned
            expected-pass moment turned red or a gate was breached.

The token is read from the environment, sent only as a bearer header to the one host named
by ``app-url``, never printed, and redirects are never followed. A plain-http URL is
accepted only for a loopback host (tests, a local app); anything else must be https.
Every value arrives through the environment (``HOTATO_APP_*``); nothing is shell
evaluated. Exit codes: 0 pass, 1 gate failed, 2 could not run (fail closed).
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any, Dict, List, Optional, Tuple

EXPECTED, KNOWN = "expected-pass", "known-failing"
DIRS = {EXPECTED: "contracts", KNOWN: "contracts-known-failing"}
MAX_ZIP_BYTES = 256 * 1024 * 1024
MAX_FILES = 20000
TIMEOUT_S = 60
LOOPBACK = ("127.0.0.1", "localhost", "::1")
_PID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class AppError(Exception):
    """Why the run cannot be made; the step exits 2 with this text."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get("HOTATO_APP_" + name, default).strip()


def _outputs(values: Dict[str, str]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            for k, v in values.items():
                fh.write(f"{k}={str(v).replace(chr(10), ' ')}\n")


def _summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


def _annotation(level: str, title: str, message: str) -> None:
    """Print one GitHub workflow command. Only properties need escaped colons and commas."""
    escapes = str.maketrans({"%": "%25", "\r": "%0D", "\n": "%0A"})
    title = title.translate(escapes).replace(":", "%3A").replace(",", "%2C")
    print(f"::{level} title={title}::{message.translate(escapes)}")


def _base() -> Tuple[str, str, str]:
    url, pid, token = _env("URL").rstrip("/"), _env("PROJECT"), os.environ.get("HOTATO_APP_TOKEN", "")
    p = urllib.parse.urlsplit(url)
    if not p.hostname or p.query or p.fragment or p.username:
        raise AppError("app-url must be the app's address, e.g. https://app.example.com")
    if p.scheme != "https" and not (p.scheme == "http" and p.hostname in LOOPBACK):
        raise AppError("app-url must be https (plain http is accepted only for localhost)")
    if not _PID_RE.match(pid):
        raise AppError("project must be the project id shown in the app's Settings")
    if not token:
        raise AppError("token is empty: pass a project API token from a secret")
    return url, pid, token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # the token must never follow a redirect
        return None


def _call(method: str, url: str, token: str, body: Optional[bytes] = None,
          limit: int = MAX_ZIP_BYTES) -> Tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("User-Agent", "hotato-action")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=TIMEOUT_S) as resp:
            data = resp.read(limit + 1)
            if len(data) > limit:
                raise AppError("the app's answer is larger than the Action accepts")
            return resp.status, data
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(4096)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise AppError(f"the app could not be reached: {type(exc).__name__}") from None


def _explain(status: int, data: bytes, what: str) -> AppError:
    hint = {401: "the token is missing, wrong, revoked or expired",
            404: "the project id is not one this token belongs to",
            402: "the workspace is suspended"}.get(status, f"HTTP {status}")
    return AppError(f"{what} was refused: {hint}")


def safe_extract(blob: bytes, out: str) -> int:
    """Unpack the zip under ``out`` refusing absolute paths, '..', links and bombs."""
    n = 0
    root = os.path.realpath(out)
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_ZIP_BYTES:
            raise AppError("the test set zip is larger than the Action accepts")
        for info in infos:
            name = info.filename
            if (name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/")
                    or (info.external_attr >> 16) & 0o170000 == 0o120000):
                raise AppError(f"the test set zip holds an unsafe path: {name[:80]!r}")
            target = os.path.realpath(os.path.join(out, name))
            if os.path.commonpath([root, target]) != root:
                raise AppError("the test set zip holds a path outside the folder")
            if name.endswith("/"):
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(zf.read(info))
            n += 1
    return n


def fetch() -> int:
    for k in ("SUITE", "TEST", "CONTRACTS"):
        if _env(k):
            raise AppError("with app-url set, leave contracts empty: the "
                           "test set comes from the app")
    url, pid, token = _base()
    out = _env("OUT", ".hotato/app-set")
    status, data = _call("GET", f"{url}/api/v1/projects/{pid}/testset/bundle.zip", token)
    if status != 200:
        raise _explain(status, data, "fetching the test set")
    os.makedirs(out, exist_ok=True)
    safe_extract(data, out)
    with open(os.path.join(out, "manifest.json"), encoding="utf-8") as fh:
        man = json.load(fh)
    counts = {k: sum(1 for c in man.get("contracts", []) if c.get("set") == k) for k in DIRS}
    gate_dir = os.path.join(out, DIRS[EXPECTED])
    known_dir = os.path.join(out, DIRS[KNOWN])
    _outputs({"contracts": gate_dir if counts[EXPECTED] and os.path.isdir(gate_dir) else "",
              "known-failing": known_dir if counts[KNOWN] and os.path.isdir(known_dir) else "",
              "manifest": os.path.join(out, "manifest.json")})
    print(f"hotato app: {counts[EXPECTED]} expected-pass and {counts[KNOWN]} known-failing "
          f"contract(s) fetched from project {pid}")
    if not man.get("contracts"):
        _summary("### hotato test set\n\nThe project's test set is empty: nothing to gate. "
                 "Pin a failing call in the app to add one.")
    return 0


# --------------------------------------------------------------------------- report

def _hotato(argv: List[str]) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("HOTATO_APP_TOKEN", None)
    if _env("INSTALL", "action") == "action" and os.environ.get("HOTATO_ACTION_PATH"):
        src = os.path.join(os.environ["HOTATO_ACTION_PATH"], "src")
        env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return subprocess.run([sys.executable, "-m", "hotato", *argv], capture_output=True,  # noqa: S603
                          text=True, env=env, timeout=1800)


def _verify(directory: str, replay: str = "") -> Dict[str, Dict[str, Any]]:
    """contract id -> its ``contract verify`` result for every bundle in ``directory``."""
    if not os.path.isdir(directory):
        return {}
    argv = ["contract", "verify", directory, "--format", "json"]
    if replay:
        argv += ["--replay", "--agent", replay]
    proc = _hotato(argv)
    try:
        doc = json.loads(proc.stdout)
    except ValueError:
        raise AppError("hotato contract verify gave no result: " + (proc.stderr or "")[-300:]) from None
    return {str(r.get("id")): r for r in doc.get("results", [])}


def outcome(which: str, res: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """(outcome, detail) of one contract. An expected-pass that fails is a regression
    ("fail"); a known failure that fails again is "known-failing"; one that now passes is
    "fixed"."""
    if res is None:
        return "error", "no result"
    if res.get("authenticity") == "tampered":
        return "error", "the bundle changed after it was pinned"
    if (res.get("replay") or {}).get("error"):
        # Never the error itself: it can hold what the agent printed.
        return "error", ("replay failed: no call completed; run hotato contract verify "
                         "--replay yourself to see why")
    if not res.get("scorable", True) or not res.get("verdict_eligible", True):
        return "error", str(res.get("not_scorable_reason") or res.get("verdict_ineligible_reason") or "not scored")
    meas = res.get("measurement") or {}
    over = meas.get("talk_over_sec")
    detail = ("yielded" if meas.get("did_yield") else "did not yield") + (
        f", {float(over):.2f} s talk-over" if over is not None else "")
    ok = bool(res.get("passed"))
    if which == EXPECTED:
        return ("pass" if ok else "fail"), detail
    return ("fixed" if ok else "known-failing"), detail


def _ensure_importable() -> None:
    """Put the pinned Action checkout on sys.path (the gate step does the same for its own
    process); a preinstalled or pip-installed hotato needs nothing."""
    if _env("INSTALL", "action") == "action" and os.environ.get("HOTATO_ACTION_PATH"):
        src = os.path.join(os.environ["HOTATO_ACTION_PATH"], "src")
        if src not in sys.path:
            sys.path.insert(0, src)


def gate_metrics(wav: str) -> Dict[str, Any]:
    """Reply times and talk-over of one two-channel recording, defined as ``hotato check`` and
    the app define them: reply time = end of a caller turn to the agent's next speech
    (``autopsy_view.turn_data``); talk-over = seconds the agent started speaking over the caller
    (the scanner's ``agent_start_during_caller``; a caller barging in on the agent is not
    counted). Raises ``ValueError`` with the reason when the recording cannot be scored (mono,
    unreadable, or two channels that are not two parties). The single place a later shared
    timing module plugs in."""
    _ensure_importable()
    from hotato import autopsy_view, scan, trust
    from hotato._engine.score import ScoreConfig
    from hotato._engine.vad import energy_vad

    cfg = ScoreConfig()
    rep = trust.trust_report(wav, cfg=cfg)
    if not rep.get("scorable"):
        # the CLI's own words: one channel, or two channels that carry one voice, and so on
        msg = trust.not_scorable_message(os.path.basename(wav), rep)
        raise ValueError(msg.split("NOT SCORABLE:", 1)[-1].split(" Next step")[0].strip())
    res = scan.scan_recording(wav, cfg=cfg)
    rms_c, rms_a, hop, _sr, dur = scan.windowed_frame_rms(wav, 0, 1, cfg.frame_ms, cfg.hop_ms)
    turns = autopsy_view.turn_data(energy_vad(rms_c, hop, cfg.caller_vad).active,
                                   energy_vad(rms_a, hop, cfg.agent_vad).active, hop,
                                   cfg.onset_min_run_sec)
    over = sum(float((c.get("durations") or {}).get("overlap_sec") or 0.0)
               for c in res["candidates"] if c.get("kind") == "agent_start_during_caller")
    return {"replies": list(turns["reply_times_sec"]), "talk_over_s": over,
            "seconds": float(res.get("duration_sec") or dur or 0.0)}


def _percentile(values: List[float], q: float) -> Optional[float]:
    _ensure_importable()
    from hotato.turn_checks import _percentile as pct
    return pct(values, q)


def measure(dirs: List[str]) -> Dict[str, Any]:
    """The gate numbers over every pinned recording in the given folders, plus how many
    recordings could not be measured and why (never silently dropped)."""
    replies: List[float] = []
    over = seconds = 0.0
    files = 0
    skipped: List[Dict[str, str]] = []
    for d in dirs:
        for dirpath, _dn, names in sorted(os.walk(d)):
            for n in sorted(names):
                if not n.lower().endswith(".wav") or os.path.basename(dirpath) != "audio":
                    continue
                path = os.path.join(dirpath, n)
                name = os.path.relpath(path, d).split(os.sep)[0]
                try:
                    g = gate_metrics(path)
                except (ValueError, OSError, EOFError) as exc:
                    skipped.append({"recording": name, "reason": str(exc)[:200]})
                    continue
                files += 1
                replies += g["replies"]
                over += g["talk_over_s"]
                seconds += g["seconds"]
    minutes = seconds / 60.0
    return {"recordings": files, "turns": len(replies),
            "reply_p50_s": _percentile(replies, 0.5), "reply_p95_s": _percentile(replies, 0.95),
            "talk_over_s": round(over, 3), "minutes": round(minutes, 4),
            "talk_over_per_min": (round(over / minutes, 3) if minutes > 0 else None),
            "skipped": skipped}


def _limit(env_name: str, from_app: Any) -> Optional[float]:
    raw = _env(env_name)
    for v in (raw, from_app):
        if v not in (None, ""):
            try:
                f = float(v)
            except (TypeError, ValueError):
                raise AppError(f"{env_name.lower().replace('_', '-')}: a number of seconds") from None
            if not math.isfinite(f) or f <= 0:
                raise AppError(f"{env_name.lower().replace('_', '-')}: a number above 0")
            return f
    return None


def gates_for(man: Dict[str, Any], m: Dict[str, Any]) -> List[Dict[str, Any]]:
    g = man.get("gates") or {}
    out: List[Dict[str, Any]] = []
    for name, key, env, unit, lim in (
            ("reply time P95", "reply_p95_s", "MAX_REPLY_P95_S", "s", g.get("max_reply_p95_s")),
            ("talk-over rate", "talk_over_per_min", "MAX_TALK_OVER_PER_MIN", "s per minute",
             g.get("max_talk_over_per_min"))):
        limit = _limit(env, lim)
        if limit is None:
            continue
        val = m.get(key)
        if val is None:
            # nothing measured: a gate that cannot be read never reads as a pass
            out.append({"name": name, "passed": False, "limit": limit,
                        "limit_text": f"at most {limit:g} {unit}",
                        "detail": "no turn was measured in the pinned recordings"
                      + (f" ({len(m['skipped'])} skipped)" if m.get("skipped") else "")})
            continue
        out.append({"name": name, "passed": val <= limit, "limit": limit, "value": val,
                    "limit_text": f"at most {limit:g} {unit}",
                    "detail": f"{val:.2f} {unit} measured over {m['recordings']} recording(s)"
                      + (f"; {len(m['skipped'])} skipped" if m.get("skipped") else "")})
    return out


def report() -> int:
    url, pid, token = _base()
    out = _env("OUT", ".hotato/app-set")
    try:
        with open(os.path.join(out, "manifest.json"), encoding="utf-8") as fh:
            man = json.load(fh)
    except (OSError, ValueError):
        raise AppError("no fetched test set: the fetch step did not run or failed") from None
    replay = _env("REPLAY_AGENT")
    rows: List[Dict[str, Any]] = []
    for which in (EXPECTED, KNOWN):
        results = _verify(os.path.join(out, DIRS[which]), replay)
        for c in man.get("contracts", []):
            if c.get("set") != which:
                continue
            oc, detail = outcome(which, results.get(c["id"]))
            rows.append({"id": c["id"], "name": c.get("name"), "set": which, "outcome": oc,
                         "expect": c.get("expect"), "detail": detail})
    # Project limits cover every pinned recording, not just the regression set.
    metrics = measure([os.path.join(out, d) for d in DIRS.values()])
    gates = gates_for(man, metrics)
    red = [r for r in rows if r["outcome"] in ("fail", "error") and r["set"] == EXPECTED]
    broken = [g for g in gates if not g["passed"]]
    verdict = "fail" if (red or broken) else "pass"
    # the run goes back to the project; a failure to report never changes the verdict
    run_id = f"gh-{os.environ.get('GITHUB_RUN_ID', 'local')}-{os.environ.get('GITHUB_RUN_ATTEMPT', '1')}"
    body = {"run_id": run_id, "repo": os.environ.get("GITHUB_REPOSITORY", ""),
            "ref": os.environ.get("GITHUB_REF", ""), "sha": os.environ.get("GITHUB_SHA", ""),
            "results": rows, "skipped_recordings": metrics["skipped"],
            "gates": [{k: g[k] for k in ("name", "passed", "limit_text", "detail")} for g in gates]}
    posted = ""
    try:
        status, data = _call("POST", f"{url}/api/v1/projects/{pid}/testset/runs", token,
                             json.dumps(body).encode("utf-8"), limit=1 << 20)
        if status == 201:
            posted = url + json.loads(data).get("url", "")
        else:
            _annotation("warning", "hotato run not recorded", f"the app answered HTTP {status}")
    except AppError as exc:
        _annotation("warning", "hotato run not recorded", str(exc))
    _outputs({"verdict": verdict, "run-url": posted})
    lines = [f"### hotato test set: {verdict}", "",
             "| Contract | Set | Result |", "|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['id']} | {r['set']} | {r['outcome']}: {r['detail']} |")
    for g in gates:
        lines.append(f"| gate: {g['name']} | {g['limit_text']} | "
                     f"{'pass' if g['passed'] else 'FAIL'}: {g['detail']} |")
    for sk in metrics["skipped"]:
        lines.append(f"| not measured: {sk['recording']} | gates | skipped: {sk['reason']} |")
    if posted:
        lines += ["", f"Run recorded in the project: {posted}"]
    _summary("\n".join(lines))
    for r in red:
        _annotation("error", "Pinned moment turned red", f"{r['id']}: {r['detail']}")
    for g in broken:
        _annotation("error", "Gate failed", f"{g['name']} {g['limit_text']}: {g['detail']}")
    print(f"hotato app: {verdict} ({len(red)} pinned moment(s) red, {len(broken)} gate(s) breached, "
          f"{sum(1 for r in rows if r['outcome'] == 'known-failing')} known failure(s) unchanged)")
    return 1 if verdict == "fail" else 0


def main(argv: Optional[List[str]] = None) -> int:
    cmd = (argv if argv is not None else sys.argv[1:])[:1]
    try:
        if cmd == ["fetch"]:
            return fetch()
        if cmd == ["report"]:
            return report()
        raise AppError("usage: app_ci.py fetch|report")
    except AppError as exc:
        _annotation("error", "hotato app", str(exc))
        _summary(f"### hotato test set: could not run\n\n{exc}")
        return 2
    except subprocess.TimeoutExpired:
        # Its text holds the whole command, the agent's arguments included.
        _annotation("error", "hotato app", "hotato took too long and was stopped")
        return 2
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        _annotation("error", "hotato app", f"{type(exc).__name__}: {str(exc)[:200]}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
