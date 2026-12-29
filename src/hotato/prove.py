"""``hotato prove``: compose the evidence lanes you already ran into ONE
portable, content-addressed proof whose CLAIM SCOPE states exactly what it establishes.

It adds no new scoring engine: every number here is one existing command
already measures -- ``hotato contract verify`` (the contracts lane, via
:func:`hotato.contract.verify_contracts`), ``hotato suite run`` (the suite
lane, via :func:`hotato.suite_run.run_suite`), ``hotato verify`` (the
before/after lane, via :func:`hotato.verify.verify_sides`), and ``hotato
gauntlet`` (the bundled stress suite, via
:func:`hotato.gauntlet.run_gauntlet`). :func:`run_prove` imports and calls the
same module functions those commands dispatch to; it never recomputes or
re-implements a verdict.

The optional ``variants`` lane (``--variants N``, with ``--contracts`` and
``--replay-agent``) replays N caller-timing variants built from each pinned
call (:mod:`hotato.variants`). Its counts are ``variants``, ``scored``,
``held``, ``failed`` and ``not_scorable``; it fails only on a scored variant
that did not hold, and a variant the scorer could not judge is not a failure
(docs/REPLAY.md).

The verdict is FAIL-CLOSED:

* ``pass`` -- EVERY activated lane passed. This is the only exit-0 outcome.
* ``fail`` -- any lane failed or regressed.
* ``inconclusive`` -- no lane failed, but at least one refused its input or
  came back inconclusive (a below ``--min-n`` battery, an unusable contracts
  directory). Exits non-zero, so CI never reads "could not tell" as green.
* Zero activated lanes is a usage error (exit 2): a proof of nothing is
  refused, not an empty pass.

Share-safe by construction: the proof carries verdicts, counts, timings, relative
input names, and sha256 digests only -- no transcript text, no audio bytes,
no absolute path, no environment value. ``content_id`` is a full content
address (the failure-record pattern): sha256 over the canonical proof JSON
without the ``content_id`` field, so the same inputs under a pinned
``SOURCE_DATE_EPOCH`` regenerate the same bytes and the same address.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import textwrap
from typing import Any, Dict, List, Optional

from . import __version__
from . import evidence_mode as _em
from .errors import open_regular

__all__ = [
    "SCHEMA_VERSION",
    "LANES",
    "run_prove",
    "compute_content_id",
    "serialize",
    "render_text",
    "render_md",
    "render_junit",
]

SCHEMA_VERSION = "hotato.proof.v1"

# The fixed lane order (activated lanes appear in this order in ``lanes``).
LANES = ("contracts", "variants", "suite", "verify", "gauntlet")

VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
VERDICT_INCONCLUSIVE = "inconclusive"
VERDICT_REFUSED = "refused"

# =========================================================================
# claim scope + evidence authority: exactly what the proof establishes, and
# on what strength of evidence. Both fail DOWN -- the proof may never claim
# more than the activated lanes actually support.
# =========================================================================

# claim_scope, weakest -> strongest. The proof's scope is the STRONGEST scope
# any activated lane supports, where each lane's own scope is already capped
# by the evidence it holds (the before/after lane cannot reach a candidate or
# deployed revision without the candidate identity bound alongside it).
SCOPE_CAPTURED_EVIDENCE = "captured_evidence"   # re-measures stored evidence
SCOPE_TEST_SUITE = "test_suite"                 # a suite/battery executed
SCOPE_CANDIDATE_REVISION = "candidate_revision"  # bound candidate identity
SCOPE_DEPLOYED_REVISION = "deployed_revision"    # bound + a deployment id
CLAIM_SCOPES = (
    SCOPE_CAPTURED_EVIDENCE,
    SCOPE_TEST_SUITE,
    SCOPE_CANDIDATE_REVISION,
    SCOPE_DEPLOYED_REVISION,
)

# The base scope each lane can support on its own evidence. The before/after
# (``verify``) lane is elevated above ``test_suite`` only when the caller also
# grounds the candidate identity (see :func:`_lane_claim_scope`).
_LANE_BASE_SCOPE = {
    "contracts": SCOPE_CAPTURED_EVIDENCE,
    "variants": SCOPE_TEST_SUITE,
    "suite": SCOPE_TEST_SUITE,
    "verify": SCOPE_TEST_SUITE,
    "gauntlet": SCOPE_TEST_SUITE,
}

# evidence_authority, weakest -> strongest. This release ships only the two
# lower rungs: every current lane scores deterministically, so it is
# ``measured``; a future asserted-only lane would be ``asserted``. The upper
# rungs (paired / runner_authenticated / organization_signed /
# independently_attested) are NOT claimable yet and are never emitted.
AUTHORITY_ASSERTED = "asserted"
AUTHORITY_MEASURED = "measured"
AUTHORITY_PAIRED = "paired"
AUTHORITY_RUNNER_AUTHENTICATED = "runner_authenticated"
AUTHORITY_ORGANIZATION_SIGNED = "organization_signed"
AUTHORITY_INDEPENDENTLY_ATTESTED = "independently_attested"
EVIDENCE_AUTHORITIES = (
    AUTHORITY_ASSERTED,
    AUTHORITY_MEASURED,
    AUTHORITY_PAIRED,
    AUTHORITY_RUNNER_AUTHENTICATED,
    AUTHORITY_ORGANIZATION_SIGNED,
    AUTHORITY_INDEPENDENTLY_ATTESTED,
)

# Every lane in this release scores deterministically -- it MEASURES its
# verdict rather than asserting it.
_MEASURING_LANES = frozenset(LANES)

# Human-facing claim-scope titles for the rendered headline.
SCOPE_TITLE = {
    SCOPE_CAPTURED_EVIDENCE: "Captured Evidence",
    SCOPE_TEST_SUITE: "Test Suite",
    SCOPE_CANDIDATE_REVISION: "Candidate Revision",
    SCOPE_DEPLOYED_REVISION: "Deployed Revision",
}

# The one-line description of what a PASS at each scope establishes.
_SCOPE_PASS_SUBLINE = {
    SCOPE_CAPTURED_EVIDENCE: "All stored contracts re-measured successfully "
                             "under their pinned policies.",
    SCOPE_TEST_SUITE: "A test suite executed and every activated lane passed.",
    SCOPE_CANDIDATE_REVISION: "The bound candidate revision passed every "
                              "activated lane.",
    SCOPE_DEPLOYED_REVISION: "The deployed revision passed every activated "
                             "lane.",
}


def _lane_claim_scope(lane_name: str, *, candidate_bound: bool,
                      deployment_bound: bool, replayed: bool = False) -> str:
    """The scope a single activated lane supports, given whether the caller
    grounded a candidate revision (config hash + provider) and, on top of
    that, a deployment id. Only the before/after lane can be elevated; every
    other lane keeps its base scope."""
    if lane_name == "verify" and candidate_bound:
        return SCOPE_DEPLOYED_REVISION if deployment_bound \
            else SCOPE_CANDIDATE_REVISION
    if lane_name == "contracts" and replayed:
        # The replay lane ran the pinned caller against the agent under test:
        # an executed test, not a re-measure of stored evidence.
        return SCOPE_TEST_SUITE
    return _LANE_BASE_SCOPE[lane_name]


def _derive_claim_scope(lanes: List[Dict[str, Any]], *,
                        candidate_bound: bool,
                        deployment_bound: bool) -> str:
    """The proof's overall claim scope: the STRONGEST scope any activated lane
    supports on its own capped evidence. Contracts-only stays
    ``captured_evidence`` (adding nothing cannot elevate it); a suite or
    gauntlet lane establishes that a ``test_suite`` ran; the before/after lane
    reaches a candidate or deployed revision only with the identity bound."""
    scopes = [
        _lane_claim_scope(entry["lane"], candidate_bound=candidate_bound,
                          deployment_bound=deployment_bound,
                          replayed=entry.get("mode") == "replay")
        for entry in lanes
    ]
    return max(scopes, key=CLAIM_SCOPES.index)


def _derive_evidence_authority(lanes: List[Dict[str, Any]]) -> str:
    """The strength of the evidence under the claim. Every lane in this
    release measures deterministically, so any activated lane yields
    ``measured``; the paired / signed / attested rungs are not claimable yet
    and a candidate binding does NOT raise this to ``runner_authenticated``
    (the runner is not authenticated in this release)."""
    if any(entry["lane"] in _MEASURING_LANES for entry in lanes):
        return AUTHORITY_MEASURED
    return AUTHORITY_ASSERTED

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCONCLUSIVE = 2

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")


# =========================================================================
# canonical JSON + content address (the failure_record.py pattern)
# =========================================================================

def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")


def _digest_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def compute_content_id(proof: Dict[str, Any]) -> str:
    """The proof's content address: sha256 over the canonical JSON of every
    field EXCEPT ``content_id`` itself (sorted keys, no insignificant
    whitespace, UTF-8, finite numbers only)."""
    identity = {k: v for k, v in proof.items() if k != "content_id"}
    return _digest_bytes(_canonical_json_bytes(identity))


def serialize(proof: Dict[str, Any]) -> str:
    """The single proof.json serialization: deterministic (sorted keys,
    2-space indent, trailing newline) so the same proof dict always writes
    the same bytes."""
    return json.dumps(
        proof, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False,
    ) + "\n"


# =========================================================================
# share-safe input evidence: relative name + sha256 of the file / the
# directory's own manifest (relative paths + per-file digests)
# =========================================================================

def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open_regular(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def _dir_manifest_digest(path: str) -> str:
    """Digest of the directory's manifest: the sorted list of
    ``{path: <relative, forward-slash>, sha256: <file digest>}`` rows,
    canonically serialized. Only the digest ships; the manifest (which
    contains only relative paths) is not embedded."""
    rows = []
    for base, _dirs, files in os.walk(path):
        for fname in files:
            full = os.path.join(base, fname)
            rel = os.path.relpath(full, path).replace(os.sep, "/")
            rows.append({"path": rel, "sha256": _file_sha256(full)})
    rows.sort(key=lambda r: r["path"])
    return _digest_bytes(_canonical_json_bytes(rows))


def _input_evidence(path: str) -> Dict[str, Any]:
    """One evidence entry for a lane input: the input's RELATIVE name (its
    basename -- never the absolute path) plus the sha256 digest of the file,
    or of the directory's manifest. A missing input carries a null digest;
    the lane's own refusal states why."""
    name = os.path.basename(os.path.normpath(path)) or "input"
    digest: Optional[str] = None
    try:
        if os.path.isdir(path):
            digest = _dir_manifest_digest(path)
        elif os.path.isfile(path):
            digest = _file_sha256(path)
    except OSError:
        digest = None
    return {"input": name, "digest": digest}


