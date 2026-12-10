"""scripts/outside_activity.py parsing and filtering, on canned JSON (no network)."""
import importlib.util
import os
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SINCE = datetime(2026, 12, 3, tzinfo=timezone.utc)


def _mod():
    spec = importlib.util.spec_from_file_location(
        "outside_activity", os.path.join(ROOT, "scripts", "outside_activity.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_stars_count_only_outside_accounts_in_window():
    m = _mod()
    stars = [
        {"starred_at": "2026-12-08T01:00:00Z", "user": {"login": "alice"}},
        {"starred_at": "2026-12-08T01:00:00Z", "user": {"login": "QuantumCF"}},
        {"starred_at": "2026-12-08T01:00:00Z", "user": {"login": "attenlabs"}},
        {"starred_at": "2026-11-01T01:00:00Z", "user": {"login": "bob"}},
    ]
    assert m.count_stars(stars, SINCE) == 1


def test_forks_and_issues_split_prs_and_skip_members():
    m = _mod()
    forks = [{"created_at": "2026-12-05T00:00:00Z", "owner": {"login": "carol"}},
             {"created_at": "2026-12-05T00:00:00Z", "owner": {"login": "attenlabs"}}]
    assert m.count_forks(forks, SINCE) == 1
    items = [
        {"created_at": "2026-12-06T00:00:00Z", "user": {"login": "dan"},
         "author_association": "NONE"},
        {"created_at": "2026-12-06T00:00:00Z", "user": {"login": "erin"},
         "author_association": "CONTRIBUTOR", "pull_request": {}},
        {"created_at": "2026-12-06T00:00:00Z", "user": {"login": "staff"},
         "author_association": "MEMBER"},
        {"created_at": "2026-12-06T00:00:00Z", "user": {"login": "dependabot[bot]"},
         "author_association": "NONE", "pull_request": {}},
        {"created_at": "2026-11-06T00:00:00Z", "user": {"login": "old"},
         "author_association": "NONE"},
    ]
    assert m.count_issues_and_prs(items, SINCE) == (1, 1)


def test_referrers_drop_our_own_pages_and_sort():
    m = _mod()
    rows = m.outside_referrers([
        {"referrer": "hotato.dev", "count": 90, "uniques": 40},
        {"referrer": "github.com/attenlabs", "count": 30, "uniques": 9},
        {"referrer": "news.ycombinator.com", "count": 12, "uniques": 8},
        {"referrer": "Google", "count": 20, "uniques": 15},
    ])
    assert [r["referrer"] for r in rows] == ["Google", "news.ycombinator.com"]


def test_code_search_keeps_distinct_repos_not_ours():
    m = _mod()
    items = [
        {"repository": {"full_name": "zed/bot", "owner": {"login": "zed"}}},
        {"repository": {"full_name": "zed/bot", "owner": {"login": "zed"}}},
        {"repository": {"full_name": "attenlabs/hotato", "owner": {"login": "attenlabs"}}},
        {"repository": {"full_name": "QuantumCF/x", "owner": {"login": "QuantumCF"}}},
    ]
    assert m.outside_search_hits(items) == ["zed/bot"]


def test_downloads_split_by_os_in_window():
    m = _mod()
    rows = [
        {"category": "Linux", "date": "2026-12-05", "downloads": 100},
        {"category": "Darwin", "date": "2026-12-05", "downloads": 7},
        {"category": "Darwin", "date": "2026-12-06", "downloads": 3},
        {"category": "Windows", "date": "2026-12-06", "downloads": 4},
        {"category": "null", "date": "2026-12-06", "downloads": 2},
        {"category": "Linux", "date": "2026-11-01", "downloads": 999},
    ]
    assert m.downloads_by_os(rows, SINCE) == {
        "Linux": 100, "macOS": 10, "Windows": 4, "other": 2}


def test_render_reports_macos_windows_and_ci_note():
    m = _mod()
    data = {"repo": "r/r", "days": 7, "since": "2026-12-03", "github": None,
            "pypi": {"hotato": {"Linux": 1, "macOS": 2, "Windows": 3, "other": 0},
                     "hotato-mcp": None}}
    out = m.render(data)
    assert "| PyPI hotato, macOS | 2 |" in out
    assert "| PyPI hotato, Windows | 3 |" in out
    assert "| PyPI hotato-mcp | n/a |" in out
    assert "CI also runs on macOS and Windows" in out
