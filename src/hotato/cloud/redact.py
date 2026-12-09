"""PII redaction of transcripts, on ingest, per workspace.

A workspace owner turns it on under Security (``OrgDataPolicy.redact_transcripts``).
From then on every transcript stored for one of its projects is masked before
it is written: the call transcripts the API and the platform pulls store
(``CallTranscript``), and the turn transcripts inside test results
(``TestCaseRow.runs[].transcript``). The hook sits on the ORM (``before_insert``
and ``before_update``), so every writer is covered without changing it.
Transcripts stored before redaction was turned on are redacted once by the
daily purge job (retention.py).

Engines (``HOTATO_CLOUD_REDACT_ENGINE``):

- ``regex``: the stdlib pattern masker the CLI already ships
  (``prompt2tests.mask_pii``): emails, phone, card and social security numbers,
  dates, street addresses, long or spoken digit runs, self-introduced names.
- ``presidio``: Microsoft Presidio (MIT; ``pip install 'hotato[redact]'`` plus a
  spaCy model, ``HOTATO_CLOUD_PRESIDIO_MODEL``, default ``en_core_web_lg``),
  followed by the regex pass for what it leaves.
- ``auto`` (default): Presidio when it is installed and loads, else regex.

Masks read ``[EMAIL]``, ``[PHONE]``, ``[PERSON]`` and so on. Redaction is pattern
and model based: it lowers exposure, it does not prove a transcript is free of PII.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import event, select

from . import db as m

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_PRESIDIO: Dict[str, Any] = {}   # "engines": (analyzer, anonymizer) or "error": str


def engine_pref() -> str:
    v = os.environ.get("HOTATO_CLOUD_REDACT_ENGINE", "auto").strip().lower()
    return v if v in ("auto", "regex", "presidio") else "auto"


def _presidio():
    """(analyzer, anonymizer), loaded once; None when Presidio is missing or fails."""
    with _LOCK:
        if "engines" in _PRESIDIO:
            return _PRESIDIO["engines"]
        if "error" in _PRESIDIO:
            return None
        try:
            from presidio_analyzer import AnalyzerEngine
            from presidio_analyzer.nlp_engine import NlpEngineProvider
            from presidio_anonymizer import AnonymizerEngine
            model = os.environ.get("HOTATO_CLOUD_PRESIDIO_MODEL", "en_core_web_lg").strip()
            nlp = NlpEngineProvider(nlp_configuration={
                "nlp_engine_name": "spacy",
                "models": [{"lang_code": "en", "model_name": model}]}).create_engine()
            _PRESIDIO["engines"] = (AnalyzerEngine(nlp_engine=nlp), AnonymizerEngine())
            return _PRESIDIO["engines"]
        except Exception as exc:  # noqa: BLE001 - any load failure means regex
            _PRESIDIO["error"] = f"{type(exc).__name__}: {exc}"[:300]
            log.warning("Presidio unavailable, transcripts are redacted by pattern: %s",
                        _PRESIDIO["error"])
            return None


def active_engine() -> str:
    """The engine redaction runs on right now: "presidio" or "regex"."""
    pref = engine_pref()
    if pref == "regex":
        return "regex"
    return "presidio" if _presidio() is not None else "regex"


def presidio_error() -> Optional[str]:
    return _PRESIDIO.get("error")


def _regex(text: str) -> Tuple[str, Dict[str, int]]:
    from ..prompt2tests import mask_pii
    return mask_pii(text)


def redact_text(text: str) -> Tuple[str, Dict[str, int]]:
    """``text`` with PII masked, and the count of each mask."""
    if not text:
        return text, {}
    counts: Dict[str, int] = {}
    out = text
    if engine_pref() != "regex":
        engines = _presidio()
        if engines is not None:
            from presidio_anonymizer.entities import OperatorConfig
            analyzer, anonymizer = engines
            found = analyzer.analyze(text=out, language="en")
            if found:
                for r in found:
                    counts[r.entity_type] = counts.get(r.entity_type, 0) + 1
                ops = {r.entity_type: OperatorConfig("replace",
                                                     {"new_value": f"[{r.entity_type}]"})
                       for r in found}
                out = anonymizer.anonymize(text=out, analyzer_results=found,
                                           operators=ops).text
    out, more = _regex(out)
    for k, v in more.items():
        counts[k] = counts.get(k, 0) + v
    return out, counts


def redact_lines(lines: Any) -> Any:
    """A transcript line list with each line's ``text`` masked (other keys kept)."""
    if not isinstance(lines, list):
        return lines
    out: List[Any] = []
    for line in lines:
        if isinstance(line, dict) and isinstance(line.get("text"), str):
            line = dict(line)
            line["text"] = redact_text(line["text"])[0]
        out.append(line)
    return out


def redact_runs(runs: Any) -> Any:
    if not isinstance(runs, list):
        return runs
    out = []
    for run in runs:
        if isinstance(run, dict) and isinstance(run.get("transcript"), list):
            run = dict(run)
            run["transcript"] = redact_lines(run["transcript"])
        out.append(run)
    return out


def redact_transcript_row(row: m.CallTranscript) -> None:
    row.lines = redact_lines(row.lines)
    row.search = "\n".join(str(x.get("text", "")) for x in (row.lines or [])
                           if isinstance(x, dict)).lower()


# ------------------------------------------------------------- ingest hook

def _org_redacts(connection, project_id: Optional[str]) -> bool:
    if not project_id:
        return False
    row = connection.execute(
        select(m.OrgDataPolicy.redact_transcripts)
        .join(m.Project, m.Project.org_id == m.OrgDataPolicy.org_id)
        .where(m.Project.id == project_id)).first()
    return bool(row and row[0])


@event.listens_for(m.CallTranscript, "before_insert")
@event.listens_for(m.CallTranscript, "before_update")
def _on_transcript(_mapper, connection, target: m.CallTranscript) -> None:
    if _org_redacts(connection, target.project_id):
        redact_transcript_row(target)


@event.listens_for(m.TestCaseRow, "before_insert")
@event.listens_for(m.TestCaseRow, "before_update")
def _on_case(_mapper, connection, target: m.TestCaseRow) -> None:
    if _org_redacts(connection, target.project_id):
        target.runs = redact_runs(target.runs)
