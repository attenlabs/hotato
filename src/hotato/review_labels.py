"""Review-queue label files: one human pass/fail judgment per JSON file.

The console's review queue (``/review`` in ``hotato console``) writes these,
and ``hotato rubric calibrate --review-labels DIR`` reads them. This module is
the one definition both sides share, so a label the server writes is exactly a
label calibration accepts.

A label (``hotato.review-label.v1``) records one reviewer's ``pass`` or
``fail`` for one rubric on one call, beside the automated verdict it reviews:

* ``rubric_id`` -- the scan kind that flagged the call (for example
  ``overlap_while_agent_talking``);
* ``automated_verdict`` -- what the automated side said for that rubric (a
  console flag is ``fail``: the scorer surfaced a candidate moment);
* ``label`` -- the person's decision; ``reviewer`` -- who made it.

Invariants:

* a label is only ever written by an explicit human submission
  (:func:`write_label` is called from the review POST route alone); nothing
  reads a score and writes a label on its own;
* each label is its own file, published with a no-replace rename, so a write
  never overwrites an earlier label and a crash never leaves a half file;
* ``label_id`` is the content address of the record (sha256 over its
  canonical JSON without ``label_id``); a loader recomputes it, so an edited
  file is refused rather than counted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import unicodedata
from typing import Any, Dict, List, Optional

from .errors import open_regular, rename_no_replace, safe_json_dumps

__all__ = [
    "SCHEMA",
    "LABELS",
    "LABELS_DIRNAME",
    "default_labels_dir",
    "make_label",
    "validate_label",
    "write_label",
    "load_labels",
    "read_labels_tolerant",
]

SCHEMA = "hotato.review-label.v1"
LABELS = ("pass", "fail")
LABELS_DIRNAME = "review-labels"

_REVIEWER_MAX = 120
_NOTE_MAX = 2000
_LABEL_FILE_MAX_BYTES = 64 * 1024
_LABEL_ID_RE = re.compile(r"^rl-[0-9a-f]{24}$")
_RFC3339_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

_FIELDS = (
    "schema",
    "label_id",
    "workspace",
    "subject",
    "rubric_id",
    "label",
    "reviewer",
    "note",
    "automated_verdict",
    "automated_source",
    "candidate_count",
    "evidence_sha256",
    "scorer_version",
    "config_sha256",
    "created_at",
)


def default_labels_dir(state_dir: str) -> str:
    """Where a serve workspace keeps its review labels: beside its audit log,
    outside the derived score sidecar (a rebuild never touches them)."""
    return os.path.join(state_dir, LABELS_DIRNAME)


def _clean_text(value: Any, field: str, *, required: bool, limit: int) -> Optional[str]:
    text = "" if value is None else str(value).strip()
    if not text:
        if required:
            raise ValueError(f"{field} is required")
        return None
    if len(text) > limit:
        raise ValueError(f"{field} must be at most {limit} characters")
    if any(unicodedata.category(ch) == "Cc" and ch not in "\n\t" for ch in text):
        raise ValueError(f"{field} must not contain control characters")
    if field == "reviewer" and ("\n" in text or "\t" in text):
        raise ValueError("reviewer must be one line")
    return text


def _label_id(record: Dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "label_id"}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False)
    return "rl-" + hashlib.sha256(canon.encode("utf-8")).hexdigest()[:24]


def make_label(*, workspace: str, subject: str, rubric_id: str, label: Any,
               reviewer: Any, note: Any = None, automated_verdict: str,
               automated_source: str, candidate_count: Optional[int],
               evidence_sha256: Optional[str], scorer_version: Optional[str],
               config_sha256: Optional[str],
               now: Optional[float] = None) -> Dict[str, Any]:
    """Build one validated label record (not yet written). Raises
    ``ValueError`` for a missing/invalid label or reviewer."""
    decision = str(label or "").strip().lower()
    if decision not in LABELS:
        raise ValueError("label must be 'pass' or 'fail', got %r" % (label,))
    reviewer_text = _clean_text(reviewer, "reviewer", required=True,
                                limit=_REVIEWER_MAX)
    note_text = _clean_text(note, "note", required=False, limit=_NOTE_MAX)
    stamp = time.gmtime(time.time() if now is None else float(now))
    record: Dict[str, Any] = {
        "schema": SCHEMA,
        "workspace": str(workspace),
        "subject": str(subject),
        "rubric_id": str(rubric_id),
        "label": decision,
        "reviewer": reviewer_text,
        "note": note_text,
        "automated_verdict": str(automated_verdict),
        "automated_source": str(automated_source),
        "candidate_count": candidate_count,
        "evidence_sha256": evidence_sha256,
        "scorer_version": scorer_version,
        "config_sha256": config_sha256,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", stamp),
    }
    record["label_id"] = _label_id(record)
    validate_label(record)
    return record


def validate_label(obj: Any, where: str = "label") -> Dict[str, Any]:
    """Check one label record; raises ``ValueError`` naming ``where``."""
    if not isinstance(obj, dict):
        raise ValueError(f"{where}: a review label is a JSON object")
    if obj.get("schema") != SCHEMA:
        raise ValueError(f"{where}: schema must be {SCHEMA!r}, got "
                         f"{obj.get('schema')!r}")
    missing = [f for f in _FIELDS if f not in obj]
    if missing:
        raise ValueError(f"{where}: missing field(s): {', '.join(missing)}")
    for field in ("subject", "rubric_id", "reviewer", "workspace",
                  "automated_source"):
        if not isinstance(obj[field], str) or not obj[field].strip():
            raise ValueError(f"{where}: {field} must be a non-empty string")
    if obj["label"] not in LABELS:
        raise ValueError(f"{where}: label must be one of {LABELS}, got "
                         f"{obj['label']!r}")
    if obj["automated_verdict"] not in LABELS:
        raise ValueError(f"{where}: automated_verdict must be one of "
                         f"{LABELS}, got {obj['automated_verdict']!r}")
    if not isinstance(obj["created_at"], str) or not _RFC3339_UTC_RE.match(
            obj["created_at"]):
        raise ValueError(f"{where}: created_at must be an RFC3339 UTC stamp")
    if not isinstance(obj["label_id"], str) or not _LABEL_ID_RE.match(
            obj["label_id"]):
        raise ValueError(f"{where}: label_id must look like rl-<24 hex>")
    if _label_id(obj) != obj["label_id"]:
        raise ValueError(f"{where}: label_id does not match the record's "
                         "content (the file was edited after it was written)")
    return obj


def write_label(labels_dir: str, record: Dict[str, Any]) -> str:
    """Publish one validated label as ``<labels_dir>/<label_id>.json``.

    The directory is created (0700) on the first write only. The file is
    written to a temp name in the same directory and published with a
    no-replace rename: an existing label file is never overwritten (an
    identical resubmission raises ``FileExistsError``)."""
    validate_label(record)
    os.makedirs(labels_dir, mode=0o700, exist_ok=True)
    dest = os.path.join(labels_dir, record["label_id"] + ".json")
    fd, tmp = tempfile.mkstemp(dir=labels_dir, prefix=".hotato-tmp-",
                               suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(safe_json_dumps(record, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        rename_no_replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return dest


def _read_one(path: str) -> Dict[str, Any]:
    name = os.path.basename(path)
    try:
        if os.path.getsize(path) > _LABEL_FILE_MAX_BYTES:
            raise ValueError(f"{path!r}: larger than {_LABEL_FILE_MAX_BYTES} "
                             "bytes; not a review label")
        with open_regular(path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"{path!r}: unreadable review label ({exc})") from None
    validate_label(obj, repr(path))
    if os.path.splitext(name)[0] != obj["label_id"]:
        raise ValueError(f"{path!r}: file name does not match label_id "
                         f"{obj['label_id']!r}")
    return obj


def _label_paths(directory: str) -> List[str]:
    return [os.path.join(directory, n) for n in sorted(os.listdir(directory))
            if n.endswith(".json") and not n.startswith(".")]


def load_labels(directory: str) -> List[Dict[str, Any]]:
    """Every label file in ``directory``, strictly: a missing directory, a
    directory with no label file, or any malformed/edited file raises
    ``ValueError`` (calibration never silently drops a human judgment)."""
    if not os.path.isdir(directory):
        raise ValueError(f"review labels directory not found: {directory!r}")
    paths = _label_paths(directory)
    if not paths:
        raise ValueError(f"no review label (*.json) files in {directory!r}")
    return [_read_one(p) for p in paths]


def read_labels_tolerant(directory: str) -> Dict[str, Any]:
    """Labels for display: a missing directory reads as zero labels, and a
    malformed file is listed under ``unreadable`` instead of failing the
    page. Never creates the directory."""
    if not os.path.isdir(directory):
        return {"labels": [], "unreadable": []}
    try:
        paths = _label_paths(directory)
    except OSError:
        return {"labels": [], "unreadable": [os.path.basename(directory)]}
    labels, unreadable = [], []
    for path in paths:
        try:
            labels.append(_read_one(path))
        except ValueError:
            unreadable.append(os.path.basename(path))
    return {"labels": labels, "unreadable": unreadable}
