"""The human review queue's write action: ``POST /review/<subject>/label``.

A reviewer opens ``/review``, picks a flagged call, chooses the rubric (the
scan kind that flagged it), and records ``pass`` or ``fail`` under their name.
This module validates that submission against the console sidecar and writes
it as ONE JSON file (:mod:`hotato.review_labels`) under the workspace state
directory, where it survives a restart and where ``hotato rubric calibrate
--review-labels DIR`` reads it.

Fail-closed checks before anything is written:

* the label (``pass``/``fail``) and the reviewer name are both required --
  the form pre-selects neither, and the server never fills one in;
* the call must be a SCORED call the scorer flagged, and the rubric must be
  one of the kinds that flagged it;
* the form's ``evidence_sha256`` must match the score record (a rebuilt
  sidecar since the page rendered refuses instead of labelling a different
  measurement).

A refusal raises :class:`ReviewRefused` (HTTP 4xx with its reason) and leaves
no file. This route is the only code path that writes a label.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .. import review_labels as _rl

__all__ = ["AUTOMATED_SOURCE", "ReviewRefused", "record_label"]

# What the automated side said, for every console-flagged rubric: the
# deterministic scorer surfaced at least one candidate moment of that kind.
AUTOMATED_SOURCE = "console-scorer:candidate-moments"


class ReviewRefused(Exception):
    """A refused label submission: the HTTP status and the reason. No label
    file exists when this is raised."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = int(status)
        self.reason = reason


def record_label(*, workspace: str, production_db: Optional[str],
                 labels_dir: str, subject: str, rubric: Optional[str],
                 label: Optional[str], reviewer: Optional[str],
                 evidence_sha256: Optional[str], note: Optional[str] = None,
                 now: Optional[float] = None) -> Dict[str, Any]:
    """Validate one human submission and write it as one label file.

    Returns the label-result model (the same dict the JSON mirror returns).
    Raises :class:`ReviewRefused` on every refusal."""
    from . import data as _data

    if str(label or "").strip().lower() not in _rl.LABELS:
        raise ReviewRefused(400, "choose a label: 'pass' or 'fail' (got %r)"
                            % (label,))
    if not str(reviewer or "").strip():
        raise ReviewRefused(400, "a reviewer name is required; a label is "
                                 "always a named person's decision")
    if not production_db:
        raise ReviewRefused(404, "no production evidence database is wired; "
                                 "there are no flagged calls to review")
    try:
        call = _data.flagged_call(workspace, production_db, subject)
    except ValueError as exc:
        raise ReviewRefused(400, str(exc)) from exc
    if call is None:
        raise ReviewRefused(404, "no scored call %r in the console sidecar"
                            % subject)
    if not call["flagged"]:
        raise ReviewRefused(409, "call %r is not in the review queue (%s with "
                                 "no candidate moment); only flagged calls "
                                 "take a review label"
                            % (subject, call["score_state"]))
    if (evidence_sha256 or "") != (call["evidence_sha256"] or ""):
        raise ReviewRefused(409, "the evidence log for call %r changed since "
                                 "this queue was rendered; reload the review "
                                 "queue and label again" % subject)
    by_rubric = {item["rubric_id"]: item for item in call["flagged"]}
    rubric_id = str(rubric or "").strip()
    if rubric_id not in by_rubric:
        raise ReviewRefused(400, "rubric must be one of the kinds that "
                                 "flagged call %r: %s (got %r)"
                            % (subject, ", ".join(sorted(by_rubric)), rubric))
    try:
        record = _rl.make_label(
            workspace=workspace, subject=subject, rubric_id=rubric_id,
            label=label, reviewer=reviewer, note=note,
            automated_verdict="fail", automated_source=AUTOMATED_SOURCE,
            candidate_count=by_rubric[rubric_id]["candidate_count"],
            evidence_sha256=call["evidence_sha256"],
            scorer_version=call["scorer_version"],
            config_sha256=call["config_sha256"], now=now)
    except ValueError as exc:
        raise ReviewRefused(400, str(exc)) from exc
    try:
        path = _rl.write_label(labels_dir, record)
    except FileExistsError:
        raise ReviewRefused(409, "an identical label (same reviewer, rubric, "
                                 "decision, and second) is already recorded "
                                 "as %s" % record["label_id"]) from None
    return {
        "view": "review_label",
        "workspace": workspace,
        "label": record,
        "path": path,
        "labels_dir": labels_dir,
    }