# =========================================================================
# the four lanes -- each one calls the EXISTING module function the CLI
# already dispatches to, and projects verdict + native counts only
# =========================================================================

def _lane(lane: str, verdict: str, counts: Dict[str, Any],
          evidence: List[Dict[str, Any]],
          refusal: Optional[str] = None) -> Dict[str, Any]:
    entry = {"lane": lane, "verdict": verdict, "counts": counts,
             "evidence": evidence}
    if refusal is not None:
        entry["refusal"] = refusal
    return entry


def _replay_issue(row: dict) -> str:
    """Never copy agent stderr, target details or free text into a proof."""
    error = (row.get("replay") or {}).get("error")
    if error:
        from .replay import public_error
        return public_error(error)
    if "not talking at the caller onset" in (row.get("not_scorable_reason") or ""):
        return "not scorable: agent not talking at caller onset; start it mid-answer"
    return "not scorable: check the caller onset and channel mapping"


def _contract_failure(counts: dict, rows: List[dict]) -> Optional[str]:
    """Why the contracts failed, in one share-safe sentence: fixed words and
    numbers, never a bundle name or a verifier's free text. Several contracts can
    fail for different reasons, so a reason is only given for "one of them"."""
    n, failed, changed = counts["contracts"], counts["failed"], counts["tampered"]
    others = [r for r in rows if r.get("passed") is False and not r.get("signal_issue")
              and r.get("authenticity") != "tampered"]
    detail, plain = None, True
    if others:
        # A second overlap first (its other timings look like a clean stop),
        # then the longest talk-over, then the longest wait to yield.
        worst = max(others, key=lambda r: (_timed(r),) + tuple(
            r["measurement"].get(k) or 0 for k in
            ("resumed_overlap_sec", "talk_over_sec", "seconds_to_yield")))
        m = worst["measurement"]
        if _timed(worst):
            hold = worst.get("expect") == "hold" and m["did_yield"]
            # A stop after 0 s is no stop: the agent was silent at the saved time.
            silent = (hold and m.get("resumed_overlap_sec") is None
                      and m.get("seconds_to_yield") == 0)
            detail = ("expected hold (keep talking); " if hold else "") + (
                "agent not talking at the saved caller time" if silent
                else measurement_line(m))
            plain = not hold and m.get("resumed_overlap_sec") is None
        elif not worst.get("verdict_eligible", True):
            detail = "channel mapping unconfirmed (refused)"
        else:
            detail = _replay_issue(worst)
    if n == 1:
        # A plain failed yield says enough in its own timing line.
        return ("contract changed after pinning (tampered)" if changed
                else None if plain else detail)
    # `failed` leaves out calls that were not judged, a changed one among them too.
    unsure = any(r.get("signal_issue") and r.get("authenticity") == "tampered" for r in rows)
    text = f"{failed} of {n} failed" if failed and not unsure else ""
    if changed:
        text += f"{'; ' if text else ''}{changed} changed after pinning (tampered)"
        if detail:
            text += f"; one other: {detail}"
    elif detail:
        text += f"{': ' if len(others) == 1 else '; one of them: '}{detail}"
    if counts["assertions_failed"]:
        text += (f"{'. ' if text else ''}Embedded assertions failed in "
                 f"{counts['assertions_failed']} of {n}")
    return text or None


