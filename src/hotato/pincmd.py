"""``hotato pin <autopsy-ref>``: the graduation bridge from autopsy to CI.

An autopsy prints content-derived incident ids (``apx-<12hex>#<rank>``);
``hotato pin`` turns one of them into a portable ``.hotato`` failure
contract by delegating to the EXISTING contract machinery
(:func:`hotato.contract.create_contract` on the recording at the incident's
onset) -- no contract-minting logic lives here, exactly like the console's
pin route delegates to the fleet machinery.

Ref forms:

  apx-<12hex>#<rank>   one specific incident (the rank the autopsy printed)
  apx-<12hex>          the call's top critical barge-in or talk-over

Resolution is offline, from the autopsy envelope ``hotato check`` /
``hotato scan`` persisted (``autopsy-<id>.json`` under ``./hotato-output/``,
or ``--from DIR``). Fail-closed identity check before delegating: the
envelope names the source recording, and the CURRENT file's bytes must
still hash to the pinned autopsy id -- a recording that changed on disk
since the autopsy refuses rather than pinning a different moment.

The incident kind maps to the contract's expect decision the way the
console pin path labels a caught moment: a BARGE-IN or TALK-OVER incident
pins ``--expect yield`` (the caller held the floor; the agent's job was to
yield) unless the human passes ``--expect hold`` (the agent was right to
keep talking -- the human's call, exactly like the console form). The
other incident kinds carry no yield/hold floor-holding decision:

  * a mono-derived incident refuses -- a contract requires the two-channel
    deterministic path (caller and agent on separate channels);
  * DEAD AIR / LATENCY SPIKE are silence-timing measurements with no
    caller onset where the agent held or ceded the floor;
  * ECHO SUSPECTED is a caveat about leaked agent audio, not a turn-taking
    event.

Every refusal -- a malformed ref, an unknown id, a rank out of range, a
missing or changed source file, a mono-derived incident, a kind with no
decision to pin -- raises ``ValueError`` (CLI exit 2) with the reason and
leaves no artifact (``create_contract`` itself is atomic, so a downstream
refusal cannot leave a partial bundle either).
"""

from __future__ import annotations

import json
import os
import re
from typing import Optional

from . import autopsy as _autopsy
from . import incident_actions as _rule
from . import trust as _trust
from ._advice import quote_path
from ._engine.score import ScoreConfig as _ScoreConfig
from .errors import open_regular as _open_regular

__all__ = [
    "DEFAULT_FROM_DIR",
    "DEFAULT_OUT_DIR",
    "parse_pin_ref",
    "run_pin",
    "render_text",
]

DEFAULT_FROM_DIR = _autopsy.OUT_DIR
DEFAULT_OUT_DIR = "contracts"

# Timing limits a pin saves into the contract (yield contracts only), so a
# very late yield fails instead of passing. Derived from the scorer's own
# policy constant: the scorer looks for a yield for ``max_search_sec`` (3.0 s)
# after the caller takes the floor, and a pin allows half of that. Override
# per pin with --max-time-to-yield / --max-talk-over; docs/CONTRACTS.md.
DEFAULT_MAX_TIME_TO_YIELD_SEC = _ScoreConfig().max_search_sec / 2.0
DEFAULT_MAX_TALK_OVER_SEC = DEFAULT_MAX_TIME_TO_YIELD_SEC

# The agent target for your own agent; the pin hint shows the bundled stand-in
# (hotato.demo_agent) so the first command it prints actually runs.
REPLAY_AGENT_PLACEHOLDER = "cmd:<command speaking hotato.replay.v1>"

_REF_RE = re.compile(r"^(apx-[0-9a-f]{12})(?:#([0-9]+))?$")

def parse_pin_ref(ref: str):
    """Split an autopsy ref into ``(autopsy_id, rank_or_None)``. ``rank`` is
    1-based (the rank the autopsy output printed); ``None`` selects the
    call's top critical barge-in or talk-over. A malformed ref raises ValueError."""
    m = _REF_RE.match((ref or "").strip())
    if not m:
        raise ValueError(
            f"{ref!r} is not an autopsy ref; use apx-<12hex>#<rank> for one "
            "incident or apx-<12hex> for the call's top critical barge-in or talk-over "
            "(the ids hotato check prints on its pin: line)"
        )
    rank = int(m.group(2)) if m.group(2) else None
    if rank is not None and rank < 1:
        raise ValueError(
            f"incident ranks start at 1 (got {ref!r}); #1 is the top-ranked "
            "incident, the same rank the autopsy output shows"
        )
    return m.group(1), rank


