"""The retire-first release: which commands are going, and what replaces them.

One table (:data:`RETIRED`) is the single source of truth. A retired command
keeps working exactly as before, prints one line to stderr naming its
replacement, and is left out of ``--help``, ``hotato lab --help`` and the
describe manifest's public listing. The removal itself is a later release.

Two more things live here so the table and the code cannot drift apart:

* :func:`fold` -- thin delegation. Where the replacement command did not yet
  accept what the old one did (``check WAV --onset T``, ``scan --from vapi``,
  ``pin --promote REF``, ``prove --badge F`` ...), the replacement's argv is
  rewritten to the existing code path before parsing. Nothing is
  re-implemented, so stdout stays byte-identical to the old command.
* :data:`EXEMPT` -- commands the table does not retire yet, with the reason.

Standard library only.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Optional

#: Set to 1 to silence the one-line notice (stderr only; stdout is never touched).
ENV_SILENCE = "HOTATO_NO_RETIRE_NOTICE"


@dataclass(frozen=True)
class Row:
    old: str  # command path as typed after "hotato", e.g. "fixture create"
    wave: int  # 1 = nothing depends on it, 2 = merged into a front door, 3 = outside the one job
    new: Optional[str]  # replacement command words after "hotato"; None = no replacement
    why: str  # plain words: what the replacement is, or why there is none
    display: Optional[str] = None  # how the old form is written in the notice
    when: tuple = ()  # flags that select this variant of the same command (else the base row)


def _r(old, wave, new, why, display=None, when=()):
    return Row(old, wave, new, why, display, when)


_BATTERY = ("--suite", "--scenarios")
_SPLIT = ("--caller", "--agent")
_BATTERY_WHY = ("scoring a scenario folder or the self-test battery is retired; "
                "hotato bench run scores the frozen batteries")
_SPLIT_WHY = "join the two mono files into one two-channel WAV first, then use hotato check"



#: Every retired command path. A row also retires every path beneath it unless
#: a longer row names that path (longest match wins).
RETIRED: tuple = (
    # ---- wave 1: nothing depends on them ---------------------------------
    _r("leaderboard", 1, None, "the public leaderboard builder is retired"),
    _r("optimize", 1, None,
       "the prompt optimiser is retired; hotato tests turn-taking, it does not tune prompts"),
    _r("pr", 1, None,
       "the GitHub Action posts the PR comment; hotato init ci installs it"),
    _r("issue", 1, None,
       "opening a GitHub issue is an outward write; open the issue yourself"),
    # ---- wave 2: fourteen ways to look at a call become check ------------
    _r("run", 2, "check WAV --onset SECONDS --expect yield",
       "check scores one moment of a call"),
    _r("run", 2, None, _BATTERY_WHY, when=_BATTERY),
    _r("run", 2, None, _SPLIT_WHY, when=_SPLIT),
    _r("report", 2, "check WAV --out report.html", "check writes the report"),
    _r("report", 2, None, _BATTERY_WHY, when=_BATTERY),
    _r("report", 2, None, _SPLIT_WHY, when=_SPLIT),
    _r("export", 2, "check WAV --format csv --out DIR", "check writes the event and frame CSV"),
    _r("export", 2, None, _BATTERY_WHY, when=_BATTERY),
    _r("export", 2, None, _SPLIT_WHY, when=_SPLIT),
    _r("doctor", 2, "check WAV", "check is the one front door"),
    _r("demo", 2, "check --demo --all", "check runs the demo calls"),
    _r("start", 2, "check --demo", "check --demo is the first run"),
    _r("diagnose", 2, "check --diagnose RESULT.json", "check explains a result"),
    _r("plan", 2, "check --fix-plan RESULT.json", "check writes the fix plan"),
    _r("explain", 2, "check --explain RESULT.json", "check explains a result"),
    _r("investigate", 2, "check WAV --rank", "check ranks the moments"),
    _r("investigate label", 2, "pin --promote CANDIDATE_REF --expect yield",
       "pin saves the ranked moment"),
    _r("trust", 2, "check WAV --trust-only", "check runs the input-health gate"),
    _r("autopsy", 2, "check", "the same command under its one name"),
    # ---- wave 2: nine vendor commands (and pull/sweep/capture) -> scan --from
    _r("capture", 2, "scan --from STACK --call-id ID", "scan pulls one call"),
    _r("pull", 2, "scan --from STACK --since WINDOW --limit N --dir DIR",
       "scan pulls and scores recent calls"),
    _r("sweep", 2, "scan --from STACK", "scan pulls, scores and reports"),
    _r("vapi", 2, "scan --from vapi", "--last is now --since, --output is now --out"),
    _r("retell", 2, "scan --from retell", "--last is now --since, --output is now --out"),
    _r("bland", 2, "scan --from bland", "--last is now --since, --output is now --out"),
    _r("synthflow", 2, "scan --from synthflow", "--last is now --since, --output is now --out"),
    _r("millis", 2, "scan --from millis", "--last is now --since, --output is now --out"),
    _r("twilio", 2, "scan --from twilio", "--last is now --since, --output is now --out"),
    _r("telnyx", 2, "scan --from telnyx", "--last is now --since, --output is now --out"),
    _r("elevenlabs", 2, "scan --from elevenlabs", "--last is now --since, --output is now --out"),
    _r("cartesia", 2, "scan --from cartesia", "--last is now --since, --output is now --out"),
    # ---- wave 2: save and re-check families become pin and prove ---------
    _r("fixture", 2, None, "hotato pin saves a moment as a check"),
    _r("fixture create", 2, "pin --stereo WAV --onset SECONDS --expect yield --id ID --out DIR",
       "pin saves the moment"),
    _r("fixture promote", 2, "pin --promote CANDIDATE_REF --expect yield --id ID --out DIR",
       "pin saves the candidate moment"),
    _r("contract inspect", 2, "pin --inspect PATH", "pin opens a saved check"),
    _r("contract pack", 2, "pin --pack BUNDLE_DIR", "pin packs saved checks"),
    _r("contract unpack", 2, "pin --unpack ARCHIVE --out DIR", "pin unpacks saved checks"),
    _r("badge", 2, "prove --badge RESULT.json", "prove writes the badge"),
    _r("gauntlet", 2, "prove --gauntlet", "prove runs the stress suite"),
    _r("gauntlet badge", 2, "prove --gauntlet --badge FILE", "prove writes the badge"),
    _r("suite", 2, "prove --suite SUITE.yaml --agent ID", "prove runs the suite"),
    _r("release", 2, "prove --release BASELINE CANDIDATE", "prove compares two releases"),
    _r("baseline", 2, "prove --tolerances TOLERANCES.yaml --before BASELINE.json --after CANDIDATE.json",
       "prove checks a candidate against the baseline"),
    _r("compare", 2, "prove --before BEFORE.wav --after AFTER.wav", "prove compares before and after"),
    _r("verify", 2, "prove --before RUN.json --after RUN.json", "prove compares before and after"),
    _r("candidate", 2, "prove --candidate hash|verify", "prove binds the candidate identity"),
    _r("regression", 2, None, "pin saves a moment; regression prepare was one step around it"),
    _r("record", 2, None, "a label record is internal to pin"),
    # ---- wave 2: test families fold into test -----------------------------
    _r("assert", 2, None, "hotato test runs assertions"),
    _r("assert run", 2, "test run --assert FILE|PACK", "test runs assertions"),
    _r("assert packs", 2, "test packs", "test lists the packs"),
    _r("assert init", 2, None, "write the assertion file by hand; hotato test new scaffolds a test"),
    _r("assert metrics", 2, None, "metric listing is retired"),
    _r("rubric", 2, None, "hotato test runs rubrics"),
    _r("rubric run", 2, "test run --rubric FILE|PACK", "test runs a rubric"),
    _r("rubric calibrate", 2, "test calibrate", "test calibrates a rubric"),
    _r("rubric packs", 2, "test packs --rubric", "test lists the rubric packs"),
    _r("scenario", 2, None, "hotato test holds scenarios"),
    _r("scenario init", 2, "test new NAME", "test new scaffolds a test"),
    _r("scenario generate", 2, "test generate", "test generates scenarios"),
    _r("scenario validate", 2, "test validate PATH", "test validates a scenario file"),
    _r("generate", 2, "test new --from-prompt FILE", "test new drafts a test from a prompt"),
    _r("conversation", 2, "test verify DIR", "test verifies a conversation artifact"),
    # ---- wave 2: monitor and the local viewer -----------------------------
    _r("ingest", 2, "monitor run --webhook --stack STACK", "monitor run takes the webhook"),
    _r("serve", 2, "ui", "ui is the one local viewer"),
    _r("console", 2, "ui --production-db PATH --score-production", "ui is the one local viewer"),
    # ---- wave 2: cut, nothing replaces them ------------------------------
    _r("setup", 2, "connect --setup STACK", "connect prints the capture setup"),
    _r("team", 2, None, "scan shows the trend across runs"),
    _r("benchmark", 2, None, "hotato bench scores the frozen set"),
    _r("card", 2, None, "the share card is retired"),
    _r("inspect", 2, None, "reading a vendor's turn-taking config is retired"),
    _r("observe", 2, None, "cost lines are behind check --cost-config"),
    _r("synth", 2, None, "synthetic clip generation is retired; hotato bench holds the frozen set"),
    _r("battery", 2, None, "the robustness sweep is retired; prove --gauntlet is the stress suite"),
    _r("patch", 2, None, "writing to a vendor's config is an outward write; edit it yourself"),
    _r("apply", 2, None, "writing to a vendor's config is an outward write; edit it yourself"),
    _r("fix", 2, None, "the fix ladder is retired; run check, pin, then prove"),
    _r("loop", 2, None, "run check, then pin, then prove"),
    _r("production", 2, None, "the production store is internal; hotato monitor writes it and hotato ui shows it"),
    # ---- wave 3: outside the one job (turn-taking regression tests) -------
    _r("simulate", 3, None, "persona simulation is a separate product"),
    _r("drive", 3, None, "re-running the live agent is an outward write"),
    _r("telephony", 3, None, "placing calls is outside the one job"),
    _r("caller", 3, None, "scripted callers are outside the one job"),
    _r("load", 3, None, "load tests are outside the one job"),
    _r("counterexample", 3, None, "the counterexample search is outside the one job"),
    _r("fleet", 3, None, "the fleet control plane is outside the one job"),
)

#: The release that removed the commands in :data:`REMOVED`.
REMOVED_IN = "1.27.0"

#: Commands removed from the package. They are no longer registered; typing the
#: old name prints one line to stderr saying what to do instead, and exits 2.
REMOVED: tuple = (
    _r("import", 1, None,
       "the third-party test-format importers are gone; write the case as a hotato test"),
)


#: Commands the table does not retire yet, and why. The proof-sprint kit
#: (fulfil.build in the private repo hotato-ops) runs these four.
EXEMPT = {
    "analyze": "run by the proof-sprint kit; replaced by check FOLDER once the kit moves",
    "init starter": "run by the proof-sprint kit",
    "contract create": "run by the proof-sprint kit; replaced by pin once the kit moves",
    "contract verify": "run by the proof-sprint kit and the pytest example it ships",
    "metrics": "prints the metric catalog the metric pages are generated from; kept with it",
    "pr comment": "run by the GitHub Action (ci/action), the first-run path; the other pr commands stay retired",
    "suite run": "run by the GitHub Action (ci/action) in suite mode",
    "record render": "run by the GitHub Action (ci/action) for the Failure Record set",
    "monitor": "kept in this release; monitoring stays until its place in the one job is settled",
}

#: A retired command that stays live when one of these flags is present; every other form stays retired.
EXEMPT_WITH_FLAG = {
    "run": ("--suite",),  # hotato's own CI (.github/workflows/hotato.yml, scripts/pr_comment.py) scores the self-test suite
}

_BY_OLD = {r.old: r for r in RETIRED if not r.when}
_VARIANTS: dict = {}
for _row in RETIRED:
    if _row.when:
        _VARIANTS.setdefault(_row.old, []).append(_row)

#: top-level parsers whose registered name contains a space (main() merges the two words)
_LITERAL_TOP = frozenset({"investigate label"})


def _wording(row: Row) -> str:
    shown = row.display or row.old
    if row.new:
        return f"hotato {shown} is retired and goes in the next release; use: hotato {row.new}"
    return (f"hotato {shown} is retired and goes in the next release; "
            f"no replacement: {row.why}")


def lookup(path, argv=()) -> Optional[Row]:
    """The row retiring this command path (a tuple or a space-joined string), or None.
    The longest matching row wins; a path under a retired row is retired too. ``argv``
    (the tokens after the path) selects a variant row when it carries one of its flags."""
    toks = path.split() if isinstance(path, str) else list(path)
    for n in range(len(toks), 0, -1):
        if " ".join(toks[:n]) in EXEMPT:
            return None
        key = " ".join(toks[:n])
        row = _BY_OLD.get(key)
        if row is not None:
            if key in EXEMPT_WITH_FLAG and any(
                    t == f or t.startswith(f + "=") for f in EXEMPT_WITH_FLAG[key] for t in argv):
                return None
            for var in _VARIANTS.get(key, ()):
                if any(t == f or t.startswith(f + "=") for f in var.when for t in argv):
                    return var
            return row
    return None


def removed_row(argv) -> Optional[Row]:
    """The :data:`REMOVED` row for an argv whose first word (after an optional
    ``lab``) names a removed command, or None."""
    toks = list(argv)
    if toks[:1] == ["lab"]:
        toks = toks[1:]
    if not toks:
        return None
    return next((r for r in REMOVED if r.old == toks[0]), None)


def removed_notice(argv) -> Optional[str]:
    """The one line printed when a removed command is typed, or None."""
    row = removed_row(argv)
    if row is None:
        return None
    return f"hotato {row.display or row.old} was removed in {REMOVED_IN}: {row.why}"


def is_retired(path) -> bool:
    return lookup(path) is not None


def retired_top_level() -> frozenset:
    """Top-level names every path beneath which is retired (hidden from every listing)."""
    return frozenset(r.old for r in RETIRED if (" " not in r.old or r.old in _LITERAL_TOP)
                     and not any(e.startswith(r.old + " ") for e in EXEMPT))


def notice(path, argv=()) -> Optional[str]:
    row = lookup(path, argv)
    return _wording(row) if row else None


def emit_notice(path, argv=()) -> None:
    """Print the one-line notice to stderr unless HOTATO_NO_RETIRE_NOTICE=1."""
    if os.environ.get(ENV_SILENCE) == "1":
        return
    line = notice(path, argv)
    if line:
        print(line, file=sys.stderr)


# ---------------------------------------------------------------------------
# resolve the command path from an argv
# ---------------------------------------------------------------------------

def resolve_path(parser, argv) -> tuple:
    """Walk ``argv`` down the subparser tree; returns the command path tokens."""
    import argparse as _ap

    path = []
    cur = parser
    toks = list(argv)
    i = 0
    while i < len(toks):
        sub = next((a for a in cur._actions if isinstance(a, _ap._SubParsersAction)), None)
        if sub is None:
            break
        tok = toks[i]
        if tok.startswith("-") or tok not in sub.choices:
            break
        path.append(tok)
        cur = sub.choices[tok]
        i += 1
    return tuple(path)


def hide_from_help(parser) -> None:
    """Drop every retired command's line from the --help listing of its parent
    (the parser stays registered, so the command still runs)."""
    import argparse as _ap

    def visit(p, path):
        for act in p._actions:
            if not isinstance(act, _ap._SubParsersAction):
                continue
            keep = []
            for ca in act._choices_actions:
                name = ca.dest.split(" ")[0] if ca.dest else ca.dest
                if is_retired(tuple(path) + (name,)) and not _has_exempt_child(path + [name]):
                    continue
                keep.append(ca)
            act._choices_actions[:] = keep
            for name, sp in act.choices.items():
                visit(sp, path + [name])

    visit(parser, [])


def _has_exempt_child(path) -> bool:
    prefix = " ".join(path) + " "
    return any(e.startswith(prefix) for e in EXEMPT)


# ---------------------------------------------------------------------------
# thin delegation: the replacement's argv -> the existing code path
# ---------------------------------------------------------------------------

_VENDORS = ("vapi", "retell", "bland", "synthflow", "millis",
            "twilio", "telnyx", "elevenlabs", "cartesia")
_HELP = ("-h", "--help")


def _take(a, flag, nargs=1):
    """Remove ``flag`` (and ``nargs`` values, or ``--flag=value``) from ``a``.
    Returns (values or None, remaining list)."""
    out, vals, i = [], None, 0
    while i < len(a):
        t = a[i]
        if t == flag:
            vals = list(a[i + 1:i + 1 + nargs]) if nargs else []
            i += 1 + nargs
            continue
        if nargs and t.startswith(flag + "="):
            vals = [t.split("=", 1)[1]]
            i += 1
            continue
        out.append(t)
        i += 1
    return vals, out


def _has(a, flag):
    return any(t == flag or t.startswith(flag + "=") for t in a)


def _value_flags(parser):
    flags = set()
    import argparse as _ap

    def walk(p):
        for act in p._actions:
            if isinstance(act, _ap._SubParsersAction):
                for sp in act.choices.values():
                    walk(sp)
            elif act.option_strings and act.nargs != 0:
                flags.update(act.option_strings)
    walk(parser)
    return flags


def _positionals(a, value_flags):
    """The tokens that are not flags and not the value of a flag."""
    pos, skip = [], False
    for t in a:
        if skip:
            skip = False
            continue
        if t.startswith("-"):
            if "=" not in t and t in value_flags:
                skip = True
            continue
        pos.append(t)
    return pos


def _drop_positional(a, value, value_flags):
    out, skip, done = [], False, False
    for t in a:
        if skip:
            out.append(t)
            skip = False
            continue
        if t.startswith("-"):
            out.append(t)
            if "=" not in t and t in value_flags:
                skip = True
            continue
        if not done and t == value:
            done = True
            continue
        out.append(t)
    return out


def _rename(a, mapping):
    out = []
    for t in a:
        head, eq, rest = t.partition("=")
        out.append(mapping.get(head, head) + eq + rest)
    return out


def fold(parser, argv):
    """Rewrite a replacement-style argv into the old command's argv, or None.

    Only forms the replacement command does not parse natively are rewritten;
    anything else returns None and runs as typed. Never fires with -h/--help.
    """
    argv = list(argv)
    if not argv or any(t in _HELP for t in argv):
        return None
    head, rest = argv[0], argv[1:]
    if head == "check":
        return _fold_check(rest, _value_flags(parser))
    if head == "scan":
        return _fold_scan(rest)
    if head == "pin":
        return _fold_pin(rest)
    if head == "prove":
        return _fold_prove(rest)
    if head == "test":
        return _fold_test(rest)
    if head == "connect" and _has(rest, "--setup"):
        v, r = _take(rest, "--setup")
        return ["setup", "--stack"] + (v or []) + r
    if head == "monitor" and rest[:1] == ["run"] and _has(rest, "--webhook"):
        _, r = _take(rest[1:], "--webhook", 0)
        return ["ingest"] + r
    return None


def _fold_check(a, vf):
    for flag, old in (("--explain", "explain"), ("--diagnose", "diagnose"),
                      ("--fix-plan", "plan")):
        if _has(a, flag):
            v, r = _take(a, flag)
            return [old] + (v or []) + r
    if _has(a, "--trust-only"):
        _, r = _take(a, "--trust-only", 0)
        pos = _positionals(r, vf)
        if pos:
            return ["trust", "--stereo", pos[0]] + _drop_positional(r, pos[0], vf)
        return ["trust"] + r
    if _has(a, "--rank"):
        _, r = _take(a, "--rank", 0)
        return ["investigate"] + r
    if _has(a, "--demo") and _has(a, "--all"):
        _, r = _take(a, "--all", 0)
        _, r = _take(r, "--demo", 0)
        return ["demo"] + r
    if _has(a, "--out"):
        pos = _positionals(a, vf)
        if not pos:
            return None
        rest = _drop_positional(a, pos[0], vf)
        fmt, r2 = _take(rest, "--format")
        if fmt == ["csv"]:
            return ["export", "--stereo", pos[0]] + r2
        if os.path.isdir(pos[0]):
            return ["analyze", pos[0]] + rest
        return ["report", "--stereo", pos[0]] + rest
    if _has(a, "--onset"):
        pos = _positionals(a, vf)
        if pos:
            return ["run", "--stereo", pos[0]] + _drop_positional(a, pos[0], vf)
        return None
    return None


def _fold_scan(a):
    if not _has(a, "--from"):
        return None
    v, r = _take(a, "--from")
    stack = (v or [""])[0]
    demo = _has(r, "--demo")
    if stack in _VENDORS and not demo:
        # these stacks know their own channel layout; a mono-only one is
        # already scored best-effort, so --allow-mono is accepted and implied
        _, r = _take(r, "--allow-mono", 0)
        return [stack, "health"] + _rename(r, {"--since": "--last", "--out": "--output"})
    if demo:
        return ["sweep"] + r  # --demo takes no stack: it sweeps the bundled calls
    return ["sweep", "--stack", stack] + r


def _fold_pin(a):
    if _has(a, "--promote"):
        v, r = _take(a, "--promote")
        if not _has(r, "--out"):
            r = r + ["--out", "contracts"]  # where plain `pin` writes
        if not _has(r, "--id") and v and not any(h in r for h in _HELP):
            exp = _peek(r, "--expect")
            r = r + ["--id", _promote_id(v[0], exp)]
        return ["contract", "create", "--from-candidate"] + (v or []) + r
    for flag, verb in (("--inspect", "inspect"), ("--pack", "pack"), ("--unpack", "unpack")):
        if _has(a, flag):
            v, r = _take(a, flag)
            return ["contract", verb] + (v or []) + r
    if _has(a, "--onset") or _has(a, "--stereo") or _has(a, "--caller"):
        return ["contract", "create"] + a
    return None


def _slug(text):
    return "".join(c if c.isalnum() else "-" for c in str(text).lower()).strip("-")


def _promote_id(ref, expect=None):
    """A contract id for ``pin --promote FILE#N`` when ``--id`` is not given:
    the same readable id the retired ``investigate label`` chose (recording,
    onset second, expectation), so the same ref always gives the same id;
    ``<file>-<N>`` when the candidate cannot be read."""
    import json as _json

    from .errors import open_regular

    path, _, n = str(ref).rpartition("#")
    path = path or str(ref)
    if expect:
        try:
            with open_regular(path, "r", encoding="utf-8") as fh:
                doc = _json.load(fh)
            cand = doc["candidates"][int(n) - 1]
            if isinstance(cand, dict):
                cand = dict(cand)
                cand.setdefault("source", doc.get("source_path") or doc.get("source"))
                from .investigate import _auto_contract_id

                return _auto_contract_id(cand, expect)
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            pass
    base = _slug(os.path.basename(path).split(".")[0]) or "candidate"
    tail = "".join(c for c in n if c.isdigit())
    return f"{base}-{tail}" if tail else base


def _fold_prove(a):
    if _has(a, "--badge"):
        v, r = _take(a, "--badge")
        if _has(r, "--gauntlet"):
            _, r = _take(r, "--gauntlet", 0)
            return ["gauntlet", "badge", "--out"] + (v or []) + r
        return ["badge"] + (v or []) + r
    if _has(a, "--candidate"):
        v, r = _take(a, "--candidate")
        return ["candidate"] + (v or []) + r
    if _has(a, "--release"):
        v, r = _take(a, "--release", 2)
        return ["release", "compare"] + (v or []) + r
    if _has(a, "--tolerances"):
        t, r = _take(a, "--tolerances")
        b, r = _take(r, "--before")
        c, r = _take(r, "--after")
        return ["baseline", "check"] + (t or []) + (b or []) + (c or []) + r
    for flag in ("--before", "--after"):
        v = _peek(a, flag)
        if v and v.lower().endswith(".wav"):
            return ["compare"] + a
    return None


def _peek(a, flag):
    for i, t in enumerate(a):
        if t == flag and i + 1 < len(a):
            return a[i + 1]
        if t.startswith(flag + "="):
            return t.split("=", 1)[1]
    return None


def _file_or_pack(v, file_flag):
    """``--assert NAME|FILE``: a bare word is a bundled pack, anything with a path
    separator or a file extension is a file."""
    name = (v or [""])[0]
    if name and os.sep not in name and "/" not in name and "." not in name:
        return ["--pack", name]
    return [file_flag] + list(v or [])


def _fold_test(a):
    if a[:1] == ["verify"]:
        return ["conversation", "verify"] + a[1:]
    if a[:1] == ["validate"]:
        return ["scenario", "validate"] + a[1:]
    if a[:1] == ["generate"]:
        return ["scenario", "generate"] + a[1:]
    if a[:1] == ["calibrate"]:
        return ["rubric", "calibrate"] + a[1:]
    if a[:1] == ["packs"]:
        if _has(a, "--rubric"):
            _, r = _take(a[1:], "--rubric", 0)
            return ["rubric", "packs"] + r
        return ["assert", "packs"] + a[1:]
    if a[:1] == ["run"]:
        r = a[1:]
        if _has(r, "--assert"):
            v, r = _take(r, "--assert")
            return ["assert", "run"] + _file_or_pack(v, "--assertions") + r
        if _has(r, "--rubric"):
            v, r = _take(r, "--rubric")
            return ["rubric", "run"] + _file_or_pack(v, "--rubrics") + r
    if a[:1] == ["new"] and _has(a, "--from-prompt"):
        v, r = _take(a[1:], "--from-prompt")
        return ["generate", "--from-prompt"] + (v or []) + r
    return None


def add_fold_epilogs(parser) -> None:
    """Append "Replaces retired commands" to the --help of each command that
    took over another's job, generated from the table so it cannot drift."""
    import argparse as _ap

    top = next((a for a in parser._actions if isinstance(a, _ap._SubParsersAction)), None)
    if top is None:
        return
    by_head: dict = {}
    for r in RETIRED:
        if r.new and not r.when and r.new != r.new.split()[0]:
            by_head.setdefault(r.new.split()[0], []).append(r)
    for head, rows in by_head.items():
        sp = top.choices.get(head)
        if sp is None:
            continue
        lines = ["", "", "Replaces retired commands (they still run and print this):"]
        for r in rows:
            lines.append(f"  hotato {r.old}".ljust(26) + f" ->  hotato {r.new}")
        sp.epilog = (sp.epilog or "") + "\n".join(lines)
        if sp.formatter_class is _ap.HelpFormatter:
            sp.formatter_class = _ap.RawDescriptionHelpFormatter


