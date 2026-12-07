"""The route table of the team app stays what it was when web.py was split by
area: the same methods and paths, and, for every two routes that can match the
same request, the same one first (Starlette takes the first full match)."""

from __future__ import annotations

from pathlib import Path

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402

SNAPSHOT = Path(__file__).parent / "data" / "cloud_routes.tsv"
# Routes added on purpose since the snapshot: (methods, path).
ADDED = {("GET", "/static/{name}")}


def _walk(routes, prefix=""):
    for r in routes:
        inner = getattr(r, "original_router", None)
        if inner is not None:       # an included router (FastAPI keeps it nested)
            ctx = getattr(r, "include_context", None)
            yield from _walk(inner.routes, prefix + (getattr(ctx, "prefix", "") or ""))
            continue
        methods = ",".join(sorted(getattr(r, "methods", None) or [])) or type(r).__name__
        yield methods, prefix + r.path


def routes_of(app) -> list:
    return list(_walk(app.router.routes))


def snapshot() -> list:
    rows = []
    for line in SNAPSHOT.read_text().splitlines():
        if line and not line.startswith("#"):
            methods, path = line.split("\t")
            rows.append((methods, path))
    return rows


def _segments(path: str) -> list:
    return path.strip("/").split("/")


def _param(seg: str) -> bool:
    return seg.startswith("{") and seg.endswith("}")


def can_both_match(a: str, b: str) -> bool:
    """True when some request path matches both route paths."""
    sa, sb = _segments(a), _segments(b)
    for i, (x, y) in enumerate(zip(sa, sb)):
        if ":path}" in x or ":path}" in y:
            return True
        if not (_param(x) or _param(y) or x == y):
            return False
    return len(sa) == len(sb)


def ordered_pairs(rows: list) -> set:
    """Every (first, second) pair of routes with a method in common that can
    match the same request, in the order they are tried."""
    out = set()
    for i, (mi, pi) in enumerate(rows):
        for mj, pj in rows[i + 1:]:
            if (mi, pi) == (mj, pj):
                continue
            if set(mi.split(",")) & set(mj.split(",")) and can_both_match(pi, pj):
                out.add(((mi, pi), (mj, pj)))
    return out


@pytest.fixture(scope="module")
def current():
    app = create_app(Settings.from_env(secret="test-secret-test-secret-test-secret",
                                       database_url="sqlite://"))
    return routes_of(app)


def test_the_same_methods_and_paths_as_the_snapshot(current):
    want = set(snapshot()) | ADDED
    assert set(current) == want
    assert len(current) == len(set(current))      # no route registered twice


def test_overlapping_routes_are_tried_in_the_same_order(current):
    before = ordered_pairs(snapshot())
    now = ordered_pairs([r for r in current if r not in ADDED])
    assert now == before
    # a route added since is tried after every route it overlaps
    for added in ADDED & set(current):
        i = current.index(added)
        assert all(current.index(a) < i for a, b in ordered_pairs(current) if b == added)


def test_the_pair_check_sees_an_overlap():
    rows = [("GET", "/p/{pid}/scenarios/new"), ("GET", "/p/{pid}/scenarios/{sid}"),
            ("POST", "/p/{pid}/scenarios/{sid}"), ("GET", "/p/{pid}/calls")]
    assert ordered_pairs(rows) == {(rows[0], rows[1])}
    assert can_both_match("/p/{pid}/agents/{stack}/{ref:path}", "/p/{pid}/agents/vapi/a/b")
