"""docs/metrics/<id>.md: one generated page per hotato.catalog entry.

The pages and the catalog match one to one, the committed pages equal the
generator (scripts/build_metric_pages.py), each page carries its method label,
and every relative link on a page resolves.
"""

from __future__ import annotations

import importlib.util
import os
import re

from hotato import catalog

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGES = os.path.join(ROOT, "docs", "metrics")


def _builder():
    spec = importlib.util.spec_from_file_location(
        "build_metric_pages", os.path.join(ROOT, "scripts", "build_metric_pages.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _committed():
    return {n for n in os.listdir(PAGES) if n.endswith(".md")}


def test_every_metric_has_a_page_and_every_page_a_metric():
    ids = {e["id"] for e in catalog.catalog()}
    pages = {n[:-3] for n in _committed()} - {"index"}
    missing = sorted(ids - pages)
    orphans = sorted(pages - ids)
    assert not missing, f"metrics without a page (run scripts/build_metric_pages.py): {missing}"
    assert not orphans, f"pages without a catalog entry: {orphans}"


def test_committed_pages_match_the_generator():
    built = _builder().build()
    assert set(built) == _committed()
    for name, content in built.items():
        with open(os.path.join(PAGES, name), encoding="utf-8") as fh:
            assert fh.read() == content, (
                f"docs/metrics/{name} is stale; run python3 scripts/build_metric_pages.py")


def test_method_label_follows_measured():
    for e in catalog.catalog():
        with open(os.path.join(PAGES, e["id"] + ".md"), encoding="utf-8") as fh:
            text = fh.read()
        if e["measured"] in ("judge", "human"):
            assert "**Judged.**" in text and "| Method | judged |" in text, e["id"]
        else:
            assert "**Deterministic.**" in text and "| Method | deterministic |" in text, e["id"]


def test_relative_links_resolve():
    link = re.compile(r"\]\(([^)#:]+)(?:#[^)]*)?\)")
    for name in _committed():
        with open(os.path.join(PAGES, name), encoding="utf-8") as fh:
            for target in link.findall(fh.read()):
                path = os.path.normpath(os.path.join(PAGES, target))
                assert os.path.exists(path), f"{name}: broken link {target}"


def test_check_mode_flags_an_orphan_page(tmp_path):
    mod = _builder()
    out = tmp_path / "metrics"
    assert mod.main(["--out", str(out)]) == 0
    assert mod.main(["--out", str(out), "--check"]) == 0
    (out / "made.up.metric.md").write_text("x", encoding="utf-8")
    assert mod.main(["--out", str(out), "--check"]) == 1
    assert mod.main(["--out", str(out)]) == 0
    assert not (out / "made.up.metric.md").exists()