# ---------------------------------------------------------------------------
# the replacement's flags, registered so --help, describe and the parser know them
# ---------------------------------------------------------------------------

# head command -> (flag, argparse kwargs). Each is a form fold() hands to the existing
# code; registering it here makes the parser accept it and --help list it. Default is
# SUPPRESS, so the parsed namespace never carries it (the delegated command reads its
# own flags). A flag the command already has is left alone.
_FOLDED_FLAGS = {
    "check": [
        ("--onset", dict(metavar="SECONDS", help="score the moment at SECONDS (with --expect)")),
        ("--expect", dict(choices=("yield", "hold"), help="the behaviour expected at --onset")),
        ("--max-talk-over", dict(metavar="SECONDS", help="with --onset: the talk-over budget")),
        ("--max-time-to-yield", dict(metavar="SECONDS", help="with --onset: the time-to-yield budget")),
        ("--out", dict(metavar="PATH", help="write the HTML report here (a folder: the folder dashboard; "
                                           "with --format csv: the CSV directory)")),
        ("--trust-only", dict(action="store_true", help="only run the input-health gate (channels, swap, scorability)")),
        ("--rank", dict(action="store_true", help="rank the candidate moments of a call")),
        ("--all", dict(action="store_true", help="with --demo: run the whole demo battery")),
        ("--explain", dict(metavar="RESULT", help="explain a saved result")),
        ("--diagnose", dict(metavar="RESULT", help="diagnose a saved result")),
        ("--fix-plan", dict(metavar="RESULT", help="write the fix plan for a saved result")),
        ("--assistant-id", dict(metavar="ID", help="with --fix-plan: read this assistant's current setting first")),
        ("--agent-id", dict(metavar="ID", help="with --fix-plan: read this agent's current setting first")),
        ("--config", dict(metavar="FILE", help="with --fix-plan: read the setting from this config file")),
    ],
    "scan": [
        ("--from", dict(metavar="STACK", help="pull recent calls from a voice stack and write the health report "
                                            "(vapi, retell, bland, synthflow, millis, twilio, telnyx, "
                                            "elevenlabs, cartesia, ...)")),
        ("--since", dict(metavar="WINDOW", help="with --from: how far back to pull (7d, 12h, 2w)")),
        ("--limit", dict(metavar="N", help="with --from: the most calls to pull")),
        ("--dir", dict(metavar="DIR", help="with --from: where the recordings are downloaded")),
        ("--call-id", dict(metavar="ID", help="with --from: check this call id (repeatable)")),
        ("--allow-mono", dict(action="store_true",
                              help="with --from: score one-channel recordings best-effort "
                                   "(the stacks that only serve mixed audio imply it)")),
        ("--demo", dict(action="store_true", help="with --from: use the bundled demo calls, no credentials")),
        ("--api-key", dict(metavar="KEY", help="with --from: the vendor API key (else the connection store)")),
        ("--account-sid", dict(metavar="SID", help="with --from twilio")),
        ("--auth-token", dict(metavar="TOKEN", help="with --from twilio")),
    ],
    "pin": [
        ("--stereo", dict(metavar="WAV", help="pin a moment of a two-channel recording (with --onset, --expect, --id, --out)")),
        ("--caller", dict(metavar="WAV", help="mono caller channel (with --agent)")),
        ("--agent", dict(metavar="WAV", help="mono agent channel (with --caller)")),
        ("--onset", dict(metavar="SECONDS", help="when the caller took the floor")),
        ("--promote", dict(metavar="FILE#N", help="pin candidate N from a scan or analyze --format json file")),
        ("--inspect", dict(metavar="PATH", help="show a saved check")),
        ("--pack", dict(metavar="DIR", help="pack saved checks into one archive")),
        ("--unpack", dict(metavar="ARCHIVE", help="unpack an archive of saved checks (with --out)")),
    ],
    "prove": [
        ("--badge", dict(metavar="RESULT", help="write the README badge JSON for a result (with --url)")),
        ("--url", dict(metavar="URL", help="with --badge: the public raw URL of the badge file")),
        ("--candidate", dict(metavar="hash|verify", help="hash or verify the candidate's identity")),
        ("--release", dict(nargs=2, metavar=("BASELINE", "CANDIDATE"), help="compare two recorded releases")),
        ("--tolerances", dict(metavar="FILE", help="with --before and --after: the tolerance file")),
    ],
}

