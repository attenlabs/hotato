#!/usr/bin/env python3
"""Weekly count of attention from people outside the project.

Prints one Markdown table (or JSON with --json) with:

  stars, forks, issues, PRs   opened in the window by accounts that are not in
                              the attenlabs org and not in MAINTAINERS below
  referrers                   GitHub traffic referrers (last 14 days, the most
                              GitHub keeps), minus hotato.dev and the org's own pages
  code-search hits            repos not ours that contain the README badge text
                              or the PR-comment marker (GitHub code search)
  PyPI downloads              hotato and hotato-mcp, split by operating system
                              (pypistats.org, mirrors excluded)

Read-only: only GET requests, through the `gh` CLI when it is installed and
logged in (stars, forks, issues, traffic, code search) and plain HTTPS GET for
pypistats. Without `gh` the GitHub rows say "n/a (needs the gh CLI)". Stdlib only.

macOS and Windows downloads are reported on their own lines. Our CI also runs
on macOS and Windows, so part of those counts is ours; read them as an upper
bound on outside use.

Usage:
    python3 scripts/outside_activity.py
    python3 scripts/outside_activity.py --days 7 --json
    python3 scripts/outside_activity.py --repo attenlabs/hotato
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

REPO = "attenlabs/hotato"
ORG = "attenlabs"
# GitHub logins of the people who work on the project (lower case). Add a login
# here when someone joins; accounts in the org are excluded without being listed.
MAINTAINERS = frozenset({"quantumcf", "dependabot[bot]", "github-actions[bot]"})
# Referrers that are our own pages.
OWN_REFERRERS = ("hotato.dev", "github.com/attenlabs")
# Text other repos carry when they adopt hotato: the README badge alt text and
# the hidden first line of the PR comment.
SEARCH_TERMS = ('"voice tested with hotato"', '"hotato-pr-comment"')
PACKAGES = ("hotato", "hotato-mcp")
OS_ROWS = (("Linux", "Linux"), ("Darwin", "macOS"), ("Windows", "Windows"))
UA = "hotato-outside-activity/1"


def parse_time(text):
    """Parse a GitHub ISO time such as 2026-12-01T10:00:00Z into aware UTC."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def is_outside(login, association=None):
    """True when the account is not ours: not in the org, not a maintainer."""
    if not login:
        return False
    low = login.lower()
    if low in MAINTAINERS or low == ORG:
        return False
    return association not in ("OWNER", "MEMBER")


def in_window(text, since):
    return bool(text) and parse_time(text) >= since


def count_stars(stargazers, since):
    """Stars in the window from outside users. Items: {starred_at, user:{login}}."""
    return sum(1 for s in stargazers
               if in_window(s.get("starred_at"), since)
               and is_outside((s.get("user") or {}).get("login")))


def count_forks(forks, since):
    return sum(1 for f in forks
               if in_window(f.get("created_at"), since)
               and is_outside((f.get("owner") or {}).get("login")))


def count_issues_and_prs(items, since):
    """Split the issues list (it holds PRs too) into (issues, prs) opened in the
    window by outside accounts."""
    issues = prs = 0
    for it in items:
        if not in_window(it.get("created_at"), since):
            continue
        if not is_outside((it.get("user") or {}).get("login"),
                          it.get("author_association")):
            continue
        if it.get("pull_request") is not None:
            prs += 1
        else:
            issues += 1
    return issues, prs


def outside_referrers(referrers):
    """Referrer rows minus our own pages. Items: {referrer, count, uniques}."""
    rows = []
    for r in referrers:
        name = (r.get("referrer") or "").lower()
        if any(own in name for own in OWN_REFERRERS):
            continue
        rows.append({"referrer": r.get("referrer"), "count": r.get("count", 0),
                     "uniques": r.get("uniques", 0)})
    return sorted(rows, key=lambda r: (-r["count"], r["referrer"] or ""))


def outside_search_hits(items):
    """Distinct repos not ours among code-search items. Returns sorted names."""
    repos = set()
    for it in items:
        repo = it.get("repository") or {}
        full = repo.get("full_name") or ""
        owner = (repo.get("owner") or {}).get("login") or full.split("/")[0]
        if full and is_outside(owner):
            repos.add(full)
    return sorted(repos)


def downloads_by_os(rows, since):
    """Sum pypistats 'system' rows ({category, date, downloads}) from the window
    start, per operating system. Other categories land in 'other'."""
    names = dict(OS_ROWS)
    out = {label: 0 for _, label in OS_ROWS}
    out["other"] = 0
    for r in rows:
        if r.get("date", "") < since.date().isoformat():
            continue
        out[names.get(r.get("category"), "other")] += int(r.get("downloads", 0))
    return out


