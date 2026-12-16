"""One counting rule for the issues page and the reports.

A fault is counted out of the calls where that fault COULD be measured, never
out of every call that merely has no error. The rule is timing.py's own
(``build``, ``call_timing`` and ``failed``), not a new one:

  talk-over, missed interruption   need a two-channel call (the block's count is
                                   None for a one-channel or unknown call)
  slow reply                       needs measured replies (a recording was
                                   measured), or a latency spike already found
  long silence (dead air)          needs only the call's incidents, so every
                                   call whose recording could be read

A call whose recording could not be read is measurable for nothing. A fault
found in a call is always countable there. :func:`judge` is the one function
both pages call; :class:`Tally` holds the counts and :func:`of_text` says them.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import timing

SCAN_LIMIT = 100000


class Row(NamedTuple):
    pk: str
    call_id: str
    stack: str
    agent_id: Optional[str]
    ts: dt.datetime
    unreadable: bool                # the recording could not be read at all
    measured: FrozenSet[str]        # the faults that could be measured on this call
    found: FrozenSet[str]           # the faults found (always a subset of measured)
    incidents: Tuple[Any, ...] = ()  # the stored incidents, kept only when faulty_only


def judge(call: Any) -> Tuple[bool, FrozenSet[str], FrozenSet[str]]:
    """(unreadable, faults measurable, faults found) of one stored call. ``call``
    needs ``timeline``, ``incidents``, ``score`` and ``duration_s``."""
    if timing.failed(call):
        return True, frozenset(), frozenset()
    block = timing.call_timing(call)
    found = frozenset(f for f, n in (block.get("faults") or {}).items() if n)
    can = set(timing.FAULTS)
    if block.get("talk_over_count") is None:
        can -= {timing.TALK_OVER, timing.MISSED}
    if block.get("replies") is None and timing.SLOW not in found:
        can.discard(timing.SLOW)
    return False, frozenset(can), found


def rows(db: DbSession, pid: str, *, start: Optional[dt.datetime] = None,
         end: Optional[dt.datetime] = None, agents: Sequence[str] = (),
         faulty_only: bool = False, newest_first: bool = True,
         limit: int = SCAN_LIMIT) -> Iterator[Row]:
    """Every call of the project in [start, end), judged. Only the columns the
    rule reads are loaded (not the two-track timeline)."""
    tl = m.Call.timeline
    q = select(m.Call.id, m.Call.call_id, m.Call.stack, m.Call.agent_id, m.Call.ts,
               m.Call.score, m.Call.duration_s, m.Call.incidents, tl["timing"],
               tl[("timing_error", "schema")].as_string()).where(m.Call.project_id == pid)
    if start is not None:
        q = q.where(m.Call.ts >= start)
    if end is not None:
        q = q.where(m.Call.ts < end)
    if agents:
        q = q.where(m.Call.agent_id.in_(list(agents)))
    if faulty_only:
        q = q.where(m.Call.n_incidents > 0)
    q = q.order_by(m.Call.ts.desc() if newest_first else m.Call.ts, m.Call.id).limit(limit)
    for pk, call_id, stack, aid, ts, score, dur, incs, blk, err in db.execute(q):
        tline: Dict[str, Any] = {}
        if isinstance(blk, dict):
            tline["timing"] = blk
        if err:
            tline["timing_error"] = {"schema": err}
        call = SimpleNamespace(timeline=tline, incidents=incs or [], score=score, duration_s=dur)
        bad, can, found = judge(call)
        yield Row(pk, call_id, stack, aid, ts, bad, can, found & can,
                  tuple(incs or ()) if faulty_only else ())


class Tally:
    """Counts over a set of calls: how many, how many unreadable, and per fault
    the calls where it could be measured and the calls where it was found."""

    def __init__(self) -> None:
        self.calls = 0
        self.unreadable = 0
        self.can: Dict[str, int] = {f: 0 for f in timing.FAULTS}
        self.found: Dict[str, int] = {f: 0 for f in timing.FAULTS}

    def add(self, row: Row) -> None:
        self.calls += 1
        self.unreadable += row.unreadable
        for f in row.measured:
            self.can[f] += 1
        for f in row.found:
            self.found[f] += 1

    def cannot(self, fault: str) -> int:
        """Calls where this fault could not be measured."""
        return self.calls - self.can[fault]


def _calls(n: int) -> str:
    return f"{n} call{'' if n == 1 else 's'}"


def of_text(found: int, can: int) -> str:
    """"3 of 120 calls where this can be measured", or "not measured" when no
    call could measure it (never a 0 for something not measured)."""
    if not can:
        return "not measured"
    return f"{found} of {can} call{'' if can == 1 else 's'} where this can be measured"


def unmeasured_text(n: int) -> str:
    return f"could not be measured on {_calls(n)}"


def gaps(t: Tally) -> List[Dict[str, Any]]:
    """The faults some call could not measure: [{"fault", "calls"}]."""
    return [{"fault": f, "calls": t.cannot(f)} for f in timing.FAULTS if t.cannot(f)]