def _load_envelope(apx: str, rank: Optional[int], from_dir: str) -> dict:
    env_path = os.path.join(from_dir, f"autopsy-{apx}.json")
    if not os.path.isfile(env_path):
        # Without its rank the id means the top critical one, maybe another.
        ref = apx if rank is None else f"{apx}#{rank}"
        raise ValueError(
            f"unknown autopsy id {apx}: it is not in {from_dir!r}. hotato check "
            "saves each finding in hotato-output/ inside the folder where you "
            "ran it. Run pin from that folder, or type: "
            f"hotato pin {ref} --from PATH-TO-THAT-FOLDER/hotato-output\n"
            "No finding yet? Run: hotato check RECORDING"
        )
    try:
        with _open_regular(env_path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"the autopsy envelope {env_path!r} is not readable JSON "
            f"({exc}); re-run hotato check on the recording to rewrite it"
        ) from exc
    if (not isinstance(doc, dict) or doc.get("kind") != "autopsy"
            or doc.get("id") != apx
            or not isinstance(doc.get("incidents"), list)):
        raise ValueError(
            f"{env_path!r} is not the autopsy envelope for {apx}; re-run "
            "hotato check on the recording to rewrite it"
        )
    return doc


def _incident_of(doc: dict, inc: dict) -> "_rule.Incident":
    """The shared rule's view of one stored incident."""
    mapping = doc.get("channel_mapping") or {}
    return _rule.normalize(
        inc,
        caller_channel=mapping.get("caller_channel"),
        agent_channel=mapping.get("agent_channel"),
        source_digest=str(doc.get("id") or ""),
        two_channel=bool(doc.get("mode") == "stereo" and inc.get("two_channel", True) and inc.get("scan_kind")),
    )


def _eligible_refs(doc: dict, apx: str) -> list:
    return [f"{apx}#{int(i['rank'])}" for i in doc["incidents"]
            if _rule.eligible_actions(_incident_of(doc, i))]


def _resolve_incident(doc: dict, apx: str, rank: Optional[int]) -> dict:
    incidents = doc["incidents"]
    if not incidents:
        raise ValueError(
            f"{apx} recorded 0 incidents; there is nothing to pin"
        )
    if rank is None:
        pinnable = [i for i in incidents
                    if _rule.eligible_actions(_incident_of(doc, i))]
        for inc in pinnable:
            if inc.get("severity") == "CRITICAL":
                return inc
        crit = [i for i in incidents if i.get("severity") == "CRITICAL"]
        refs = _eligible_refs(doc, apx)
        if refs:
            raise ValueError(
                f"{apx} has no critical barge-in or talk-over to pin; the "
                f"rows that can be pinned are: {', '.join(refs)}")
        # No eligible row: give the same refusal as an explicit selection.
        _rule.check_action(_incident_of(doc, (crit or incidents)[0]))
    if rank > len(incidents):
        raise ValueError(
            f"incident rank {rank} is out of range: {apx} recorded "
            f"{len(incidents)} incident{'s' if len(incidents) != 1 else ''}, "
            f"numbered 1..{len(incidents)} in rank order"
        )
    matches = [i for i in incidents if i.get("rank") == rank]
    if len(matches) != 1:
        raise ValueError(f"missing or duplicate incident rank {rank}; re-run hotato check")
    return matches[0]


def pin_limits(chosen, max_time_to_yield_sec, max_talk_over_sec):
    """Apply the public pin defaults to either form of incident ref."""
    if chosen == "yield":
        if max_time_to_yield_sec is None:
            max_time_to_yield_sec = DEFAULT_MAX_TIME_TO_YIELD_SEC
        if max_talk_over_sec is None:
            max_talk_over_sec = DEFAULT_MAX_TALK_OVER_SEC
        for flag, val in (("--max-time-to-yield", max_time_to_yield_sec),
                          ("--max-talk-over", max_talk_over_sec)):
            if not (val > 0):
                raise ValueError(f"{flag} must be a positive number of seconds")
    elif max_time_to_yield_sec is not None or max_talk_over_sec is not None:
        raise ValueError("--max-time-to-yield and --max-talk-over bound a "
                         "yield; they do not apply to --expect hold")

    return max_time_to_yield_sec, max_talk_over_sec


