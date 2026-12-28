"""The removed commands, and what replaces them.

hotato 2.0 keeps one job: find where a voice agent cuts callers off, pin the
moment, replay the caller against the agent in CI. The public commands are ``check``, ``scan``,
``pin``, ``prove`` and ``init``. Every other command of 1.x is in
:data:`REMOVED`: typing it prints one line to stderr (what to run instead, or
where it went) and exits 2. hotato 1.x still has them, but gets no fixes.

:data:`RETIRED` is the mechanism 1.27 used to warn before a removal (the
command still runs and prints one line); it is empty in 2.0 and stays for the
next deprecation.

Two more things live here so the table and the code cannot drift apart:

* :func:`fold` -- thin delegation. Where a public command takes a form the
  old code path implements (``check WAV --onset T``, ``scan --from vapi``,
  ``pin --promote REF``, ``prove --badge F`` ...), its argv is rewritten to
  that internal path before parsing. Nothing is re-implemented, so stdout
  stays byte-identical. The internal names are no longer typed by users.
* :data:`EXEMPT` -- hidden commands that still run as typed, with the reason.

A command a package registers through :mod:`hotato.commands` shadows a
:data:`REMOVED` row of the same name: the row stops printing and the command
runs (:func:`shadowed`, :func:`active_removed`). That is how the commands the
parity plan brings back (:data:`REEXPOSED`) return without editing this table.

Standard library only.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Optional

#: Set to 1 to silence the one-line notice (stderr only; stdout is never touched).
ENV_SILENCE = "HOTATO_NO_RETIRE_NOTICE"

#: The release that removed the 1.x commands outside the one job.
REMOVED_IN = "2.0.0"

#: Where a command that moved out of the open-source package went.
CONTACT = "contact@hotato.dev"


@dataclass(frozen=True)
class Row:
    old: str  # command path as typed after "hotato", e.g. "contract inspect"
    wave: int  # 1 = nothing depends on it, 2 = merged into a front door, 3 = outside the one job
    new: Optional[str]  # replacement command words after "hotato"; None = no replacement
    why: str  # plain words: what the replacement is, or why there is none
    display: Optional[str] = None  # how the old form is written in the notice
    when: tuple = ()  # flags that select this variant of the same command (else the base row)
    removed_in: str = REMOVED_IN  # the release a REMOVED row left the package


def _r(old, wave, new, why, display=None, when=(), removed_in=REMOVED_IN):
    return Row(old, wave, new, why, display, when, removed_in)


#: Commands that still run, print one line naming their replacement, and leave
#: the next release. Empty in 2.0: every 1.27 row moved to :data:`REMOVED`.
RETIRED: tuple = ()

_MOVED = "moved to a private repo; for access write to " + CONTACT
_CONV = "conversation tests " + _MOVED
_UI = "use: hotato check WAV --out report.html to write the report; the local viewer " + _MOVED


def _moved(old, what):
    return _r(old, 3, None, f"{what} {_MOVED}")


#: Commands removed from the package. They are not typed any more; the old
#: name prints one line to stderr saying what to do instead, and exits 2.
#: Matching is on the first word (after an optional ``lab``), or the first two
#: words where a row names them.
REMOVED: tuple = (
    _r("import", 1, None,
       "the third-party test-format importers are gone",
       removed_in="1.27.0"),
    # ---- merged into check ----------------------------------------------------
    _r("run", 2, "check WAV --onset SECONDS --expect yield", "check scores one moment of a call"),
    _r("autopsy", 2, "check", "the same command under its one name"),
    _r("report", 2, "check WAV --out report.html", "check writes the report"),
    _r("export", 2, "check WAV --format csv --out DIR", "check writes the event and frame CSV"),
    _r("doctor", 2, "check WAV", "check is the one front door"),
    _r("demo", 2, "check --demo --all", "check runs the demo calls"),
    _r("start", 2, "check --demo", "check --demo is the first run"),
    _r("diagnose", 2, "check --diagnose RESULT.json", "check explains a result"),
    _r("plan", 2, "check --fix-plan RESULT.json", "check writes the fix plan"),
    _r("explain", 2, "check --explain RESULT.json", "check explains a result"),
    _r("investigate", 2, "check WAV --rank", "check ranks the moments"),
    _r("trust", 2, "check WAV --trust-only", "check runs the input-health gate"),
    # ---- merged into scan --from ---------------------------------------------
    _r("capture", 2, "scan --from STACK --call-id ID", "scan pulls one call"),
    _r("pull", 2, "scan --from STACK --since WINDOW --limit N --dir DIR",
       "scan pulls and scores recent calls"),
    _r("sweep", 2, "scan --from STACK", "scan pulls, scores and reports"),
    _r("setup", 2, "connect --setup STACK", "connect prints the capture setup"),
    _r("vapi", 2, "scan --from vapi", "--last is now --since, --output is now --out"),
    _r("retell", 2, "scan --from retell", "--last is now --since, --output is now --out"),
    _r("twilio", 2, "scan --from twilio", "--last is now --since, --output is now --out"),
    _r("bland", 2, "scan --from bland", "--last is now --since, --output is now --out"),
    _r("synthflow", 2, "scan --from synthflow", "--last is now --since, --output is now --out"),
    _r("millis", 2, "scan --from millis", "--last is now --since, --output is now --out"),
    _r("telnyx", 2, "scan --from telnyx", "--last is now --since, --output is now --out"),
    _r("elevenlabs", 2, "scan --from elevenlabs", "--last is now --since, --output is now --out"),
    _r("cartesia", 2, "scan --from cartesia", "--last is now --since, --output is now --out"),
    # ---- merged into pin and prove -------------------------------------------
    _r("fixture", 2, "pin", "pin saves a moment as a check"),
    _r("regression", 2, "pin", "pin saves a moment as a check"),
    _r("contract inspect", 2, "pin --inspect PATH", "pin opens a saved check"),
    _r("contract pack", 2, "pin --pack BUNDLE_DIR", "pin packs saved checks"),
    _r("contract unpack", 2, "pin --unpack ARCHIVE --out DIR", "pin unpacks saved checks"),
    _r("badge", 2, "prove --badge RESULT.json", "prove writes the badge"),
    _r("gauntlet", 2, "prove --gauntlet", "prove runs the stress suite"),
    _r("battery", 2, "prove --gauntlet", "prove runs the stress suite"),
    _r("baseline", 2, "prove --tolerances TOLERANCES.yaml --before BASELINE.json --after CANDIDATE.json",
       "prove checks a candidate against the baseline"),
    _r("compare", 2, "prove --before BEFORE.wav --after AFTER.wav", "prove compares before and after"),
    _r("verify", 2, "prove --before RUN.json --after RUN.json", "prove compares before and after"),
    _r("candidate", 2, "prove --candidate hash|verify", "prove binds the candidate identity"),
    # ---- cut, nothing replaces them ------------------------------------------
    _r("fix", 2, None, "run hotato check, then hotato pin, then hotato prove"),
    _r("loop", 2, None, "run hotato check, then hotato pin, then hotato prove"),
    _r("team", 2, None, "hotato scan shows the trend across runs"),
    _r("observe", 2, None, "cost lines are behind hotato check --cost-config"),
    _r("inspect", 2, None, "reading a vendor's turn-taking config is no longer in the package"),
    _r("patch", 2, None, "writing to a vendor's config is an outward write; edit it yourself"),
    _r("apply", 2, None, "writing to a vendor's config is an outward write; edit it yourself"),
    _r("issue", 1, None, "opening a GitHub issue is an outward write; open the issue yourself"),
    _r("pr create", 1, None, "the GitHub Action posts the PR comment; hotato init --ci github installs it"),
    _r("card", 2, None, "the share card is no longer in the package"),
    _r("synth", 2, None, "synthetic clip generation is no longer in the package"),
    # ---- moved to a private repo ---------------------------------------------
    _r("test", 3, None, _CONV),
    _r("assert", 3, None, _CONV),
    _r("rubric", 3, None, _CONV),
    _r("scenario", 3, None, _CONV),
    _r("generate", 3, None, _CONV),
    _r("conversation", 3, None, _CONV),
    _r("suite", 3, None, "the scenario suite runner " + _MOVED),
    _moved("monitor", "monitoring"),
    _moved("ingest", "monitoring"),
    _moved("init webhook", "the webhook monitor worker"),
    _moved("production", "the production store"),
    _moved("trace", "the voice-trace bridge"),
    _moved("metrics", "the metric catalog"),
    _r("ui", 3, None, _UI),
    _r("serve", 3, None, _UI),
    _r("console", 3, None, _UI),
    _moved("ui-console", "the team web app"),
    _moved("cloud", "the team web app"),
    _moved("fleet", "the fleet control plane"),
    _moved("counterexample", "the counterexample search"),
    _moved("leaderboard", "the public leaderboard builder"),
    _moved("optimize", "the prompt optimiser"),
    _moved("bench", "the frozen scenario batteries"),
    _moved("benchmark", "the frozen scenario batteries"),
    _moved("simulate", "persona simulation"),
    _moved("drive", "re-running the live agent"),
    _moved("telephony", "placing calls"),
    _moved("caller", "scripted callers"),
    _moved("load", "load tests"),
    _moved("lab", "the lab toolkit"),
)


#: Hidden commands that still run as typed, and why. The proof-sprint kit
#: (fulfil.build in the private repo hotato-ops) runs the first four; the
#: GitHub Action runs the last two.
EXEMPT = {
    "analyze": "run by the proof-sprint kit; replaced by check FOLDER once the kit moves",
    "init starter": "run by the proof-sprint kit",
    "contract create": "run by the proof-sprint kit; replaced by pin once the kit moves",
    "contract verify": "run by the proof-sprint kit, the pytest example and the GitHub Action",
    "pr comment": "run by the GitHub Action (ci/action) to render the PR comment",
    "record render": "run by the GitHub Action (ci/action) for the Failure Record set",
}

#: A removed command that still runs when one of these flags is present.
EXEMPT_WITH_FLAG = {
    "run": ("--suite",),  # hotato's own CI (.github/workflows/hotato.yml, scripts/pr_comment.py) scores the self-test suite
}

_BY_OLD = {r.old: r for r in RETIRED if not r.when}
_VARIANTS: dict = {}
for _row in RETIRED:
    if _row.when:
        _VARIANTS.setdefault(_row.old, []).append(_row)

#: top-level parsers whose registered name contains a space (main() merges the two words)
_LITERAL_TOP: frozenset = frozenset()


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


#: Top-level names the parity plan (Dec 2026) brings back as registered
#: commands. Each keeps its REMOVED row until a module in hotato/commands/
#: registers the name; from then on the row is shadowed and the command runs.
REEXPOSED: frozenset = frozenset({
    "simulate", "drive", "telephony", "caller", "load",             # simulated callers, load
    "rubric", "metrics", "assert", "judge",                         # judges and metrics
    "monitor", "ingest", "production", "trace",                     # production monitor
    "ui", "serve", "console", "ui-console", "cloud",                # local console
    "scenario", "generate", "suite", "test", "conversation",        # scenarios and datasets
    "redteam", "improve",                                           # red team, self-improve
    "doctor",                                                       # now: is this machine ready
    "import",                                                       # tests from other platforms
})
# `compare` is not here: it is the internal path `prove --before/--after` folds
# into (a built-in parser), so A/B comparison returns as a prove form.


def _registered() -> frozenset:
    from . import commands as _commands  # lazy: commands imports nothing from here
    return _commands.registered_names()


def shadowed(row: Row, registered=None) -> bool:
    """True when a registered command owns this row's first word."""
    names = _registered() if registered is None else registered
    return row.old.split()[0] in names


