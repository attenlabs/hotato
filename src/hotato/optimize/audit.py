"""The optimize audit log: one JSON line per step, in order.

Every candidate prompt (its full text and sha256), every reflection request
and the model's raw reply, every evaluation (per-case pass counts and the run
transcripts' verdicts), every accept/reject decision with its reason, and
every turn-taking setting evaluated is written here, so a search can be read
back step by step after the fact.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class AuditLog:
    """Append-only, in memory; flushed line by line to ``path`` when given."""

    def __init__(self, path: Optional[str] = None):
        self.path = path
        self.events: List[Dict[str, Any]] = []
        self._fh = open(path, "w", encoding="utf-8") if path else None

    def write(self, event: str, **fields: Any) -> Dict[str, Any]:
        row = {"seq": len(self.events), "event": event, **fields}
        self.events.append(row)
        if self._fh is not None:
            self._fh.write(json.dumps(row, sort_keys=True, default=str) + "\n")
            self._fh.flush()
        return row

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
