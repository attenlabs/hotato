#!/usr/bin/env python3
"""Truth check: does the live product do what hotato.dev says it does?

Every other gate compares a page with something its own repository committed.
This one compares the LIVE site with the LIVE product, nightly, read-only:

  1. install   a fresh virtualenv, ``pip install hotato==<latest on PyPI>``;
               every ``hotato ...`` command the site prints is checked against
               the installed CLI (``hotato describe``: the subcommand exists,
               every flag and choice is real) and, when it needs nothing but
               the package (no input file the reader brings, no network
               credentials, no audio device), run in the order the page shows
               it, held to the documented exit codes (0, or 1 where the
               command's verdict is the point: ``prove``, ``contract verify``).
               What was parsed only, and what was skipped, is listed.
  2. claims    the site repository's own claims check (quantumCF/hotato-site
               tools/check_claims.py, ``--online``) against the live Atlas feed
               and the source of the release on PyPI (the ``v<latest>`` tag).
               The site repository is private: SKIP when no read access is
               configured (TRUTH_SITE_REPO_DIR, or HOTATO_SITE_TOKEN).
  3. crawl     every URL in the sitemaps answers 200, every internal link on
               those pages resolves, and the version the site shows (/VERSION,
               the pages' ``softwareVersion``) is PyPI's latest.
  4. deploy    the last finished run of the ``deploy`` workflow on main of the
               product repository succeeded (GitHub API, read-only).
  5. app       when app.hotato.dev resolves: ``/health`` answers ``{"ok": true}``
               and its TLS certificate has more than 14 days left. SKIP when the
               name does not resolve (the hosted app is not live yet).

Each check prints PASS / FAIL / SKIP with a one-line reason, then its details.
Exit 1 when any check FAILs, else 0. Stdlib only; writes nothing outside a
temporary directory (and ``--out`` / ``$GITHUB_STEP_SUMMARY`` when given).

    python3 scripts/truth_check.py [--only install,crawl] [--out truth.json]
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import datetime as dt
import html
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

SITE = os.environ.get("TRUTH_SITE_URL", "https://hotato.dev").rstrip("/")
APP = os.environ.get("TRUTH_APP_URL", "https://app.hotato.dev").rstrip("/")
REPO = os.environ.get("TRUTH_PRODUCT_REPO") or os.environ.get("GITHUB_REPOSITORY") or "attenlabs/hotato"
SITE_REPO = os.environ.get("TRUTH_SITE_REPO", "quantumCF/hotato-site")
DEPLOY_WORKFLOW = "deploy.yml"
UA = "hotato-truth-check/1 (+https://github.com/attenlabs/hotato)"
CERT_MIN_DAYS = 14
CMD_TIMEOUT_S = 300
CHECKS = ("install", "claims", "crawl", "deploy", "app")


class Result:
    def __init__(self, name, status, reason, details=()):
        self.name, self.status, self.reason, self.details = name, status, reason, list(details)

    def as_dict(self):
        return {"check": self.name, "status": self.status, "reason": self.reason,
                "details": self.details}


# ---- HTTP ------------------------------------------------------------------------

def fetch(url, method="GET", timeout=30, headers=None, attempts=2):
    """-> (status, body bytes); status 0 when the request did not complete."""
    h = {"User-Agent": UA}
    h.update(headers or {})
    for i in range(attempts):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method=method, headers=h),
                                        timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            if e.code < 500 or i == attempts - 1:
                return e.code, b""
        except (urllib.error.URLError, OSError, ValueError):
            if i == attempts - 1:
                return 0, b""
        time.sleep(2)
    return 0, b""


def pypi_latest():
    status, body = fetch("https://pypi.org/pypi/hotato/json")
    if status != 200:
        raise RuntimeError(f"PyPI answered {status}")
    return json.loads(body)["info"]["version"]


# ---- the site ----------------------------------------------------------------------

LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
CMD_RE = re.compile(r'<span class="c-cmd">(.*?)</span>', re.S)
TAG_RE = re.compile(r"<[^>]+>")
LINK_RE = re.compile(r'<(?:a|link)\b[^>]*?\shref="([^"]+)"|<(?:script|img|source)\b[^>]*?\ssrc="([^"]+)"', re.I)
SOFTWARE_VERSION_RE = re.compile(r'"softwareVersion"\s*:\s*"([^"]+)"')
PIN_RE = re.compile(r"hotato(?:\[[\w,]+\])?==(\d+\.\d+\.\d+)")


def sitemap_urls(site=SITE, get=fetch):
    """Every <loc> of every sitemap the index lists (or of /sitemap.xml alone)."""
    status, body = get(f"{site}/sitemap_index.xml")
    maps = LOC_RE.findall(body.decode("utf-8", "replace")) if status == 200 else []
    maps = maps or [f"{site}/sitemap.xml"]
    urls = []
    for m in maps:
        status, body = get(m)
        if status != 200:
            raise RuntimeError(f"sitemap {m} answered {status}")
        urls += [u for u in LOC_RE.findall(body.decode("utf-8", "replace")) if u not in urls]
    return urls


def page_commands(text):
    """The commands a page prints in its command spans, in page order, unescaped."""
    out = []
    for m in CMD_RE.finditer(text):
        cmd = html.unescape(TAG_RE.sub("", m.group(1))).strip()
        if cmd and cmd not in out:
            out.append(cmd)
    return out


def internal_links(page_url, text, site=SITE):
    """Absolute same-site URLs a page links (fragment and query dropped)."""
    host = urllib.parse.urlparse(site).netloc
    out = set()
    for m in LINK_RE.finditer(text):
        raw = html.unescape(m.group(1) or m.group(2) or "").strip()
        if not raw or raw.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            continue
        url = urllib.parse.urljoin(page_url, raw)
        p = urllib.parse.urlparse(url)
        # /cdn-cgi/ is the CDN's own (e-mail obfuscation and the like), not a page of the site
        if p.scheme in ("http", "https") and p.netloc == host and not p.path.startswith("/cdn-cgi/"):
            out.add(urllib.parse.urlunparse((p.scheme, p.netloc, p.path or "/", "", "", "")))
    return out


# ---- commands ----------------------------------------------------------------------

OUTPUT_FLAGS = {"--out", "-o", "--output", "--junit", "--dump-frames", "--step-summary"}
# Subcommands that reach a voice stack, a server or an account: never run here.
NETWORK = {"capture", "pull", "ingest", "monitor", "connect", "serve", "console", "setup", "sweep",
           "up", "login", "push", "sync", "health", "plan", "drive"}
AUDIO_DEVICE = {"listen", "mic", "record"}
# Commands whose exit 1 is their documented verdict (a failure that reproduces), not an error.
VERDICT = ("check", "prove", "run", "contract verify", "test run", "assert run",
           "conversation verify", "doctor", "trust", "scan", "simulate", "investigate", "autopsy")
PLACEHOLDER_RE = re.compile(r"^<.*>$|^[A-Z][A-Z_]{2,}$|\.\.\.|^your[/_-]|/your[/_-]")
# A run that stopped on an input the reader brings (a folder, a file, a stored id from an
# earlier step): the CLI accepted the command, the example just needs its own inputs.
MISSING_INPUT_RE = re.compile(r"not a directory|no such file|does not exist|no stored envelope", re.I)
# A flag's value counts as an input only when it is plainly a file (a known extension), a
# folder (a trailing slash) or a placeholder, so `--target a/b` or `--format JSON` is still run.
FLAG_PLACEHOLDER_RE = re.compile(r"^<.*>$|\.\.\.|^your[/_-]|/your[/_-]")
FLAG_PATHISH_RE = re.compile(r"/$|\.(wav|json|jsonl|yaml|yml|csv|sqlite3|txt)(#\d+)?$")
PATHISH_RE = re.compile(r"/|\.(wav|json|jsonl|yaml|yml|html|md|xml|csv|sqlite3|txt)(#\d+)?$")


def normalize(cmd):
    """A printed command -> the argv-style string to check, or None when it is not a
    hotato invocation. Joins backslash continuations, drops a prompt and a comment, and
    reads `uvx [--from SPEC] hotato ...` as `hotato ...`."""
    cmd = re.sub(r"\s*\\\s*\n\s*", " ", cmd).strip()
    cmd = re.sub(r"^\$\s+", "", cmd)
    cmd = re.sub(r"\s+#.*$", "", cmd)
    cmd = re.sub(r"\s*\\$", "", cmd).strip()
    cmd = re.sub(r"^uvx\s+(--from\s+(\"[^\"]+\"|'[^']+'|\S+)\s+)?(?=hotato\b)", "", cmd)
    if not cmd.startswith("hotato ") or cmd.startswith("hotato-"):
        return None
    return cmd


def command_index(manifest):
    """`hotato describe --format json` -> {"contract verify": {"--junit": [choices], ...}}."""
    out = {}

    def walk(items):
        for s in items:
            yield s
            yield from walk(s.get("subcommands") or [])
    for s in walk(manifest.get("subcommands") or []):
        out[s["name"]] = {a["name"]: list(a.get("choices") or []) for a in s.get("args") or []}
    return out


def resolve(tokens, index):
    """Longest leading run of tokens that names a subcommand -> (name, rest) or (None, tokens)."""
    words = []
    for t in tokens:
        if t.startswith("-"):
            break
        words.append(t)
    if not words and tokens and all(t in ("--version", "--help", "-h", "-V") for t in tokens):
        return "", tokens  # `hotato --version`: the top-level parser
    for n in range(len(words), 0, -1):
        name = " ".join(words[:n])
        if name in index:
            return name, tokens[n:]
    return None, tokens


def parse_problems(name, rest, index):
    """Flags and choices argparse would reject, judged from the manifest."""
    args = index.get(name, {})
    problems = []
    for i, t in enumerate(rest):
        if not t.startswith("--") or t == "--":
            continue
        flag, _, inline = t.partition("=")
        if flag in ("--help", "--version") or not name:
            continue
        if flag not in args:
            problems.append(f"no flag {flag}")
            continue
        value = inline or (rest[i + 1] if i + 1 < len(rest) and not rest[i + 1].startswith("-") else "")
        if args[flag] and value and value not in args[flag]:
            problems.append(f"{flag} {value}: not one of {', '.join(args[flag])}")
    return problems


def classify(name, rest, workdir):
    """-> ("run", None) or (kind, why) with kind "skip" (network, credentials, audio device,
    shell) or "parse" (needs an input the reader brings)."""
    words = name.split() or [""]
    if words[0] in AUDIO_DEVICE and words[-1] != "verify":
        return "skip", "needs an audio device"
    if set(words) & NETWORK:
        return "skip", "needs network credentials or a voice stack"
    if any("://" in t for t in rest):
        return "skip", "talks to a URL"
    prev = ""
    for t in rest:
        if prev in OUTPUT_FLAGS and not safe_relative(t):
            return "skip", f"writes outside its working directory ({t})"
        if prev not in OUTPUT_FLAGS and not t.startswith("-"):
            positional = not prev.startswith("-")
            if (PLACEHOLDER_RE.search(t) if positional else FLAG_PLACEHOLDER_RE.search(t)):
                return "parse", f"placeholder {t}"
            path = t.split("#")[0]
            pathish = PATHISH_RE.search(t) if positional else FLAG_PATHISH_RE.search(t)
            if pathish and not os.path.exists(os.path.join(workdir, path)):
                return "parse", f"needs {path}"
        prev = t.partition("=")[0] if t.startswith("-") else ""
    return "run", None


def safe_relative(path):
    """A path a command may write: relative, and never above its working directory."""
    return bool(path) and not os.path.isabs(path) and not path.startswith("~") and \
        ".." not in re.split(r"[\\/]", path)


def expected_exits(name):
    # prove is fail-closed: 0 pass, 1 fail, 2 could not tell (inconclusive or refused, for example
    # a contracts folder the run does not have), documented in docs/CLI.md.
    if name == "prove":
        return {0, 1, 2}
    return {0, 1} if any(name == v or name.startswith(v + " ") for v in VERDICT) else {0}


def split_redirect(cmd):
    """`hotato ... > out.json` -> ("hotato ...", "out.json"); other shell syntax -> (None, why)."""
    if re.search(r"\|\||&&|[|;`]|\$\(", cmd):
        return None, "a shell pipeline"
    if re.search(r"[0-9]?>&|\s<\s|\s&$|\$\w|\$\{|(^|\s)~", cmd):
        return None, "shell syntax (a variable, ~, & or an input redirect)"
    if re.search(r"\s>", cmd):  # `> file`; a `<id>` placeholder is not a redirect
        left, _, right = re.split(r"\s(>)", cmd, maxsplit=1)
        right = right.strip()
        if not right or ">" in right or " " in right or not safe_relative(right):
            return None, "a shell redirect"
        return left.strip(), right
    return cmd, None


def clean_env(venv_bin=None, home=None):
    """The environment for the package and the commands a page prints: no tokens, no
    credentials, only what a fresh shell needs."""
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")
           if k in os.environ}
    env.update(BROWSER="true", NO_COLOR="1", PYTHONUNBUFFERED="1", CI="1",
               HOME=home or tempfile.gettempdir())
    if venv_bin:
        env["PATH"] = venv_bin + os.pathsep + env.get("PATH", "")
    return env


def check_commands(commands, venv_bin, index, workroot):
    """commands: [(page, printed)] in crawl order -> (failures, lines)."""
    hotato = os.path.join(venv_bin, "hotato")
    env = clean_env(venv_bin, workroot)
    fails, ran, parsed, skipped, seen = [], [], [], [], set()
    for page, printed in commands:
        cmd = normalize(printed)
        if cmd is None or cmd in seen:
            continue
        seen.add(cmd)
        where = urllib.parse.urlparse(page).path or "/"
        line, out_file = split_redirect(cmd)
        if line is None:
            skipped.append(f"{where}: `{cmd}` ({out_file})")
            continue
        try:
            tokens = shlex.split(line)[1:]
        except ValueError as e:
            fails.append(f"{where}: `{cmd}`: does not parse as a shell line ({e})")
            continue
        name, rest = resolve(tokens, index)
        if name is None:
            fails.append(f"{where}: `{cmd}`: `hotato {' '.join(tokens[:2])}` is not a command of "
                         f"the released CLI")
            continue
        problems = parse_problems(name, rest, index)
        if problems:
            fails.append(f"{where}: `{cmd}`: {'; '.join(problems)}")
            continue
        workdir = os.path.join(workroot, re.sub(r"[^\w]+", "_", where).strip("_") or "home")
        os.makedirs(workdir, exist_ok=True)
        kind, why = classify(name, rest, workdir)
        if kind == "skip":
            skipped.append(f"{where}: `{cmd}` ({why})")
            continue
        if kind == "parse":
            parsed.append(f"{where}: `{cmd}` ({why})")
            continue
        t0 = time.monotonic()
        try:
            cp = subprocess.run([hotato, *tokens], cwd=workdir, env=env, capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=CMD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            fails.append(f"{where}: `{cmd}`: still running after {CMD_TIMEOUT_S} s")
            continue
        if out_file:
            with open(os.path.join(workdir, out_file), "wb") as fh:
                fh.write(cp.stdout)
        want = expected_exits(name)
        tail = (cp.stderr or cp.stdout).decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        crashed = b"Traceback (most recent call last)" in cp.stderr
        if crashed:
            fails.append(f"{where}: `{cmd}`: crashed (exit {cp.returncode}): {tail[0][:200]}")
        elif cp.returncode == 2 and MISSING_INPUT_RE.search(tail[0]) and \
                any(tok.split("#")[0] in tail[0] for tok in rest if not tok.startswith("-")):
            parsed.append(f"{where}: `{cmd}` (ran; stopped on a missing input: {tail[0][:120]})")
        elif cp.returncode not in want:
            fails.append(f"{where}: `{cmd}`: exit {cp.returncode}, documented "
                         f"{'/'.join(map(str, sorted(want)))}: {tail[0][:200]}")
        else:
            ran.append(f"{where}: `{cmd}` exit {cp.returncode} ({time.monotonic() - t0:.1f} s)")
    lines = ([f"ran: {r}" for r in ran] + [f"parsed only: {p}" for p in parsed]
             + [f"skipped: {s}" for s in skipped])
    return fails, lines, (len(ran), len(parsed), len(skipped))


# ---- checks ------------------------------------------------------------------------

class Crawl:
    """The live site, fetched once and shared by the install and crawl checks."""

    def __init__(self, site=SITE, get=fetch, workers=8):
        self.site, self.get, self.workers = site, get, workers
        self.urls, self.pages, self.status, self.error = [], {}, {}, None
        try:
            self.urls = sitemap_urls(site, get)
        except (RuntimeError, OSError) as e:
            self.error = str(e)
            return
        with cf.ThreadPoolExecutor(workers) as ex:
            for url, (status, body) in zip(self.urls, ex.map(get, self.urls)):
                self.status[url] = status
                if status == 200:
                    self.pages[url] = body.decode("utf-8", "replace")

    def commands(self):
        """[(page, printed command)] from the product pages (the Atlas prints none it owns)."""
        out = []
        for url in self.urls:
            if "/atlas/" not in url and url in self.pages:
                out += [(url, c) for c in page_commands(self.pages[url])]
        return out


def check_install(crawl, latest, keep):
    if crawl.error:
        return Result("install", "FAIL", f"cannot list the site's pages: {crawl.error}"), None
    venv = os.path.join(keep, "venv")
    try:
        subprocess.run([sys.executable, "-m", "venv", venv], check=True, capture_output=True, timeout=300, env=clean_env(home=keep))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        return Result("install", "FAIL", f"cannot create a virtualenv: {e}"), None
    vbin = os.path.join(venv, "Scripts" if os.name == "nt" else "bin")
    pip = subprocess.run([os.path.join(vbin, "python"), "-m", "pip", "install", "-q",
                          "--disable-pip-version-check", f"hotato=={latest}"],
                         capture_output=True, text=True, timeout=900, env=clean_env(vbin, keep))
    if pip.returncode:
        return Result("install", "FAIL", f"pip install hotato=={latest} exited {pip.returncode}: "
                      f"{(pip.stderr or pip.stdout).strip()[-300:]}"), None
    ver = subprocess.run([os.path.join(vbin, "hotato"), "--version"], capture_output=True, text=True,
                         timeout=120, env=clean_env(vbin, keep))
    shown = (ver.stdout + ver.stderr).strip()
    if ver.returncode or latest not in shown:
        return Result("install", "FAIL", f"`hotato --version` after installing {latest} said "
                      f"{shown[:120]!r} (exit {ver.returncode})"), vbin
    d = subprocess.run([os.path.join(vbin, "hotato"), "describe", "--format", "json"],
                       capture_output=True, text=True, timeout=180, env=clean_env(vbin, keep))
    try:
        index = command_index(json.loads(d.stdout))
    except ValueError:
        return Result("install", "FAIL", f"`hotato describe --format json` exited {d.returncode} "
                      "without a manifest"), vbin
    commands = crawl.commands()
    fails, lines, (n_run, n_parse, n_skip) = check_commands(commands, vbin, index,
                                                            os.path.join(keep, "work"))
    summary = (f"hotato {latest} installed clean; {n_run} site commands ran, {n_parse} parsed "
               f"only (need the reader's own inputs), {n_skip} skipped (network, audio device, "
               f"shell)")
    if fails:
        return Result("install", "FAIL", f"{len(fails)} site commands fail; {summary}",
                      fails + lines), vbin
    return Result("install", "PASS", summary, lines), vbin


def check_crawl(crawl, latest):
    if crawl.error:
        return Result("crawl", "FAIL", f"cannot read the sitemaps: {crawl.error}")
    problems, notes = [], []
    bad = [f"{u} answered {s}" for u, s in crawl.status.items() if s != 200]
    problems += bad
    linked = {}
    for url, text in crawl.pages.items():
        for link in internal_links(url, text, crawl.site):
            linked.setdefault(link, url)
    todo = sorted(u for u in linked if u not in crawl.status)
    with cf.ThreadPoolExecutor(crawl.workers) as ex:
        for link, (status, _) in zip(todo, ex.map(crawl.get, todo)):
            if status != 200:
                problems.append(f"{link} (linked from {urllib.parse.urlparse(linked[link]).path}) "
                                f"answered {status}")
    status, body = crawl.get(f"{crawl.site}/VERSION")
    shown = body.decode("utf-8", "replace").strip() if status == 200 else f"(HTTP {status})"
    if shown != latest:
        problems.append(f"/VERSION says {shown}; PyPI's latest is {latest}")
    stale = {}
    for url, text in crawl.pages.items():
        path = urllib.parse.urlparse(url).path
        for v in set(SOFTWARE_VERSION_RE.findall(text)):
            if v != latest:
                problems.append(f"{path}: softwareVersion {v}; PyPI's latest is {latest}")
        for v in set(PIN_RE.findall(text)):
            if v != latest:
                stale.setdefault(v, []).append(path)
    notes += [f"note: pins hotato=={v} (not the latest {latest}) on {', '.join(sorted(p))}"
              for v, p in sorted(stale.items())]
    summary = (f"{len(crawl.urls)} sitemap URLs, {len(todo)} more internal links; the site shows "
               f"{shown}, PyPI {latest}")
    if problems:
        return Result("crawl", "FAIL", f"{len(problems)} problems; {summary}", problems + notes)
    return Result("crawl", "PASS", summary, notes)


def _git_env(token=None):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tempfile.gettempdir(),
           "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {basic}")
    return env


def _clone(src, dest, ref=None, token=None):
    args = ["git", "clone", "-q", "--depth", "1"] + (["--branch", ref] if ref else []) + [src, dest]
    cp = subprocess.run(args, env=_git_env(token), capture_output=True, text=True, timeout=600)
    return cp.returncode == 0, cp.stderr.strip()[-200:]


def check_claims(latest, keep, python=None):
    local = os.environ.get("TRUTH_SITE_REPO_DIR", "")
    token = os.environ.get("HOTATO_SITE_TOKEN", "")
    site_dir = os.path.join(keep, "site")
    if local:
        ok, err = _clone("file://" + os.path.abspath(os.path.expanduser(local)), site_dir,
                         ref=os.environ.get("TRUTH_SITE_REF", "main"))
        source = f"local clone {local}"
    elif token:
        ok, err = _clone(f"https://github.com/{SITE_REPO}.git", site_dir, token=token)
        source = SITE_REPO
    else:
        return Result("claims", "SKIP", f"no read access to the private {SITE_REPO} (set the "
                      "HOTATO_SITE_TOKEN secret, or TRUTH_SITE_REPO_DIR locally)")
    if not ok:
        return Result("claims", "FAIL", f"cannot clone {source}: {err}")
    script = os.path.join(site_dir, "tools", "check_claims.py")
    if not os.path.isfile(script):
        return Result("claims", "FAIL", f"{source} has no tools/check_claims.py")
    status, feed = fetch(f"{SITE}/atlas/feed.json", headers={"Cache-Control": "no-cache"})
    if status != 200:
        return Result("claims", "FAIL", f"the live Atlas feed answered {status}")
    with open(os.path.join(site_dir, "atlas", "feed.json"), "wb") as fh:
        fh.write(feed)  # the live Atlas build, not the copy the site repository committed
    pkg = os.path.join(keep, "pkg")
    ok, err = _clone(f"https://github.com/{REPO}.git", pkg, ref=f"v{latest}")
    if not ok:
        return Result("claims", "FAIL", f"the release on PyPI ({latest}) has no tag v{latest} in "
                      f"{REPO}: {err}")
    cp = subprocess.run([python or sys.executable, script, "--pkg", pkg, "--online"], cwd=site_dir,
                        capture_output=True, text=True, timeout=1200,
                        env=clean_env(os.path.dirname(python) if python else None, keep))
    out = (cp.stdout + cp.stderr).strip().splitlines()
    last = next((ln for ln in reversed(out) if ln.startswith("check-claims: P") or
                 ln.startswith("check-claims: F")), out[-1] if out else "")
    detail = [ln for ln in out if ln != last][:40]
    head = f"site {source} main with the live Atlas feed, package v{latest}: "
    if cp.returncode:
        return Result("claims", "FAIL", head + last.replace("check-claims: ", "")[:400], detail)
    return Result("claims", "PASS", head + last.replace("check-claims: ", "")[:400], detail)


def github_get(path):
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    status, body = fetch(f"https://api.github.com{path}", headers=headers)
    if status != 200 and not token and shutil.which("gh"):
        cp = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60)
        if cp.returncode == 0:
            return 200, cp.stdout.encode()
    return status, body


def check_deploy():
    status, body = github_get(f"/repos/{REPO}/actions/workflows/{DEPLOY_WORKFLOW}/runs"
                              "?branch=main&per_page=20")
    if status != 200:
        return Result("deploy", "FAIL", f"GitHub API answered {status} for the deploy runs of {REPO}")
    try:
        runs = json.loads(body).get("workflow_runs", [])
    except ValueError:
        return Result("deploy", "FAIL", "GitHub API answered with something that is not JSON")
    # A run cancelled by the workflow's concurrency group was replaced by a newer one: not a verdict.
    runs = [r for r in runs if r.get("status") == "completed" and r.get("conclusion") not in ("cancelled", "skipped")]
    if not runs:
        return Result("deploy", "FAIL", f"no finished deploy run on main of {REPO}")
    r = runs[0]
    line = (f"run {r['id']} ({r.get('event')}, {r.get('created_at')}, {r['head_sha'][:12]}): "
            f"{r.get('conclusion')}")
    if r.get("conclusion") != "success":
        return Result("deploy", "FAIL", f"the last deploy on main did not succeed: {line}",
                      [r.get("html_url", "")])
    return Result("deploy", "PASS", f"the last deploy on main succeeded: {line}")


def cert_days_left(host, port=443, timeout=20, at=None):
    ctx = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls:
            cert = tls.getpeercert()
    end = dt.datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), dt.timezone.utc)
    return (end - (at or dt.datetime.now(dt.timezone.utc))).total_seconds() / 86400


def check_app(app=APP):
    host = urllib.parse.urlparse(app).hostname
    try:
        socket.getaddrinfo(host, 443)
    except (socket.gaierror, UnicodeError):
        return Result("app", "SKIP", f"{host} does not resolve (the hosted app is not live)")
    problems = []
    status, body = fetch(f"{app}/health")
    try:
        ok = status == 200 and json.loads(body).get("ok") is True
    except (ValueError, AttributeError):
        ok = False
    if not ok:
        problems.append(f"/health answered {status} {body[:80]!r}")
    try:
        days = cert_days_left(host)
        if days <= CERT_MIN_DAYS:
            problems.append(f"the TLS certificate expires in {days:.1f} days (limit {CERT_MIN_DAYS})")
    except (OSError, ssl.SSLError, KeyError, ValueError) as e:
        days = None
        problems.append(f"TLS: {type(e).__name__}: {e}")
    if problems:
        return Result("app", "FAIL", "; ".join(problems))
    return Result("app", "PASS", f"{host}/health ok; certificate valid {days:.0f} more days")


# ---- main --------------------------------------------------------------------------

def run(only=CHECKS, keep=None):
    results = []
    own_tmp = keep is None
    keep = keep or tempfile.mkdtemp(prefix="truth-check-")
    try:
        try:
            latest = pypi_latest()
        except (RuntimeError, ValueError, KeyError) as e:
            latest = None
            results.append(Result("pypi", "FAIL", f"cannot read the latest release: {e}"))
        def guarded(name, fn):
            """One check's crash is that check's FAIL; the others still run and report."""
            try:
                return fn()
            except Exception as e:  # noqa: BLE001 - reported, never swallowed
                return Result(name, "FAIL", f"the check itself crashed: {type(e).__name__}: {e}"[:400])

        crawl = guarded("crawl", Crawl) if latest and ({"install", "crawl"} & set(only)) else None
        if isinstance(crawl, Result):
            results.append(crawl)
            crawl = None
        venv_bin = None
        if "install" in only and latest and crawl:
            out = guarded("install", lambda: check_install(crawl, latest, keep))
            r, venv_bin = (out, None) if isinstance(out, Result) else out
            results.append(r)
        if "claims" in only and latest:
            py = os.path.join(venv_bin, "python") if venv_bin else None
            results.append(guarded("claims", lambda: check_claims(latest, keep, py)))
        if "crawl" in only and latest and crawl:
            results.append(guarded("crawl", lambda: check_crawl(crawl, latest)))
        if "deploy" in only:
            results.append(guarded("deploy", check_deploy))
        if "app" in only:
            results.append(guarded("app", check_app))
    finally:
        if own_tmp:
            shutil.rmtree(keep, ignore_errors=True)
    return results


def report(results, stream=sys.stdout):
    for r in results:
        print(f"{r.status:4} {r.name}: {r.reason}", file=stream)
        for d in r.details:
            print(f"       {d}", file=stream)


def step_summary(results, path):
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("## Truth check\n\n| check | result | reason |\n|---|---|---|\n")
        for r in results:
            fh.write(f"| {r.name} | {r.status} | {r.reason.replace('|', '/')} |\n")
        for r in results:
            if r.status == "FAIL" and r.details:
                fh.write(f"\n### {r.name}\n\n" + "\n".join(f"- {d}" for d in r.details[:60]) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--only", default=",".join(CHECKS),
                    help=f"comma list of checks to run (default all: {','.join(CHECKS)})")
    ap.add_argument("--out", help="also write the results as JSON here")
    args = ap.parse_args(argv)
    only = tuple(c.strip() for c in args.only.split(",") if c.strip())
    unknown = set(only) - set(CHECKS)
    if unknown:
        ap.error(f"unknown checks: {', '.join(sorted(unknown))}")
    results = run(only)
    report(results)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump([r.as_dict() for r in results], fh, indent=2)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        step_summary(results, os.environ["GITHUB_STEP_SUMMARY"])
    return 1 if any(r.status == "FAIL" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
