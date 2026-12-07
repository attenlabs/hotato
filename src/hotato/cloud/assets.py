"""Each build field's own stylesheet and script, shipped as package data in
cloud/static/ (f1.css, f1.js, ...) and served at /static/<name>.

A field writes its styles and scripts into its own pair of files instead of
appending to style.py, so no two fields edit the same file. base.html links a
file only once it holds something besides its header comment
(:func:`field_assets`). The route is included after every other router, so
/static/hotato.css, /static/app.js and /static/trends.css keep their own
handlers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Optional, Tuple

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

router = APIRouter()

# A file name the route serves: lower-case letters, digits, dash or
# underscore, then .css or .js. Anything else (a path, a dot file) is a 404.
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}\.(css|js)$")
TYPES = {"css": "text/css", "js": "application/javascript"}
CACHE = {"Cache-Control": "public, max-age=3600"}


@dataclass(frozen=True)
class Assets:
    css: Tuple[str, ...]
    js: Tuple[str, ...]


def read(name: str) -> Optional[str]:
    """The file's text, or None when the name is not a served one or the
    file is missing."""
    if not NAME.match(name):
        return None
    f = resources.files("hotato.cloud").joinpath("static", name)
    try:
        # open-ok: a bundled package file whose name NAME has already checked
        return f.read_text(encoding="utf-8")
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None


def has_content(text: str) -> bool:
    """True when the text holds anything besides comment lines and blanks."""
    for line in text.splitlines():
        s = line.strip()
        if s and not s.startswith(("//", "/*", "*", "*/")):
            return True
    return False


@lru_cache(maxsize=1)
def field_assets() -> Assets:
    """The field files base.html links, in name order: those with content."""
    root = resources.files("hotato.cloud").joinpath("static")
    names = sorted(p.name for p in root.iterdir() if NAME.match(p.name))
    keep = [n for n in names if has_content(read(n) or "")]
    return Assets(css=tuple(n for n in keep if n.endswith(".css")),
                  js=tuple(n for n in keep if n.endswith(".js")))


@router.get("/static/{name}")
def static_file(name: str):
    text = read(name)
    if text is None:
        raise HTTPException(404, "Not found")
    return PlainTextResponse(text, media_type=TYPES[name.rsplit(".", 1)[1]], headers=CACHE)
