"""Proof sprint fulfilment, every 15 minutes: score each order whose uploads are complete
(the buyer pressed done, or no new file for SPRINT_IDLE_MIN minutes), stage the report and
the CI gate under orders/<id>/review/, and raise the lane alert sprint_ready_for_review.
A person then reviews and runs `hotato-billing sprint release <id> --reviewer NAME`.

DRY_RUN=1: lists what it would score, writes nothing. Kill switch: flags/billing-kill.
Env: STATE_BUCKET (orders), SPRINT_BUCKET (recordings and deliverables).
"""
import datetime as dt
import os
import tempfile

import common
from billing import blobs as blobs_mod
from billing import fulfil, sprint

MAX_PER_RUN = 3
FROM_STATE = {"done": "uploaded", "idle": "awaiting_upload", "stale": "scoring"}


def run(store, rec, blobs=None, build=fulfil.build):
    if store.exists("flags/billing-kill"):
        return {"skipped": "billing kill switch"}
    blobs = blobs or blobs_mod.from_env()
    idle = int(os.environ.get("SPRINT_IDLE_MIN", "120")) * 60
    todo = sprint.ready(store, blobs, idle)
    if not todo:
        return {"skipped": "no order ready"}
    if common.dry_run():
        return {"dry_run": True, "would_score": todo}
    done = []
    for sid, reason in todo[:MAX_PER_RUN]:
        try:
            # Claim only from the state ready() saw, so two overlapping runs never both score it.
            # An idle order (Done never pressed) gets its upload manifest here, as Done would.
            pin = {}
            if not (store.get_json(sprint.order_key(sid)) or {}).get("files"):
                pin["files"] = sprint.manifest(blobs, sid)
            order = sprint.transition(store, sid, (FROM_STATE[reason],), status="scoring",
                                      scoring_started=dt.datetime.now(dt.timezone.utc).isoformat(),
                                      **pin)
        except sprint.Refused:
            continue  # someone else moved it
        try:
            with tempfile.TemporaryDirectory(prefix="sprint-") as wd:
                summary = build(blobs, order, wd)
            sprint.transition(store, sid, ("scoring",), status="review", summary=summary,
                              review_at=dt.datetime.now(dt.timezone.utc).isoformat())
            common.alert("sprint_ready_for_review", "WARNING",
                         f"sprint {sid} ready for review: {summary.get('calls_scanned')} calls, "
                         f"{summary.get('moments')} moments, {len(summary.get('contracts', []))} "
                         f"contracts. Review: hotato-billing sprint show {sid} --out DIR; release: "
                         f"hotato-billing sprint release {sid} --reviewer NAME")
            done.append({"order": sid, "reason": reason, "status": "review"})
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"[:400]
            sprint.transition(store, sid, ("scoring",), status="needs_attention", attention=msg)
            common.alert("sprint_fulfil_failed", "ERROR", f"sprint {sid}: {msg}")
            done.append({"order": sid, "reason": reason, "status": "needs_attention"})
    return {"orders": done}


if __name__ == "__main__":
    common.main_guard("sprint-fulfil", run)