def _timed(row: dict) -> bool:
    """Was the row scored, so that its timings are the reason it failed?"""
    return bool(row.get("scorable", True) and row.get("verdict_eligible", True)
                and row["measurement"].get("did_yield") is not None)


def _lane_contracts(path: str, replay: Optional[Dict[str, Any]] = None,
                    sink: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    from . import contract as _contract

    evidence = [_input_evidence(path)]
    try:
        res = _contract.verify_contracts(path, replay=replay)
    except (_contract.IncompleteBundle, _contract._attest.UnknownRule) as exc:
        return _lane("contracts", VERDICT_REFUSED, {}, evidence, refusal=str(exc))
    except ValueError:
        # verify_contracts raises for a missing/corrupt contract or a
        # directory with no contracts. The message can carry the caller's
        # path, so a FIXED share-safe reason ships instead.
        return _lane("contracts", VERDICT_REFUSED, {}, evidence,
                     refusal="contract verify refused the input: no usable "
                             "contracts (missing, corrupt, or an empty "
                             "directory). Pin one first: hotato check "
                             "RECORDING, then hotato pin apx-<id>")
    if sink is not None:
        # The full contract-verify result, for callers (the CI Action) that
        # also want the per-contract rows. Never part of the proof itself.
        sink["contracts"] = res
    counts = {
        "contracts": res["count"],
        "passed": res["summary"]["passed"],
        "failed": res["summary"]["failed"],
        "tampered": res["tampered"],
        "refused": res["refused"],
        "assertions_failed": res["assertions_failed"],
    }
    verdict = VERDICT_PASS if res["exit_code"] == 0 else VERDICT_FAIL
    entry = _lane("contracts", verdict, counts, evidence)
    # "frozen": the stored clip was re-scored, the agent was not tested.
    mode = _em.of(res)
    entry["mode"] = _em.REPLAY if _em.ran(mode) else mode
    if replay is not None:
        unclear = [r for r in res["results"] if r.get("signal_issue")]
        if unclear:
            counts["not_judged"] = len(unclear)
            counts["failed"] -= len(unclear)
            if not (counts["failed"] or res["tampered"] or res["assertions_failed"]):
                entry["verdict"] = VERDICT_INCONCLUSIVE
            entry["replay_issue"] = "Replay not judged: " + "; ".join(sorted(
                {r["signal_issue"] for r in unclear}))
    if entry["verdict"] == VERDICT_FAIL:
        if reason := _contract_failure(counts, res["results"]):
            entry["failed_because"] = reason
    if replay is not None and res["count"] == 1 and not counts.get("not_judged"):
        row = res["results"][0]
        if not row["scorable"]:
            entry["replay_issue"] = _replay_issue(row)
        elif row["verdict_eligible"] and not res["tampered"]:
            # One pin only: no identifiers needed to match a timing to a call.
            entry["measurement"] = {k: row["measurement"][k] for k in
                                    ("did_yield", "seconds_to_yield", "talk_over_sec",
                                     "resumed_overlap_sec") if k in row["measurement"]}
    return entry


def _lane_variants(path: str, replay: Dict[str, Any], n: int,
                   seed: Optional[int], noise=None) -> Dict[str, Any]:
    from . import variants as _variants

    evidence = [_input_evidence(path)]
    try:
        res = _variants.run_variants(path, replay, n, seed=seed, noise=noise)
    except _variants._attest.UnknownRule as exc:
        return _lane("variants", VERDICT_REFUSED, {}, evidence, refusal=str(exc))
    except ValueError:
        return _lane("variants", VERDICT_REFUSED, {}, evidence,
                     refusal="the variants lane refused the input: no usable "
                             "two-channel contract to build callers from")
    if not res["variants"]:
        return _lane("variants", VERDICT_REFUSED, {}, evidence,
                     refusal="no two-channel contract to build variants from")
    s = _variants.summarize(res)
    if s["failed"]:
        verdict = VERDICT_FAIL
    elif s["not_scorable"]:
        verdict = VERDICT_INCONCLUSIVE
    else:
        verdict = VERDICT_PASS
    entry = _lane("variants", verdict,
                  {"variants": s["total"], "scored": s["scored"],
                   "held": s["held"], "failed": len(s["failed"]),
                   "not_scorable": len(s["not_scorable"])}, evidence)
    entry["mode"] = "replay"
    entry["variants"] = res["variants"]
    entry["skipped"] = res["skipped"]
    return entry


def _lane_suite(suite_path: str, agent: str) -> Dict[str, Any]:
    from . import suite_run as _suite_run

    evidence = [_input_evidence(suite_path)]
    try:
        suite_doc, base_dir = _suite_run.load_suite_file(suite_path)
        res = _suite_run.run_suite(
            suite_doc, base_dir, agent_id=agent, registry=None,
        )
    except ValueError:
        return _lane("suite", VERDICT_REFUSED, {}, evidence,
                     refusal="the suite runner refused the input: a "
                             "malformed suite.v1 file or an unresolvable "
                             "test ref")
    counts = {
        "tests": res["counts"]["tests"],
        "runs": res["counts"]["runs"],
        "passed_tests": res["counts"]["passed_tests"],
        "failed_tests": res["counts"]["failed_tests"],
        "refused_tests": res["counts"]["refused_tests"],
        "not_scored_tests": res["counts"]["not_scored_tests"],
        "simulator_invalid": res["counts"]["simulator_invalid"],
    }
    if res["exit_code"] == 1:
        verdict = VERDICT_FAIL
    elif not res["checks"]["scored"] and not res["counts"]["refused_tests"]:
        # Nothing could be scored: not a pass, even under a policy that lets an
        # INCONCLUSIVE check through (suite run exits 0 there).
        verdict = VERDICT_INCONCLUSIVE
    elif res["exit_code"] == 0:
        verdict = VERDICT_PASS
    else:
        verdict = VERDICT_REFUSED
    return _lane("suite", verdict, counts, evidence)


def _lane_verify(before: str, after: str, min_n: int) -> Dict[str, Any]:
    from . import verify as _verify

    evidence = [_input_evidence(before), _input_evidence(after)]
    try:
        res = _verify.verify_sides(before, after, min_n=min_n)
    except ValueError:
        return _lane("verify", VERDICT_REFUSED, {}, evidence,
                     refusal="verify refused the input: unusable run "
                             "envelopes or no fixtures pair between the "
                             "before and after sides")
    axis = res["regression_axis"]
    counts = {
        "paired": res["paired"],
        "used_to_fail": axis["used_to_fail"],
        "fixed": axis["now_pass"],
        "still_fail": axis["still_fail"],
        "regressed": len(res["regressions"]),
        "min_n": res["min_n"],
        "claim_supported": bool(res["claim"]["supported"]),
    }
    if res["results"]["not_scorable"]:
        counts["not_scorable"] = res["results"]["not_scorable"]
    # The same fail-closed reading hotato fix trial applies to verify's
    # rollup: any regression fails; a below-min-n or zero-improvement
    # battery is inconclusive, never a soft pass.
    if res["regressions"]:
        verdict = VERDICT_FAIL
    elif not res["claim"]["supported"] or axis["now_pass"] == 0:
        verdict = VERDICT_INCONCLUSIVE
    else:
        verdict = VERDICT_PASS
    entry = _lane("verify", verdict, counts, evidence)
    if counts.get("not_scorable"):
        entry["issue"] = res["claim"]["statement"]
    return entry


def _lane_gauntlet() -> Dict[str, Any]:
    from . import gauntlet as _gauntlet

    manifest = _gauntlet.load_manifest()
    res = _gauntlet.run_gauntlet(out_dir=None)
    evidence = [{
        "input": res["suite"],
        "digest": _digest_bytes(_canonical_json_bytes(manifest)),
    }]
    counts = {"passed": res["passed"], "total": res["total"]}
    verdict = VERDICT_PASS if res["all_passed"] else VERDICT_FAIL
    return _lane("gauntlet", verdict, counts, evidence)


# =========================================================================
# composition: activated lanes -> one proof envelope
# =========================================================================

def _overall(lanes: List[Dict[str, Any]]) -> str:
    verdicts = [entry["verdict"] for entry in lanes]
    if any(v == VERDICT_FAIL for v in verdicts):
        return VERDICT_FAIL
    if all(v == VERDICT_PASS for v in verdicts):
        return VERDICT_PASS
    return VERDICT_INCONCLUSIVE


def _deterministic_created_at() -> str:
    # The repo's reproducible-timestamp convention (simulate.py):
    # $SOURCE_DATE_EPOCH when set, else a fixed instant -- never the wall
    # clock, so the same inputs write byte-identical proof.json.
    from . import simulate as _simulate

    return _simulate.deterministic_created_at(None)


def run_prove(
    *,
    contracts: Optional[str] = None,
    suite: Optional[str] = None,
    agent: Optional[str] = None,
    before: Optional[str] = None,
    after: Optional[str] = None,
    min_n: int = 3,
    gauntlet: bool = False,
    name: Optional[str] = None,
    candidate_config_hash: Optional[str] = None,
    provider: Optional[str] = None,
    deployment_id: Optional[str] = None,
    replay: Optional[Dict[str, Any]] = None,
    variants: Optional[int] = None,
    variants_seed: Optional[int] = None,
    noise: Optional[List[str]] = None,
    sink: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run every activated evidence lane through its existing module function
    and compose the results into one ``hotato.proof.v1`` dict (including
    ``exit_code`` and ``content_id``). Raises ``ValueError`` (the CLI's
    exit-2 usage path) when zero lanes are activated or a flag pair is
    incomplete -- before anything runs and before anything is written."""
    if suite is not None and agent is None:
        raise ValueError("--suite needs --agent NAME: the suite lane records "
                         "which agent the suite ran against")
    if agent is not None and suite is None:
        raise ValueError("--agent only accompanies --suite SUITE.json")
    if (before is None) != (after is None):
        raise ValueError("the before/after lane needs BOTH --before and "
                         "--after (each a run envelope JSON or a directory "
                         "of them)")
    if replay is not None and contracts is None:
        raise ValueError("--replay-agent only accompanies --contracts DIR")
    if variants is not None and (contracts is None or replay is None):
        raise ValueError("--variants N needs --contracts DIR and --replay-agent "
                         "TARGET: variants are new callers built from the "
                         "pinned call, run against the agent")
    if noise:
        if variants is None:
            raise ValueError("--noise needs --variants N: scenes are applied to the variants")
        from . import noise_scenes as _scenes
        noise = _scenes.parse(noise)
    if contracts is None and suite is None and before is None and not gauntlet:
        raise ValueError(
            "no evidence lane activated. hotato prove composes lanes you "
            "already have: --contracts DIR, --suite SUITE.json --agent NAME, "
            "--before RUN --after RUN, and/or --gauntlet. A proof of nothing "
            "is refused, not an empty pass. Run: hotato prove --contracts "
            "contracts"
        )
    proof_name = name if name is not None else "proof"
    if not _SAFE_NAME_RE.match(proof_name):
        raise ValueError(
            "--name must be letters, digits, dot, underscore, or hyphen "
            "(leading alphanumeric, at most 120 chars); it names the proof "
            "and its default output directory"
        )

    if replay is not None and contracts is not None:
        from .replay_hosted import reserve_calls
        from .variants import check_noise_target
        check_noise_target(noise, replay["target"])
        reserve_calls([replay], contracts, variants or 0)
        replay = dict(replay, compare_signals=True)

    lanes: List[Dict[str, Any]] = []
    if contracts is not None:
        lanes.append(_lane_contracts(contracts, replay, sink))
    if variants is not None:
        lanes.append(_lane_variants(contracts, replay, variants, variants_seed, noise))
    if suite is not None:
        lanes.append(_lane_suite(suite, agent))
    if before is not None:
        lanes.append(_lane_verify(before, after, min_n))
    if gauntlet:
        lanes.append(_lane_gauntlet())

    overall = _overall(lanes)
    exit_code = {VERDICT_PASS: EXIT_PASS, VERDICT_FAIL: EXIT_FAIL,
                 VERDICT_INCONCLUSIVE: EXIT_INCONCLUSIVE}[overall]

    # The candidate identity binds only when BOTH the config hash and the
    # provider are supplied; a deployment id elevates only on top of that
    # binding. Any of the three supplied WITHOUT the before/after lane are
    # recorded as evidence below but never raise the scope (only the verify
    # lane reads them).
    candidate_bound = bool(candidate_config_hash and provider)
    deployment_bound = candidate_bound and bool(deployment_id)
    claim_scope = _derive_claim_scope(
        lanes, candidate_bound=candidate_bound,
        deployment_bound=deployment_bound,
    )
    evidence_authority = _derive_evidence_authority(lanes)

    proof = {
        "tool": "hotato",
        "schema_version": SCHEMA_VERSION,
        "name": proof_name,
        "hotato_version": __version__,
        "created_at": _deterministic_created_at(),
        "lanes": lanes,
        "claim_scope": claim_scope,
        "evidence_authority": evidence_authority,
        "overall": overall,
        "exit_code": exit_code,
    }
    # Share-safe, digest-stable record of any supplied candidate binding. These
    # are opaque identifiers (a config digest, a provider name, a deployment
    # id), never paths; they are stored verbatim so the content address covers
    # them, and only present when at least one was given.
    binding: Dict[str, Any] = {}
    if candidate_config_hash is not None:
        binding["candidate_config_hash"] = candidate_config_hash
    if provider is not None:
        binding["provider"] = provider
    if deployment_id is not None:
        binding["deployment_id"] = deployment_id
    if binding:
        proof["evidence"] = binding

    from .replay import is_demo_target

    if replay and is_demo_target(replay["target"]) and _em.of(proof) == _em.REPLAY:
        proof["replay_notice"] = _em.LINE[_em.DEMO]
        if sink is not None and "contracts" in sink:
            sink["contracts"]["replay_notice"] = proof["replay_notice"]
    proof["content_id"] = compute_content_id(proof)
    return proof


# =========================================================================
# rendering (deterministic given the proof dict)
# =========================================================================

def _counts_cell(counts: Dict[str, Any]) -> str:
    if not counts:
        return "-"
    return " ".join(f"{k}={v}" for k, v in counts.items())


def _table_rows(proof: Dict[str, Any]) -> List[Dict[str, str]]:
    rows = []
    for entry in proof["lanes"]:
        rows.append({
            "lane": entry["lane"],
            "verdict": ("re-scored" if entry["lane"] == "contracts" and entry["verdict"] == VERDICT_PASS
                        and _em.of(proof) == _em.FROZEN else entry["verdict"]),
            "counts": _counts_cell(entry["counts"]),
        })
    return rows


def _replay_line(entry: dict) -> Optional[str]:
    m = entry.get("measurement")
    reason = entry.get("failed_because")
    if not m:
        return entry.get("issue") or ". ".join(
            filter(None, (reason, entry.get("replay_issue")))) or None
    return "Pinned call: " + (reason or measurement_line(m))


def measurement_line(m: Dict[str, Any]) -> str:
    """One replayed call's timing in words."""
    from .pause import resumed_text
    from .report import _s

    if m.get("resumed_overlap_sec") is not None:
        return f"agent {resumed_text(m['resumed_overlap_sec'])}"
    yielded = (f"yielded after {_s(m['seconds_to_yield'])}" if m["did_yield"]
               else "did not yield")
    return f"agent {yielded}; talk-over {_s(m['talk_over_sec'])}"


def _scope_subline(proof: Dict[str, Any]) -> str:
    """The one line under the headline: what a PASS at this claim scope
    establishes, or why a non-pass did not establish it."""
    overall = proof["overall"]
    if overall == VERDICT_FAIL:
        return "A lane failed or regressed; see the table."
    if overall == VERDICT_INCONCLUSIVE:
        return "A lane refused or came back inconclusive; see the table."
    return _SCOPE_PASS_SUBLINE[proof["claim_scope"]]


# The boundary `hotato contract verify` prints on every render, carried here
# because `pin` funnels the user into `prove --contracts`, not into `contract
# verify`. The contracts lane re-scores each bundle's own stored recording, so
# a reader has to be told what a green (or red) contracts lane speaks to.
STORED_EVIDENCE_NOTE = (
    "FROZEN CLIP: the contracts lane re-scored the stored clip. It did not "
    "test the current agent: a fresh recording of the same moment, scored against the "
    "same policy, is what clears a pinned bug (docs/RECAPTURE.md)."
)


REPLAY_NOTE = (
    "The contracts lane replayed pinned caller audio against "
    "the agent under test and scored the new recording (docs/REPLAY.md)."
)


def _contracts_note(proof: Dict[str, Any]) -> Optional[str]:
    """The lane boundary, whenever the contracts lane ran."""
    return {_em.REPLAY: REPLAY_NOTE, _em.FROZEN: STORED_EVIDENCE_NOTE,
            _em.NONE: _em.LINE[_em.NONE]}.get(_em.of(proof))


def _headline_verdict(proof):
    mode = _em.of(proof)
    # Demo renderers place the notice alongside the verdict and counts.
    if proof["overall"] == VERDICT_PASS and mode != _em.DEMO:
        return _em.success(mode)
    return proof["overall"].upper()


def _contracts_headline(proof: Dict[str, Any]) -> Optional[str]:
    mode = _em.of(proof)
    verdict = _headline_verdict(proof)
    if mode == _em.DEMO:
        return f"{verdict}: {_em.LINE[mode]}"
    if mode == _em.REPLAY:
        return f"{verdict}: {_em.LINE[mode]}."
    if mode == _em.FROZEN:
        return (f"{verdict} (FROZEN CLIP): this re-scored the frozen "
                "clip; it did not test your agent.")
    if mode == _em.NONE:
        return f"{verdict}: {_em.LINE[mode]}."
    return None


def render_text(proof: Dict[str, Any],
                proof_path: Optional[str] = None) -> str:
    """First line: whether the agent was tested (contracts runs) or the
    claim-scope headline (``Test Suite: PASS`` ...). Then the per-lane table,
    the content address and where the proof landed. claim_scope and
    evidence_authority stay in proof.json / proof.md."""
    lines = [_contracts_headline(proof)
             or f"{SCOPE_TITLE[proof['claim_scope']]}: "
                f"{_headline_verdict(proof)}"]
    if _contracts_headline(proof) is None:
        lines.append(f"  {_scope_subline(proof)}")
    rows = _table_rows(proof)
    lane_w = max(len("lane"), *(len(r["lane"]) for r in rows))
    verdict_w = max(len("verdict"), *(len(r["verdict"]) for r in rows))
    lines.append(f"  {'lane':<{lane_w}}  {'verdict':<{verdict_w}}  counts")
    for r in rows:
        lines.append(
            f"  {r['lane']:<{lane_w}}  {r['verdict']:<{verdict_w}}  "
            f"{r['counts']}"
        )
    for entry in proof["lanes"]:
        if entry.get("refusal"):
            lines.append(f"  {entry['lane']} refused: {entry['refusal']}")
        if detail := _replay_line(entry):
            lines.append(f"  {detail}")
    if proof_path:
        lines.append(f"proof: {proof_path}")
    for entry in proof["lanes"]:
        if entry["lane"] == "variants" and "variants" in entry:
            from . import variants as _variants
            lines.extend(_variants.render_lines(entry))
    if _em.of(proof) == _em.FROZEN:
        lines.append("To test your agent, add --replay-agent 'cmd:<your agent>': "
                     "https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md")
    return "\n".join(lines) + "\n"


def render_brief(proof: Dict[str, Any]) -> str:
    """``prove --brief``: one line per lane, verdict first. A contracts lane
    says how many contracts pass and whether the agent was run; a refused
    or failed lane says why, where the full output does. The full table, the content address and the proof path
    stay in the default output and in proof.json."""
    overall = _headline_verdict(proof)
    mode = _em.of(proof)
    lines = []
    for entry in proof["lanes"]:
        counts = entry.get("counts") or {}
        if entry["lane"] == "contracts" and mode == _em.NONE:
            lines.append(f"{overall}  contracts: {_em.LINE[mode]}")
        elif entry["lane"] == "contracts" and mode == _em.FROZEN:
            lines.append(f"{overall}  {counts.get('passed', 0)} of {counts['contracts']} within limits"
                         f"  ({_em.LINE[mode]})")
        elif entry["lane"] == "contracts" and mode == _em.DEMO:
            lines.append(f"{overall}  {counts.get('passed', 0)} of {counts['contracts']}: {_em.LINE[mode]}")
        elif entry["lane"] == "contracts" and mode == _em.REPLAY:
            lines.append(f"{overall}  {counts.get('passed', 0)} of "
                         f"{counts['contracts']} contracts pass  ({_em.LINE[mode]})")
        else:
            lines.append(f"{overall}  {entry['lane']}: {entry['verdict']}")
        if entry.get("refusal"):
            lines.append(f"  {entry['lane']} refused: {entry['refusal']}")
        issue = entry.get("issue") or entry.get("replay_issue")
        if entry["verdict"] == VERDICT_FAIL and (not issue or entry.get("failed_because")):
            if "variants" in entry:
                from . import variants as _variants
                failed = [ln.strip() for ln in _variants.render_lines(entry)[1:]
                          if ln.startswith("  failed ")]
                issue = failed[0] if failed else None
                if len(failed) > 1:
                    issue += f" (and {len(failed) - 1} more)"
            else:
                issue = _replay_line(entry)
            # The reason the full output gives, in rows of 80 columns.
            lines += [f"  {row}" for row in textwrap.wrap(
                issue or "", 78, break_on_hyphens=not entry.get("failed_because"))]
        elif issue:
            lines.append(f"  {issue}")
    if not lines:
        lines.append(overall)
    return "\n".join(lines) + "\n"


def render_md(proof: Dict[str, Any]) -> str:
    """proof.md: the same per-lane table, overall verdict, and content
    address as the text rendering, in markdown."""
    title = SCOPE_TITLE[proof["claim_scope"]]
    if _em.of(proof) == _em.FROZEN:
        title += " (FROZEN CLIP)"
    demo = f": {_em.LINE[_em.DEMO]}" if _em.of(proof) == _em.DEMO else ""
    lines = [
        f"# hotato proof: {proof['name']}{demo}",
        "",
        f"## {title}: {_headline_verdict(proof)}",
        "",
        _scope_subline(proof),
        "",
        f"Overall: **{_headline_verdict(proof)}** "
        f"(exit {proof['exit_code']}). Pass requires every activated lane "
        "to pass; an inconclusive or refused lane exits non-zero.",
        "",
        "| lane | verdict | counts |",
        "| --- | --- | --- |",
    ]
    for r in _table_rows(proof):
        lines.append(f"| {r['lane']} | {r['verdict']} | {r['counts']} |")
    for entry in proof["lanes"]:
        if detail := _replay_line(entry):
            lines += ["", detail]
    lines += [
        "",
        f"- claim_scope: {proof['claim_scope']}",
        f"- evidence_authority: {proof['evidence_authority']}",
        f"- hotato_version: {proof['hotato_version']}",
        f"- created_at: {proof['created_at']}",
        f"- content_id: `{proof['content_id']}`",
        "",
        "Every number above is one existing command's own measurement "
        "(contract verify, suite run, verify, gauntlet); the proof carries "
        "verdicts, counts, timings, relative input names, and sha256 digests only.",
    ]
    note = _contracts_note(proof)
    if note:
        lines += ["", note]
    return "\n".join(lines) + "\n"


_JUNIT_ESCAPE = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;",
                               '"': "&quot;"})


