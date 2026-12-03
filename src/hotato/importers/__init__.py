"""``hotato import <vendor>``: move a voice-agent test library to hotato.

One command per vendor reads the vendor's own export (offline, the primary
path) or, with ``--api``, fetches the same objects with the user's key from an
environment variable, maps them into hotato's native files and writes a report
of what mapped and what did not. See ``docs/IMPORT.md`` and
:mod:`hotato.importers._common`.
"""

from __future__ import annotations

import importlib
import os
from typing import Any, Callable, Dict, List, Optional

from ._common import (
    ImportInputError,
    Result,
    default_http_get_json,
    default_http_get_text,
    render_summary,
    validate_and_write,
)

__all__ = ["VENDORS", "ImportInputError", "Http", "run_import", "render_summary", "vendor_module"]

# Build order: the vendors whose export is a file the customer already holds
# come first.
VENDORS = ("bluejay", "roark", "coval", "vapi", "elevenlabs", "cekura")


class Http:
    """The two GET shapes an importer needs; tests pass a fake."""

    def __init__(self, get_json: Optional[Callable[[str, Dict[str, str]], Any]] = None,
                 get_text: Optional[Callable[[str, Dict[str, str]], str]] = None):
        self.get_json = get_json or default_http_get_json
        self.get_text = get_text or default_http_get_text


def vendor_module(vendor: str):
    if vendor not in VENDORS:
        raise ImportInputError(f"unknown vendor {vendor!r}; one of {', '.join(VENDORS)}")
    return importlib.import_module(f".{vendor}", __name__)


def run_import(vendor: str, *, file: Optional[str] = None, api: bool = False,
               ids: Optional[List[str]] = None, out: Optional[str] = None,
               force: bool = False, env: Optional[Dict[str, str]] = None,
               http: Optional[Http] = None, base_url: Optional[str] = None) -> Dict[str, Any]:
    """Run one import and return the report (also written to disk)."""
    mod = vendor_module(vendor)
    if bool(file) == bool(api):
        raise ImportInputError("give exactly one of an exported FILE (or directory) or --api")
    if api:
        if not getattr(mod, "ENV_KEYS", ()):
            raise ImportInputError(f"{vendor} documents no read API hotato can use; "
                               f"pass the exported file ({mod.FILE_HINT})")
        env = dict(os.environ if env is None else env)
        from ._common import api_key
        key = api_key(env, mod.ENV_KEYS, mod.TITLE)
        raw = mod.fetch(key, list(ids or []), http or Http(),
                        base_url=(base_url or mod.BASE_URL).rstrip("/"))
        source = f"{(base_url or mod.BASE_URL).rstrip('/')} (API)"
    else:
        raw = mod.read_file(file)
        source = file
    result = Result(vendor, source)
    mod.convert(raw, result)
    if not result.cases and not result.rubrics and not result.assertions:
        raise ImportInputError(f"no {mod.TITLE} tests found in {source}")
    return validate_and_write(result, out or os.path.join("hotato-tests", vendor),
                              force=force)
