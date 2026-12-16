"""Layout rules of the report, alert and call pages: the app's own classes."""
from __future__ import annotations

import datetime as dt
import re

from .test_cloud_reports import add_call, add_report, app, owner  # noqa: F401  (fixtures)


def test_reports_tables_stack_on_a_narrow_screen(app):  # noqa: F811
    a = owner(app)
    add_report(app, a.pid)
    page = a.get(f"/p/{a.pid}/reports").text
    table = re.search(r"<table[^>]*>(.*?)</table>", page, re.S)
    assert 'class="stacked"' in page[:page.index(table.group(1))][-40:]
    assert len(re.findall(r'<td[^>]*data-label="', table.group(1))) == 6


def test_alert_fieldsets_use_the_app_border(app):  # noqa: F811
    a = owner(app)
    page = a.get(f"/p/{a.pid}/alerts").text
    for legend in ("Applies to", "Send to"):
        assert re.search(r'<fieldset class="card"><legend[^>]*>' + legend, page)


def test_calls_filter_labels_line_up_at_the_top(app):  # noqa: F811
    a = owner(app)
    add_call(app, a.pid, "c1", dt.datetime(2026, 12, 15, 10))
    page = a.get(f"/p/{a.pid}/calls").text
    assert re.search(r'<form[^>]*class="card filters top"[^>]*aria-label="Search and filter calls"',
                     page)