def run_pin(
    ref: str,
    *,
    from_dir: str = DEFAULT_FROM_DIR,
    out_dir: str = DEFAULT_OUT_DIR,
    expect: Optional[str] = None,
    contract_id: Optional[str] = None,
    reviewer: Optional[str] = None,
    force: bool = False,
    max_time_to_yield_sec: Optional[float] = None,
    max_talk_over_sec: Optional[float] = None,
) -> dict:
    """Resolve ``ref`` against the stored autopsy envelope, re-check the
    source recording's bytes against the content-derived id, and delegate
    the mint to :func:`hotato.contract.create_contract` at the incident's
    onset. Returns the ``create_contract`` result plus a ``pin`` block and
    the ``prove`` command hint. Raises ``ValueError`` (CLI exit 2) on every
    refusal, leaving no artifact."""
    from . import contract as _contract

    apx, rank = parse_pin_ref(ref)
    doc = _load_envelope(apx, rank, from_dir)
    inc = _resolve_incident(doc, apx, rank)
    rank = int(inc["rank"])

    sel = _incident_of(doc, inc)
    # the one rule: a barge-in or talk-over only (a refusal names the rows
    # that can be pinned)
    chosen = _rule.check_action(sel, "pin", expect,
                                _eligible_refs(doc, apx))

    source_path = _autopsy.local_source(doc, os.path.join(from_dir, f"autopsy-{apx}.json"))
    if not source_path:
        raise ValueError(
            f"no readable local source sidecar for {apx}; re-run "
            "hotato check on the recording to rewrite it, then pin again"
        )
    if not os.path.isfile(source_path):
        raise ValueError(
            f"the source recording {source_path!r} named by the {apx} "
            "envelope is not a file on this machine; restore it (or re-run "
            "hotato check where the recording lives) and pin again"
        )
    mapping = doc.get("channel_mapping") or {}
    caller_ch = mapping.get("caller_channel")
    caller_ch = 0 if caller_ch is None else int(caller_ch)
    agent_ch = mapping.get("agent_channel")
    agent_ch = (0 if caller_ch == 1 else 1) if agent_ch is None else int(agent_ch)
    if _autopsy.autopsy_id(source_path, caller_ch, doc.get("min_gap_sec", 2.0)) != apx:
        raise ValueError(
            f"the recording {source_path!r} changed since the autopsy: its "
            f"bytes no longer hash to {apx}, so this pin would bind a "
            "different call. Re-run hotato check on the recording and pin "
            "from the fresh output."
        )
    # Re-derive input health from the recording itself, not from the stored
    # envelope: an envelope written by an older hotato (before the front door
    # gated on it) carries incidents from a recording the gate rejects, and a
    # contract minted from one turns CI red over an export defect. `pin` is
    # the one create_contract caller that always holds the WHOLE recording
    # (create's own source-side check is separation-only, because its other
    # callers hand it short clips), so the full input-health gate belongs
    # here -- on the same bytes the content-derived id was just verified
    # against.
    trust_rep = _trust.trust_report(
        source_path, caller_channel=caller_ch, agent_channel=agent_ch)
    if not trust_rep.get("scorable"):
        raise ValueError(_trust.not_scorable_message(source_path, trust_rep))

    scan_kind = inc["scan_kind"]

    max_time_to_yield_sec, max_talk_over_sec = pin_limits(
        chosen, max_time_to_yield_sec, max_talk_over_sec)

    cid = contract_id or f"pin-{apx[4:]}-{rank}-{inc['kind_key']}"
    result = _contract.create_contract(
        stereo=source_path,
        onset_sec=float(inc["t_sec"]),
        expect=chosen,
        contract_id=cid,
        out_dir=out_dir,
        candidate_ref=f"{apx}#{rank}",
        candidate_kind=scan_kind,
        caller_channel=caller_ch,
        agent_channel=agent_ch,
        max_time_to_yield_sec=max_time_to_yield_sec,
        max_talk_over_sec=max_talk_over_sec,
        confirm_channels=mapping.get("source") == "flag",
        reviewer_principal=reviewer,
        force=force,
    )
    result["pin"] = {
        "ref": f"{apx}#{rank}",
        "autopsy_id": apx,
        "rank": rank,
        "incident_kind": inc["kind"],
        "scan_kind": scan_kind,
        "t_sec": inc["t_sec"],
        "source": doc.get("source") or os.path.basename(source_path),
        "expect": chosen,
        "expect_source": "--expect" if expect else "incident kind",
        "max_time_to_yield_sec": max_time_to_yield_sec,
        "max_talk_over_sec": max_talk_over_sec,
        # what check printed for this moment, kept beside the contract's own
        # measurement so the two numbers are never read as a disagreement
        "check_overlap_sec": (inc.get("measurements") or {}).get("overlap_sec"),
    }
    result["prove"] = f"hotato prove --contracts {quote_path(out_dir)}"
    result["prove_replay"] = f"{result['prove']} --replay-agent demo"
    return result


