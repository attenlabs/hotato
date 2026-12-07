"""The "Your results" view: what ``hotato check``, ``scan`` and ``pin`` wrote
in the folder ``hotato ui`` was started from.

``check`` and ``scan`` write ``hotato-output/autopsy-apx-<id>.json`` (one per
call, beside its HTML report) and ``scan`` adds ``hotato-output/scan-scn-<id>.json``;
``pin`` writes ``contracts/<id>.hotato/contract.json``. This module reads those
files as they are (read-only, standard library only) and builds the model the
view renders and its ``?format=json`` mirror returns. Nothing is imported into
the fleet registry and nothing is written.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional

from ..errors import open_regular

__all__ = ["OUTPUT_DIR", "CONTRACTS_DIR", "build_local_results", "report_path"]

OUTPUT_DIR = "hotato-output"
CONTRACTS_DIR = "contracts"

# Report files the viewer serves from hotato-output/ (exact shapes only, so a
# request can never name any other file).
_REPORT_NAME = re.compile(r"^(?:autopsy-apx-[0-9a-f]{6,64}|scan-scn-[0-9a-f]{6,64})\.html$")
# Cap a single envelope read; a check envelope is a few KB.
_MAX_JSON_BYTES = 8 * 1024 * 1024


def _read_json(path: str) -> Optional[Any]:
    try:
        if os.path.getsize(path) > _MAX_JSON_BYTES:
            return None
        with open_regular(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _report_name(output_dir: str, json_name: str) -> Optional[str]:
    html = json_name[:-5] + ".html"
    if _REPORT_NAME.match(html) and os.path.isfile(os.path.join(output_dir, html)):
        return html
    return None


def _call(doc: dict, output_dir: str, name: str) -> Dict[str, Any]:
    summary = doc.get("summary") or {}
    incidents = []
    for inc in doc.get("incidents") or []:
        if not isinstance(inc, dict):
            continue
        incidents.append({
            "id": inc.get("id"),
            "kind": inc.get("kind"),
            "severity": inc.get("severity"),
            "t_sec": inc.get("t_sec"),
            "detail": inc.get("plain_english") or inc.get("detail"),
        })
    return {
        "id": doc.get("id"),
        "source": doc.get("source"),
        "mode": doc.get("mode"),
        "duration_sec": doc.get("duration_sec"),
        "critical": int(summary.get("critical") or 0),
        "warning": int(summary.get("warning") or 0),
        "incidents": incidents,
        "report": _report_name(output_dir, name),
        "pin_command": ("hotato pin %s" % doc["id"]) if incidents and doc.get("id") else None,
    }


def _scan(doc: dict, output_dir: str, name: str) -> Dict[str, Any]:
    health = doc.get("health") or {}
    counts = doc.get("counts") or {}
    return {
        "id": doc.get("id"),
        "directory": doc.get("directory"),
        "recorded_at": doc.get("recorded_at"),
        "analyzed": counts.get("analyzed"),
        "refused": counts.get("refused"),
        "headline": health.get("headline"),
        "incidents": doc.get("incidents") or {},
        "report": _report_name(output_dir, name),
    }


def _contract(doc: dict, bundle: str) -> Dict[str, Any]:
    label = doc.get("label") or {}
    meas = doc.get("measurement") or {}
    event = doc.get("event") or {}
    return {
        "id": doc.get("id") or os.path.basename(bundle)[: -len(".hotato")],
        "dir": os.path.join(CONTRACTS_DIR, os.path.basename(bundle)),
        "expect": label.get("expected_behavior"),
        "created_at": doc.get("created_at"),
        "onset_sec": event.get("source_onset_sec", event.get("onset_sec")),
        "passed_when_pinned": meas.get("passed"),
        "talk_over_sec": meas.get("talk_over_sec"),
        "seconds_to_yield": meas.get("seconds_to_yield"),
    }


def build_local_results(results_dir: str) -> Dict[str, Any]:
    """The model for ``/local``: every call ``check``/``scan`` scored, every
    ``scan`` summary and every ``pin`` contract under ``results_dir``. Calls,
    scans and contracts are listed newest first; an unreadable or foreign JSON
    file is skipped (counted in ``skipped``), never guessed at."""
    root = os.path.abspath(results_dir)
    out_dir = os.path.join(root, OUTPUT_DIR)
    con_dir = os.path.join(root, CONTRACTS_DIR)
    calls: List[tuple] = []
    scans: List[tuple] = []
    contracts: List[tuple] = []
    skipped = 0
    seen_calls = set()

    if os.path.isdir(out_dir):
        names = sorted(os.listdir(out_dir))
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(out_dir, name)
            if name.startswith("autopsy-"):
                doc = _read_json(path)
                if not isinstance(doc, dict) or doc.get("kind") != "autopsy":
                    skipped += 1
                    continue
                if doc.get("id") in seen_calls:
                    continue
                seen_calls.add(doc.get("id"))
                calls.append((_mtime(path), _call(doc, out_dir, name)))
            elif name.startswith("scan-"):
                doc = _read_json(path)
                if not isinstance(doc, dict) or doc.get("kind") != "scan-summary":
                    skipped += 1
                    continue
                scans.append((_mtime(path), _scan(doc, out_dir, name)))

    if os.path.isdir(con_dir):
        for name in sorted(os.listdir(con_dir)):
            bundle = os.path.join(con_dir, name)
            cpath = os.path.join(bundle, "contract.json")
            if not (name.endswith(".hotato") and os.path.isfile(cpath)):
                continue
            doc = _read_json(cpath)
            if not isinstance(doc, dict):
                skipped += 1
                continue
            contracts.append((_mtime(cpath), _contract(doc, bundle)))

    def newest(rows):
        return [r for _t, r in sorted(rows, key=lambda x: -x[0])]

    call_rows = newest(calls)
    return {
        "view": "local_results",
        "results_dir": root,
        "output_dir": OUTPUT_DIR,
        "contracts_dir": CONTRACTS_DIR,
        "calls": call_rows,
        "scans": newest(scans),
        "contracts": newest(contracts),
        "incident_count": sum(len(c["incidents"]) for c in call_rows),
        "skipped": skipped,
    }


def report_path(results_dir: str, name: str) -> Optional[str]:
    """The absolute path of a report ``check``/``scan`` wrote, or ``None``. Only
    an exact ``autopsy-apx-<hex>.html`` / ``scan-scn-<hex>.html`` name directly
    inside ``hotato-output/`` resolves; anything else (traversal, other files)
    is refused."""
    if not _REPORT_NAME.match(name or ""):
        return None
    out_dir = os.path.realpath(os.path.join(os.path.abspath(results_dir), OUTPUT_DIR))
    path = os.path.normpath(os.path.join(out_dir, name))
    if not path.startswith(out_dir + os.sep):
        return None
    path = os.path.realpath(path)
    if os.path.dirname(path) != out_dir or not os.path.isfile(path):
        return None
    return path
