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


_GONE_CLOUD = "the hosted team app is retired; hotato ui is the local viewer"

#: Every retired command path. A row also retires every path beneath it unless
#: a longer row names that path (longest match wins).
RETIRED: tuple = (
    # ---- wave 1: nothing depends on them ---------------------------------
    _r("cloud", 1, None, _GONE_CLOUD),
    _r("leaderboard", 1, None, "the public leaderboard builder is retired"),
    _r("optimize", 1, None,
       "the prompt optimiser is retired; hotato tests turn-taking, it does not tune prompts"),
    _r("import", 1, None,
       "the competitor test-format importers are retired; write the case as a hotato test"),
    _r("pr", 1, None,
       "the GitHub Action posts the PR comment; hotato init ci installs it"),
    _r("issue", 1, None,
       "opening a GitHub issue is an outward write; open the issue yourself"),
    _r("ui-console", 1, None,
       "the cloud-backed console is retired; hotato ui is the local viewer",
       display="ui --demo|--watch|--dir|import"),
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
    _r("investigate label", 2, None,
       "label a moment with hotato pin"),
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
    _r("setup", 2, None, "vendor setup text is in hotato connect --help"),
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
    _r("metrics", 2, None, "the speech-quality metrics family is retired"),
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

#: Commands the table does not retire yet, and why. The proof-sprint kit
#: (fulfil.build in the private repo hotato-ops) runs these four.
EXEMPT = {
    "analyze": "run by the proof-sprint kit; replaced by check FOLDER once the kit moves",
    "init starter": "run by the proof-sprint kit",
    "contract create": "run by the proof-sprint kit; replaced by pin once the kit moves",
    "contract verify": "run by the proof-sprint kit and the pytest example it ships",
    "monitor": "kept in this release; monitoring stays until its place in the one job is settled",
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
        key = " ".join(toks[:n])
        row = _BY_OLD.get(key)
        if row is not None:
            for var in _VARIANTS.get(key, ()):
                if any(t == f or t.startswith(f + "=") for f in var.when for t in argv):
                    return var
            return row
    return None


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
        return [stack, "health"] + _rename(r, {"--since": "--last", "--out": "--output"})
    if demo:
        return ["sweep"] + r  # --demo takes no stack: it sweeps the bundled calls
    return ["sweep", "--stack", stack] + r


def _fold_pin(a):
    if _has(a, "--promote"):
        v, r = _take(a, "--promote")
        return ["contract", "create", "--from-candidate"] + (v or []) + r
    for flag, verb in (("--inspect", "inspect"), ("--pack", "pack"), ("--unpack", "unpack")):
        if _has(a, flag):
            v, r = _take(a, flag)
            return ["contract", verb] + (v or []) + r
    if _has(a, "--onset") or _has(a, "--stereo") or _has(a, "--caller"):
        return ["contract", "create"] + a
    return None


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
        if r.new and not r.when:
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
