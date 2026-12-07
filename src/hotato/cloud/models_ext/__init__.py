"""Tables and columns the build fields add, one module per field (f1 ... f5).

A field declares its tables in its own module here (classes on ``db.Base``)
and lists columns it adds to a table that already shipped in that module's
``ADDED_COLUMNS`` (same shape as ``db.ADDED_COLUMNS``) and their indexes in
``ADDED_INDEXES``. db.py imports this package once its own tables exist, so
``create_all`` makes the new tables and ``ensure_schema`` adds the columns; no
field edits db.py.
"""

from __future__ import annotations

from importlib import import_module
from typing import Tuple

FIELDS = ("f1", "f2", "f3", "f4", "f5")

MODULES = tuple(import_module(f"{__name__}.{name}") for name in FIELDS)


def added_columns() -> Tuple[tuple, ...]:
    return tuple(c for mod in MODULES for c in getattr(mod, "ADDED_COLUMNS", ()))


def added_indexes() -> Tuple[tuple, ...]:
    return tuple(i for mod in MODULES for i in getattr(mod, "ADDED_INDEXES", ()))