_FOLDED_SUBCOMMANDS = {
    # new name -> (help, the retired command whose exit codes it carries)
    "packs": ("list the bundled assertion packs (--rubric: the rubric packs)", "assert packs"),
    "verify": ("verify a conversation artifact folder", "conversation verify"),
    "validate": ("validate a scenario file or folder", "scenario validate"),
    "generate": ("generate scenarios from an agent's prompt, docs or calls", "scenario generate"),
    "calibrate": ("calibrate a judge rubric against labelled calls", "rubric calibrate"),
}


def _find(top, path):
    """The registered parser for a command path (top-level subparsers action first)."""
    import argparse as _ap

    cur = top.choices[path[0]]
    for tok in path[1:]:
        nxt = next(a for a in cur._actions if isinstance(a, _ap._SubParsersAction))
        cur = nxt.choices[tok]
    return cur


def _copy_arguments(src, dst) -> None:
    """Give ``dst`` the arguments of ``src`` (so a replacement documents the same
    flags and positionals as the retired command it delegates to)."""
    import argparse as _ap
    import copy

    have = {o for a in dst._actions for o in a.option_strings}
    for act in src._actions:
        if isinstance(act, (_ap._HelpAction, _ap._SubParsersAction)):
            continue
        if any(o in have for o in act.option_strings):
            continue
        clone = copy.copy(act)
        if act.option_strings:
            clone.default = _ap.SUPPRESS
            clone.required = False
        dst._add_action(clone)