def active_removed(registered=None) -> tuple:
    """The REMOVED rows that still print (no registered command shadows them)."""
    names = _registered() if registered is None else registered
    return tuple(r for r in REMOVED if not shadowed(r, names))


def documented_removed() -> tuple:
    """The REMOVED rows docs/RETIRED.md lists: every row except the names in
    :data:`REEXPOSED`. Static (independent of what is registered or installed),
    so the generated page never changes when a package lands."""
    return tuple(r for r in REMOVED if r.old.split()[0] not in REEXPOSED)


def _flag_in(argv, flags) -> bool:
    return any(t == f or t.startswith(f + "=") for f in flags for t in argv)


def removed_row(argv) -> Optional[Row]:
    """The :data:`REMOVED` row for an argv whose first word (or first two words)
    after an optional ``lab`` names a removed command, or None."""
    toks = list(argv)
    if toks[:1] == ["lab"]:
        toks = toks[1:]
        if not toks or toks[0] in ("-h", "--help"):
            return next(r for r in REMOVED if r.old == "lab")
    if not toks:
        return None
    if toks[0] in _registered():
        # a package registered this name: it runs as `hotato NAME` (hotato.commands)
        return next(r for r in REMOVED if r.old == "lab") if list(argv)[:1] == ["lab"] else None
    if toks[0] in EXEMPT_WITH_FLAG and _flag_in(toks[1:], EXEMPT_WITH_FLAG[toks[0]]):
        return None
    two = " ".join(toks[:2])
    row = (next((r for r in REMOVED if r.old == two), None)
           or next((r for r in REMOVED if r.old == toks[0]), None))
    if row is None and list(argv)[:1] == ["lab"]:
        # anything under the lab group that is not its own row: the group went
        return next(r for r in REMOVED if r.old == "lab")
    return row


