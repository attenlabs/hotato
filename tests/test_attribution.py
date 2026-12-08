"""The one "made with hotato" footer line on HTML reports, and its opt-out."""

from __future__ import annotations

import importlib
import os

import pytest

from hotato import attribution, cli
from hotato import contract as _contract

# Every module that writes an HTML report page (the Failure Record keeps its
# own link-free footer by design and is deliberately absent).
_REPORT_WRITERS = (
    "aggregate", "analyze", "autopsy", "contract",
    "explain", "report", "scanfolder", "sim_test", "trace", "verify",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(attribution.ENV_VAR, raising=False)


def test_footer_is_one_quiet_line_of_plain_links():
    html = attribution.footer_html()
    assert html.count("<a ") == 2 and html.count("<p ") == 1
    assert 'href="https://hotato.dev/?utm_source=report&amp;utm_medium=footer"' in html
    assert "made with" in html
    assert "<code>pip install hotato &amp;&amp; hotato init</code>" in html
    assert 'href="https://github.com/attenlabs/hotato"' in html
    assert "<img" not in html and "<script" not in html and "src=" not in html


def test_pr_comment_ends_with_the_add_it_line(monkeypatch):
    from hotato import pr_report

    doc = {"tool": "hotato", "kind": "contract-verify", "contracts": 0, "results": []}
    body = pr_report.render_pr_report(doc)
    assert body.rstrip().endswith(attribution.footer_markdown())
    assert "hotato init" in attribution.footer_markdown()
    monkeypatch.setenv(attribution.ENV_VAR, "1")
    assert "hotato init" not in pr_report.render_pr_report(doc)


@pytest.mark.parametrize("value", ["1", "true", "yes", "ON"])
def test_env_opt_out(monkeypatch, value):
    monkeypatch.setenv(attribution.ENV_VAR, value)
    assert attribution.footer_html() == ""


@pytest.mark.parametrize("value", ["", "0", "false"])
def test_env_falsey_keeps_footer(monkeypatch, value):
    monkeypatch.setenv(attribution.ENV_VAR, value)
    assert attribution.MARKER in attribution.footer_html()


@pytest.mark.parametrize("name", _REPORT_WRITERS)
def test_every_report_writer_uses_the_footer(name):
    mod = importlib.import_module(f"hotato.{name}")
    assert mod._attribution_footer is attribution.footer_html


def test_rendered_page_carries_it_once_before_body_close(monkeypatch):
    page = _contract._after_report_placeholder("c1")
    assert page.count(attribution.MARKER) == 1
    assert page.index(attribution.MARKER) < page.index("</body>")
    monkeypatch.setenv(attribution.ENV_VAR, "1")
    assert attribution.MARKER not in _contract._after_report_placeholder("c1")


def test_global_flag_switches_it_off_for_the_run_only(monkeypatch, tmp_path):
    seen = {}

    def fake_render(path):
        seen["enabled"] = attribution.enabled()
        raise ValueError("stop")

    monkeypatch.setattr("hotato.badge.render", fake_render)
    rc = cli.main(["--no-attribution", "prove", "--badge", str(tmp_path / "x.json")])
    assert rc == 2
    assert seen["enabled"] is False
    assert attribution.ENV_VAR not in os.environ


def _only_offsite_href_is_attribution(html: str, allowed=()) -> None:
    import re
    from html import unescape

    hrefs = [unescape(h) for h in
             re.findall(r'(?:src|href)\s*=\s*["\'](https?://[^"\']+)', html)]
    extra = [h for h in hrefs if h not in (attribution.URL, attribution.REPO_URL, *allowed)
             and not h.startswith(("https://hotato.dev/atlas/",
                                   "https://github.com/attenlabs/hotato/issues/new"))]
    assert extra == []
    assert hrefs.count(attribution.URL) == 1
    assert "<script" not in html.split(attribution.MARKER, 1)[1]


def test_real_report_carries_footer_and_stays_self_contained():
    from hotato import report

    html, _ = report.build_report_html(suite="barge-in")
    _only_offsite_href_is_attribution(
        html, allowed=("https://hotato.dev/docs/how-it-works.html#scope",))
    assert html.rstrip().endswith("</body></html>")


def test_real_autopsy_report_carries_footer(tmp_path, monkeypatch, capsys):
    import re
    from pathlib import Path

    example = (Path(__file__).resolve().parents[1] / "examples" / "autopsy"
               / "audio" / "autopsy-03-talk-over.example.wav")
    if not example.exists():
        pytest.skip("autopsy example not present")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", str(example)]) == 0
    path = re.search(r"report: (\S+\.html)", capsys.readouterr().out).group(1)
    html = open(path, encoding="utf-8").read()
    _only_offsite_href_is_attribution(html)
    monkeypatch.setenv(attribution.ENV_VAR, "1")
    assert cli.main(["check", str(example)]) == 0
    path = re.search(r"report: (\S+\.html)", capsys.readouterr().out).group(1)
    assert attribution.MARKER not in open(path, encoding="utf-8").read()