def add_fold_flags(parser, epilog_factory) -> None:
    """Register the replacement forms fold() accepts on check, scan, pin, prove,
    test and monitor, so the parser, --help and `hotato describe` know them."""
    import argparse as _ap

    top = next((a for a in parser._actions if isinstance(a, _ap._SubParsersAction)), None)
    if top is None:
        return
    for head, flags in _FOLDED_FLAGS.items():
        sp = top.choices.get(head)
        if sp is None:
            continue
        have = {o for a in sp._actions for o in a.option_strings}
        for flag, kw in flags:
            if flag in have:
                continue
            sp.add_argument(flag, default=_ap.SUPPRESS, **kw)
    test = top.choices.get("test")
    if test is not None:
        sub = next((a for a in test._actions if isinstance(a, _ap._SubParsersAction)), None)
        if sub is not None:
            for name, (help_text, codes_from) in _FOLDED_SUBCOMMANDS.items():
                if name in sub.choices:
                    continue
                sp = sub.add_parser(
                    name, help=help_text, description=help_text + ". Same arguments as the command it "
                    f"replaces (hotato {codes_from}).",
                    epilog=epilog_factory(f"test {name}"),
                    formatter_class=_ap.RawDescriptionHelpFormatter)
                _copy_arguments(_find(top, codes_from.split()), sp)
        run = next((sp for n, sp in sub.choices.items() if n == "run"), None) if sub is not None else None
        if run is not None:
            have = {o for a in run._actions for o in a.option_strings}
            for flag, kw in (("--assert", dict(metavar="FILE|PACK", help="run an assertions file or a bundled pack "
                                                                         "(with --transcript, --stereo, --trace)")),
                             ("--rubric", dict(metavar="FILE|PACK", help="run a judge rubrics file or a bundled pack"))):
                if flag not in have:
                    run.add_argument(flag, default=_ap.SUPPRESS, **kw)
    mon = top.choices.get("monitor")
    if mon is not None:
        msub = next((a for a in mon._actions if isinstance(a, _ap._SubParsersAction)), None)
        run = msub.choices.get("run") if msub is not None else None
        if run is not None and "--webhook" not in {o for a in run._actions for o in a.option_strings}:
            run.add_argument("--webhook", action="store_true", default=_ap.SUPPRESS,
                             help="take one call-ended webhook payload instead of watching (with --stack, --event)")
