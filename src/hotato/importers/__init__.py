"""``hotato import <vendor>``: move a voice-agent test library to hotato.

One command per vendor reads the vendor's own export (offline, the primary
path) or, with ``--api``, fetches the same objects with the user's key from an
environment variable, maps them into hotato's native files and writes a report
of what mapped and what did not, as the files ``hotato simulate``,
``hotato suite run`` and ``hotato judge`` read. See ``docs/IMPORT.md``,
:mod:`hotato.importers._common` and :mod:`hotato.importers._emit`.
"""

from __future__ import annotations

import importlib
import os
from typing import Any, Callable, Dict, List, Optional

from .. import errors as _errors
from ._common import (
    ImportInputError,
    Result,
    default_http_get_json,
    default_http_get_text,
)
from ._emit import render_summary, validate_and_write

__all__ = ["VENDORS", "ImportInputError", "Http", "check_base_url", "run_import",
           "render_summary", "vendor_module"]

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


def check_base_url(url: str) -> str:
    """The API base URL the key is sent to: https, or http only to this machine."""
    from urllib.parse import urlparse

    _errors.check_key_address(url.strip())
    u = urlparse(url.strip())
    local = (u.hostname or "") in ("localhost", "127.0.0.1", "::1")
    if not u.hostname or u.scheme not in ("https", "http") or (u.scheme == "http" and not local):
        raise ImportInputError(f"--base-url must be an https:// URL (http only to localhost), "
                               f"got {url!r}")
    return url.strip().rstrip("/")


def _redact(text: str, key: str) -> str:
    return text.replace(key, "[redacted]") if key else text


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
        base = check_base_url(base_url or mod.BASE_URL)
        try:
            raw = mod.fetch(key, list(ids or []), http or Http(), base_url=base)
        except ImportInputError as exc:
            raise ImportInputError(_redact(str(exc), key)) from None
        except (ValueError, OSError) as exc:
            raise ImportInputError(f"{mod.TITLE} API: {_redact(str(exc), key)}") from None
        source = f"{base} (API)"
    else:
        raw = mod.read_file(file)
        source = file
    result = Result(vendor, source)
    mod.convert(raw, result)
    if not result.cases and not result.rubrics and not result.assertions:
        raise ImportInputError(f"no {mod.TITLE} tests found in {source}")
    return validate_and_write(result, out or os.path.join("hotato-tests", vendor),
                              force=force)