def removed_notice(argv) -> Optional[str]:
    """The one line printed when a removed command is typed, or None."""
    row = removed_row(argv)
    return None if row is None else notice_text(row)


def notice_text(row: Row) -> str:
    """The one line a REMOVED row prints (whatever is registered)."""
    head = f"hotato {row.display or row.old} was removed in {row.removed_in}: "
    if row.new:
        return head + f"use: hotato {row.new}"
    return head + row.why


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
    if head == "connect" and _has(rest, "--setup"):
        v, r = _take(rest, "--setup")
        return ["setup", "--stack"] + (v or []) + r
    return None


# check's own fix-line flags (docs/FIX.md): a run carrying them stays in check.
_FIX_FLAGS = ("--platform", "--from", "--call-id")
# moment-scoring flags: with --out they keep the scored-moment report
_SCORE_FLAGS = ("--onset", "--expect", "--max-talk-over", "--max-time-to-yield",
                "--dump-frames", "--no-fail")


def _fold_check(a, vf):
    if _has(a, "--caller") or _has(a, "--agent"):
        # Pair inputs have no positional WAV. Use the same scoring paths as
        # check WAV --onset / --out; never silently drop a positional input.
        if not _has(a, "--out"):
            return ["run"] + a
        fmt, rest = _take(a, "--format")
        if fmt == ["csv"]:
            return ["export"] + rest
        out = _peek(a, "--out")
        if not fmt and out and out.lower().endswith((".md", ".markdown")):
            a = a + ["--format", "md"]
        return ["report"] + a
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
        # Incident severity is a whole-call check, not a moment's yield verdict.
        if (_has(a, "--fail-on") or _has(a, "--handoff")
                or any(_has(a, f) for f in _FIX_FLAGS)):
            # the fix line lives in check itself, which writes --out too
            return None
        explicit_score = _has(a, "--score-yield") or any(
            _has(a, f) for f in _SCORE_FLAGS)
        if "--otel" in a:
            # `--otel FILE --out PATH` reads a trace file and scores it
            nxt = a[a.index("--otel") + 1:a.index("--otel") + 2]
            explicit_score = explicit_score or bool(nxt and not nxt[0].startswith("-"))
        fmt0, _ = _take(a, "--format")
        pos0 = _positionals(a, vf)
        if explicit_score and _has(a, "--include-audio"):
            if _has(a, "--no-audio"):
                return None
            a = _rename(a, {"--include-audio": "--embed-audio"})
        if not explicit_score and fmt0 != ["csv"] and pos0:
            # Plain `check WAV --out` is the whole-call check: the same report
            # as `check WAV`, written to the path. Scoring one moment (the old
            # yield report) is explicit: --score-yield or the moment flags.
            return None
        _, a = _take(a, "--score-yield", 0)
        if _has(a, "--no-audio"):
            # the scored-moment report embeds audio only with --embed-audio
            _, a = _take(a, "--no-audio", 0)
            _, a = _take(a, "--embed-audio", 0)
        pos = _positionals(a, vf)
        if not pos:
            if _has(a, "--demo"):
                # `check --demo --format csv --out DIR`: the packaged demo
                # battery through the same export path as a WAV.
                fmt, r2 = _take(a, "--format")
                if fmt == ["csv"]:
                    from importlib import resources
                    root = resources.files("hotato").joinpath("data", "demo", "failing")
                    _, r2 = _take(r2, "--demo", 0)
                    return ["export", "--suite", "--no-fail", "--scenarios",
                            str(root.joinpath("scenarios")), "--audio",
                            str(root.joinpath("audio"))] + r2
            return None
        rest = _drop_positional(a, pos[0], vf)
        fmt, r2 = _take(rest, "--format")
        # Keep the report/export gate unless the caller asks for --no-fail.
        if fmt == ["csv"]:
            return ["export", "--stereo", pos[0]] + r2
        if os.path.isdir(pos[0]):
            return None
        out, _ = _take(a, "--out")
        if not fmt and out and out[0].lower().endswith((".md", ".markdown")):
            rest += ["--format", "md"]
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
    return None  # scan handles the generic pull adapters and rejects unknown stacks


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
    # A/B and release comparison live in their own commands (`hotato ab`,
    # `hotato release compare`); the prove forms fold into them only once a
    # package registers those names, so this row is inert until then.
    for flag, target in (("--ab", ["ab"]), ("--release", ["release", "compare"])):
        if _has(a, flag) and target[0] in _registered():
            _, r = _take(a, flag, 0)
            return target + r
    if _has(a, "--badge"):
        v, r = _take(a, "--badge")
        if _has(r, "--gauntlet"):
            _, r = _take(r, "--gauntlet", 0)
            return ["gauntlet", "badge", "--out"] + (v or []) + r
        return ["badge"] + (v or []) + r
    if _has(a, "--candidate"):
        v, r = _take(a, "--candidate")
        return ["candidate"] + (v or []) + r
    if _has(a, "--tolerances"):
        t, r = _take(a, "--tolerances")
        b, r = _take(r, "--before")
        c, r = _take(r, "--after")
        return ["baseline", "check"] + (t or []) + (b or []) + (c or []) + r
    if any(_has(a, flag) for flag in ("--before-caller", "--before-agent",
                                     "--after-caller", "--after-agent")):
        return ["compare"] + a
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


