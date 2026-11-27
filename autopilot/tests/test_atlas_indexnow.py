"""IndexNow submission after the hourly Atlas deploy (HTTP mocked)."""
import json
import urllib.error

import pytest

import atlas_job as job
import atlas_site as site

OLD = ('<urlset><url><loc>https://hotato.dev/atlas/a/</loc><lastmod>2026-11-01</lastmod></url>'
       '<url><loc>https://hotato.dev/atlas/b/</loc><lastmod>2026-11-01</lastmod></url></urlset>')
NEW = ('<urlset><url><loc>https://hotato.dev/atlas/a/</loc><lastmod>2026-11-01</lastmod></url>'
       '<url><loc>https://hotato.dev/atlas/b/</loc><lastmod>2026-11-27</lastmod></url>'
       '<url><loc>https://hotato.dev/atlas/c/</loc><lastmod>2026-11-27</lastmod></url></urlset>')


def test_changed_urls_are_new_or_moved_plus_the_index():
    urls = site.changed_urls(OLD, NEW, index_url="https://hotato.dev/atlas/")
    assert urls == ["https://hotato.dev/atlas/", "https://hotato.dev/atlas/b/", "https://hotato.dev/atlas/c/"]


def test_no_old_sitemap_means_everything_changed():
    assert len(site.changed_urls(None, NEW)) == 3


def test_flag_default_on_only_with_a_key():
    assert site.indexnow_enabled("k", "") is True
    assert site.indexnow_enabled(None, "") is False
    assert site.indexnow_enabled("k", "0") is False
    assert site.indexnow_enabled(None, "1") is False


def test_submit_posts_host_key_and_urls():
    seen = {}

    def post(url, method, data, headers, timeout):
        seen.update(url=url, method=method, body=json.loads(data))
        return 200, b""

    res = site.indexnow_submit(["https://hotato.dev/atlas/b/"], "abc123", "https://hotato.dev", post=post)
    assert res == {"submitted": 1, "status": 200}
    assert seen["url"] == "https://api.indexnow.org/indexnow" and seen["method"] == "POST"
    assert seen["body"] == {"host": "hotato.dev", "key": "abc123", "keyLocation": "https://hotato.dev/abc123.txt",
                            "urlList": ["https://hotato.dev/atlas/b/"]}


def test_submit_errors_become_site_errors():
    def boom(*a, **k):
        raise urllib.error.HTTPError("u", 429, "slow", {}, None)
    with pytest.raises(site.SiteError):
        site.indexnow_submit(["u"], "k", "https://hotato.dev", post=boom)


def test_job_step_alerts_but_never_raises(tmp_path, monkeypatch, capsys):
    (tmp_path / "sitemap.xml").write_text(NEW)
    monkeypatch.setattr(site, "indexnow_key", lambda: "k")

    def fail(*a, **k):
        raise site.SiteError("IndexNow answered 500")
    assert job.indexnow(str(tmp_path), OLD, "atlas", submit=fail) == "failed"
    cap = capsys.readouterr()
    assert "atlas_indexnow_failed" in cap.out + cap.err


def test_job_step_is_off_without_a_key(tmp_path, monkeypatch):
    monkeypatch.setattr(site, "indexnow_key", lambda: None)
    monkeypatch.delenv("ATLAS_INDEXNOW", raising=False)
    assert job.indexnow(str(tmp_path), OLD, "atlas", submit=lambda *a: 1 / 0) == "off"


def test_job_step_submits_changed_urls(tmp_path, monkeypatch):
    (tmp_path / "sitemap.xml").write_text(NEW)
    monkeypatch.setattr(site, "indexnow_key", lambda: "k")
    got = {}

    def ok(urls, key, base):
        got["urls"] = urls
        return {"submitted": len(urls), "status": 200}
    assert job.indexnow(str(tmp_path), OLD, "atlas", submit=ok) == "submitted 3"
    assert "https://hotato.dev/atlas/c/" in got["urls"]