def _measure_note(result: dict) -> list:
    """One line when check's overlap and the contract's talk-over differ for
    the same moment. They are two measurements, not a disagreement: check
    counts the overlap inside the caller's own burst of speech; the contract
    counts talk-over from the caller's onset to the agent's yield (or the end
    of the search window), and that is the number prove re-checks."""
    check = (result.get("pin") or {}).get("check_overlap_sec")
    meas = (result.get("contract") or {}).get("measurement") or {}
    talk = meas.get("talk_over_sec")
    if check is None or talk is None or not meas.get("scorable", True):
        return []
    # Whenever the two printed numbers differ, the reason stands beside them:
    # in a few words when they are the same moment read to a different window
    # edge (within 0.1 s), as a note when they are further apart.
    if f"{float(check):.2f}" == f"{float(talk):.2f}":
        return []
    if abs(float(check) - float(talk)) < 0.1:
        return [f"            (check's {float(check):.2f}s is the overlap inside "
                f"the caller's speech; this {float(talk):.2f}s runs to the "
                "agent's yield or the window end)"]
    return [f"  note:     check's overlap={float(check):.2f}s counts only the "
            "overlap inside the caller's burst; talk_over (above) runs from "
            "the caller's onset to the agent's yield or the window end, and "
            "is the number prove re-checks"]


def _with_measure_note(text: str, result: dict) -> str:
    """The create text with the check-vs-contract note right under its
    ``measured:`` line (or at the end when there is no such line)."""
    note = _measure_note(result)
    if not note:
        return text
    lines = text.split("\n")
    at = next((i + 1 for i, ln in enumerate(lines)
               if ln.startswith("  measured:")), len(lines))
    return "\n".join(lines[:at] + note + lines[at:])


def _plain_kind(kind: str, measurement: dict) -> str:
    if kind == "BARGE-IN" and measurement.get("did_yield"):
        return "Stopped after the caller cut in (barge-in)"
    return {"BARGE-IN": "Did not stop when interrupted (barge-in)",
            "TALK-OVER": "Started before the caller finished (talk-over)"
            }.get(kind, kind)


def _strip_next(text: str) -> str:
    """Drop the create text's trailing ``next:`` block; ``pin`` closes with its
    own next step (replay)."""
    head, sep, _ = text.rpartition("\nnext:")
    return head if sep else text


def render_text(result: dict) -> str:
    from . import contract as _contract

    pin = result["pin"]
    lines = [
        f"hotato pin: {pin['ref']} -> {_plain_kind(pin['incident_kind'], result['contract']['measurement'])} at "
        f"t={pin['t_sec']:.2f}s in {pin['source']}",
        f"  expect: {pin['expect']} "
        + ("(your --expect)" if pin["expect_source"] == "--expect"
           else "(from the incident kind; pass --expect yield|hold to "
                "decide yourself)"),
        *([f"  limits:   yield within {pin['max_time_to_yield_sec']:g} s, "
           f"talk-over at most {pin['max_talk_over_sec']:g} s "
           "(--max-time-to-yield / --max-talk-over to change)"]
          if pin.get("max_time_to_yield_sec") is not None else []),
        _with_measure_note(_strip_next(_contract.render_create_text(result)),
                           result),
        "",
        "To test your agent, replay: hotato prove --contracts "
        f"{quote_path(os.path.dirname(result['dir'].rstrip('/')) or '.')} "
        "--replay-agent 'cmd:<your agent>'",
        "(plain `hotato prove --contracts ...` only re-scores this stored "
        "clip; it does not run your agent)",
        "try it with the bundled stand-in agent (it yields):",
        f"  {result['prove_replay']}",
        "for your own agent, use the cmd: form above: "
        "https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md",
    ]
    return "\n".join(lines)


def render_brief(result: dict) -> str:
    """``pin --brief``: the contract folder, what it expects, and whether the
    pinned call passes it now (a pinned bad call fails until the fix)."""
    m = result["contract"]["measurement"]
    expect = result["contract"]["label"]["expected_behavior"]
    if not m["scorable"]:
        state = "not scorable"
    else:
        state = "clip within limits" if m["passed"] else "fails now"
    return f"pinned: {result['dir']}  (expect {expect}, {state})"