def add_fold_epilogs(parser) -> None:
    """Append "Replaces retired commands" to the --help of each command that
    took over another's job, generated from the table so it cannot drift."""
    import argparse as _ap

    top = next((a for a in parser._actions if isinstance(a, _ap._SubParsersAction)), None)
    if top is None:
        return
    by_head: dict = {}
    for r in REMOVED:
        if r.new and not r.when and r.new != r.new.split()[0]:
            by_head.setdefault(r.new.split()[0], []).append(r)
    for head, rows in by_head.items():
        sp = top.choices.get(head)
        if sp is None:
            continue
        lines = ["", "", f"Replaces commands removed in {REMOVED_IN}:"]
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
NO_FAIL_HELP = ("exit 0 after scoring, even for failures or recordings not judged "
                "(named on stderr); bad options and unreadable files still exit 2")

_PAIR_FLAGS = [
    ("--caller", dict(metavar="WAV", help="mono caller channel (with --agent)")),
    ("--agent", dict(metavar="WAV", help="mono agent channel (with --caller)")),
    ("--aligned", dict(action="store_true", help="attest both mono files start together (required if lengths differ by >0.5 s)")),
]

_FOLDED_FLAGS = {
    "check": [
        *_PAIR_FLAGS,
        ("--onset", dict(metavar="SECONDS", help="score the moment at SECONDS (with --expect)")),
        ("--expect", dict(choices=("yield", "hold"), help="the behaviour expected at --onset")),
        ("--max-talk-over", dict(metavar="SECONDS", help="with --onset: the talk-over budget")),
        ("--max-time-to-yield", dict(metavar="SECONDS", help="with --onset: the time-to-yield budget")),
        ("--out", dict(metavar="PATH", help="write a whole-call report or folder dashboard without audio. "
                                           "Use a file (replaced), an existing directory or a new DIR/. "
                                           "For a scored moment instead, add --score-yield")),
        ("--trust-only", dict(action="store_true", help="only run the input-health gate (channels, swap, scorability)")),
        ("--rank", dict(action="store_true", help="rank the candidate moments of a call")),
        ("--all", dict(action="store_true", help="with --demo: run the whole demo battery")),
        ("--explain", dict(metavar="RESULT", help="explain a saved result")),
        ("--diagnose", dict(metavar="RESULT", help="diagnose a saved result")),
        ("--fix-plan", dict(metavar="RESULT", help="write the fix plan for a saved result")),
        ("--assistant-id", dict(metavar="ID", help="with --fix-plan: read this assistant's current setting first")),
        ("--agent-id", dict(metavar="ID", help="with --fix-plan: read this agent's current setting first")),
        ("--config", dict(metavar="FILE", help="with --fix-plan: read the setting from this config file")),
        ("--dump-frames", dict(metavar="PATH", help="with --onset: write the per-frame evidence (t_sec, "
                                                   "per-channel dBFS, active flags, threshold, noise floor) "
                                                   "to PATH as JSON")),
        ("--score-yield", dict(action="store_true", help="with --out on one recording: write the older scored-moment "
                                                         "report (yield verdict, exit 1 on a failed yield) instead "
                                                         "of the whole-call report")),
        ("--no-fail", dict(action="store_true", help="with --onset or --out: " + NO_FAIL_HELP)),
    ],
    "scan": [
        ("--from", dict(metavar="STACK", help="pull recent calls from a voice stack and write the health report "
                                            "(vapi, retell, bland, synthflow, millis, twilio, telnyx, "
                                            "elevenlabs, cartesia, ...)")),
        ("--since", dict(metavar="WINDOW", help="with --from: how far back to pull (7d, 12h, 2w)")),
        ("--limit", dict(type=int, metavar="N", help="with --from: the most calls to pull")),
        ("--dir", dict(metavar="DIR", help="with --from: where the recordings are downloaded")),
        ("--call-id", dict(action="append", metavar="ID", help="with --from: check this call id (repeatable)")),
        ("--allow-mono", dict(action="store_true",
                              help="with --from: score one-channel recordings best-effort "
                                   "(implied for Bland, ElevenLabs, Synthflow, Millis and Cartesia)")),
        ("--demo", dict(action="store_true", help="with --from: use the bundled demo calls, no credentials")),
        ("--api-key", dict(metavar="KEY", help="with --from: the vendor API key (else the connection store)")),
        ("--account-sid", dict(metavar="SID", help="with --from twilio")),
        ("--auth-token", dict(metavar="TOKEN", help="with --from twilio")),
    ],
    "pin": [
        ("--stereo", dict(metavar="WAV", help="pin a moment of a two-channel recording (with --onset, --expect, --id, --out)")),
        *_PAIR_FLAGS,
        ("--onset", dict(metavar="SECONDS", help="when the caller took the floor")),
        ("--promote", dict(metavar="FILE#N", help="pin candidate N from a scan or analyze --format json file")),
        ("--inspect", dict(metavar="PATH", help="show a saved check")),
        ("--pack", dict(metavar="DIR", help="pack saved checks into one archive")),
        ("--unpack", dict(metavar="ARCHIVE", help="unpack an archive of saved checks (with --out)")),
    ],
    "prove": [
        ("--before-caller", dict(metavar="WAV", help="mono caller WAV of the before take")),
        ("--before-agent", dict(metavar="WAV", help="mono agent WAV of the before take")),
        ("--after-caller", dict(metavar="WAV", help="mono caller WAV of the after take")),
        ("--after-agent", dict(metavar="WAV", help="mono agent WAV of the after take")),
        ("--aligned", dict(action="store_true", help="attest a shared start within each mono pair")),
        ("--badge", dict(metavar="RESULT", help="write the README badge JSON for a result (with --url)")),
        ("--url", dict(metavar="URL", help="with --badge: the public raw URL of the badge file")),
        ("--candidate", dict(metavar="hash|verify", help="hash or verify the candidate's identity")),
        ("--tolerances", dict(metavar="FILE", help="with --before and --after: the tolerance file")),
        ("--onset", dict(metavar="SECONDS", help="with --before/--after WAV: the caller onset for both takes "
                                                 "(else detected per take)")),
        ("--before-onset", dict(metavar="SECONDS", help="with --before/--after WAV: the onset of the before take")),
        ("--after-onset", dict(metavar="SECONDS", help="with --before/--after WAV: the onset of the after take")),
        ("--expect", dict(choices=("yield", "hold"), help="with --before/--after WAV: the behaviour expected at "
                                                          "the onset (default yield)")),
    ],
}

def add_fold_flags(parser, epilog_factory=None) -> None:
    """Register the forms fold() accepts on check, scan, pin and prove, so the
    parser, --help and `hotato describe` know them."""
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