def _api(path, accept=None):
    """GET one GitHub path through the gh CLI; parsed JSON or None."""
    cmd = ["gh", "api", "--method", "GET"]
    if accept:
        cmd += ["-H", f"Accept: {accept}"]
    cmd.append(path)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    try:
        return json.loads(res.stdout)
    except ValueError:
        return None


def _api_pages(path, accept=None, pages=5):
    out = []
    sep = "&" if "?" in path else "?"
    for n in range(1, pages + 1):
        data = _api(f"{path}{sep}per_page=100&page={n}", accept)
        if not isinstance(data, list):
            return out if n > 1 else None
        out.extend(data)
        if len(data) < 100:
            break
    return out


def _http_json(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def collect(repo, days, now=None):
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    data = {"repo": repo, "days": days, "since": since.date().isoformat(),
            "github": None, "pypi": {}}
    if shutil.which("gh") is not None:
        g = {}
        stars = _api_pages(f"repos/{repo}/stargazers",
                           "application/vnd.github.star+json", pages=10)
        g["stars"] = None if stars is None else count_stars(stars, since)
        forks = _api_pages(f"repos/{repo}/forks?sort=newest")
        g["forks"] = None if forks is None else count_forks(forks, since)
        stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        items = _api_pages(f"repos/{repo}/issues?state=all&sort=created"
                           f"&direction=desc&since={stamp}")
        if items is None:
            g["issues"] = g["prs"] = None
        else:
            g["issues"], g["prs"] = count_issues_and_prs(items, since)
        ref = _api(f"repos/{repo}/traffic/popular/referrers")
        g["referrers"] = outside_referrers(ref) if isinstance(ref, list) else None
        hits = {}
        for term in SEARCH_TERMS:
            res = _api("search/code?q=" + urllib.parse.quote(term) + "&per_page=100")
            hits[term.strip('"')] = (outside_search_hits(res.get("items", []))
                                     if isinstance(res, dict) else None)
        g["code_search"] = hits
        data["github"] = g
    for pkg in PACKAGES:
        res = _http_json(f"https://pypistats.org/api/packages/{pkg}/system?mirrors=false")
        rows = res.get("data") if isinstance(res, dict) else None
        data["pypi"][pkg] = None if rows is None else downloads_by_os(rows, since)
    return data


def _cell(v):
    return "n/a" if v is None else str(v)


def render(data):
    """Markdown report from collect()'s dict."""
    lines = [f"# Outside activity, {data['days']} days since {data['since']}", "",
             f"Accounts outside the {ORG} org and the maintainers list. "
             f"Repo: {data['repo']}.", "",
             "| Signal | Count |", "|---|---|"]
    g = data["github"]
    if g is None:
        lines.append("| GitHub signals | n/a (needs the gh CLI, logged in) |")
    else:
        for key, label in (("stars", "Stars"), ("forks", "Forks"),
                           ("issues", "Issues opened"), ("prs", "PRs opened")):
            lines.append(f"| {label} | {_cell(g.get(key))} |")
        ref = g.get("referrers")
        if ref is None:
            lines.append("| Referrers, last 14 days | n/a (needs gh logged in with push access) |")
        elif not ref:
            lines.append("| Referrers, last 14 days | 0 |")
        else:
            for r in ref:
                lines.append(f"| Referrer {r['referrer']}, last 14 days | "
                             f"{r['count']} views, {r['uniques']} unique |")
        for term, repos in (g.get("code_search") or {}).items():
            if repos is None:
                lines.append(f"| Code search `{term}` | n/a |")
            else:
                names = ", ".join(repos[:5]) + (" ..." if len(repos) > 5 else "")
                lines.append(f"| Code search `{term}`, repos not ours | "
                             f"{len(repos)}{(': ' + names) if repos else ''} |")
    for pkg, by_os in data["pypi"].items():
        if by_os is None:
            lines.append(f"| PyPI {pkg} | n/a |")
            continue
        for _, label in OS_ROWS:
            lines.append(f"| PyPI {pkg}, {label} | {by_os[label]} |")
        if by_os["other"]:
            lines.append(f"| PyPI {pkg}, other | {by_os['other']} |")
    lines += ["", "Our CI also runs on macOS and Windows, so those download counts "
              "include our own runs. Downloads are summed per day over whole days "
              "(pypistats keeps about 180 days)."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Weekly outside-only activity counts.")
    ap.add_argument("--days", type=int, default=7, help="window in days (default 7)")
    ap.add_argument("--repo", default=REPO, help=f"owner/name (default {REPO})")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = ap.parse_args(argv)
    data = collect(args.repo, args.days)
    sys.stdout.write(json.dumps(data, indent=2) + "\n" if args.json else render(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