def _jesc(s) -> str:
    return str(s if s is not None else "").translate(_JUNIT_ESCAPE)


def render_junit(proof: Dict[str, Any]) -> str:
    """JUnit XML for CI: the proof is the ``<testsuites>`` root, one
    ``<testsuite>`` per activated evidence lane, one ``<testcase>`` for the
    lane's fail-closed verdict. A failed lane is a ``<failure>`` carrying
    the lane's measured counts; a refused or inconclusive lane is an
    ``<error>`` preserving the refusal reason -- never a ``<failure>`` and
    never a silent pass, so a CI dashboard shows red for "could not tell".
    Deterministic given the proof dict (no timestamp attribute), sharing
    the proof's own share-safety: verdicts, counts, and fixed reasons
    only."""
    suites = []
    for entry in proof["lanes"]:
        lane = entry["lane"]
        verdict = entry["verdict"]
        counts_body = _jesc(json.dumps(entry["counts"], sort_keys=True))
        failures = errors = 0
        name = lane
        if lane in ("contracts", "variants") and _em.of(proof) == _em.DEMO:
            name += ": " + _em.LINE[_em.DEMO]
        case = f'    <testcase classname="hotato.prove" name="{_jesc(name)}">'
        if verdict == VERDICT_FAIL:
            failures = 1
            reason = (f"the {lane} lane failed: "
                      f"{_counts_cell(entry['counts'])}")
            if entry.get("failed_because"):
                reason += f"; {entry['failed_because']}"
            case += (f'\n      <failure message="{_jesc(reason)}">'
                     f"{counts_body}</failure>\n    ")
        elif verdict != VERDICT_PASS:
            errors = 1
            reason = entry.get("refusal") or _replay_line(entry) or (
                f"the {lane} lane came back inconclusive: it could not "
                f"support its claim ({_counts_cell(entry['counts'])}); "
                "never read as green"
            )
            case += (f'\n      <error message="{_jesc(reason)}">'
                     f"{counts_body}</error>\n    ")
        case += "</testcase>"
        suites.append((name, case, failures, errors, entry))
    total_failures = sum(s[2] for s in suites)
    total_errors = sum(s[3] for s in suites)
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<testsuites name="hotato prove: {_jesc(proof["name"])}" '
        f'tests="{len(suites)}" failures="{total_failures}" '
        f'errors="{total_errors}">',
    ]
    for name, case, failures, errors, entry in suites:
        suite_name = name
        props = None
        mode = _em.of(proof) if entry["lane"] == "contracts" else None
        if mode is not None:
            suite_name = {_em.FROZEN: "contracts (stored clips, agent not run)",
                          _em.REPLAY: "contracts (replayed against the agent)"}.get(mode, name)
            props = ('    <properties><property name="hotato.evidence" '
                     f'value="{_em.REPLAY if mode == _em.DEMO else mode}"/></properties>')
        out.append(f'  <testsuite name="{_jesc(suite_name)}" tests="1" '
                   f'failures="{failures}" errors="{errors}">')
        if props:
            out.append(props)
        out.append(case)
        out.append("  </testsuite>")
    out.append("</testsuites>")
    return "\n".join(out) + "\n"
